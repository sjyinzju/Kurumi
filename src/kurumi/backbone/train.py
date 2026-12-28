"""一轮全量 G0 CPT，按 Slurm 时限切片，从上个完整提交点继续。"""

import hashlib
import json
import math
import os
import random
import time
from datetime import timedelta
from pathlib import Path

import torch
import torch.distributed as dist

from .cpt import G0, load_g0, pipeline
from .optim import optimize
from .storage import atomic, export, restore, save


def log(event, **values):
    if dist.get_rank() == 0:
        print(json.dumps(dict(event=event, time=int(time.time()), **values)), flush=True)


def corpus(root, split, stats):
    index = json.loads((root / f"{split}.json").read_text())
    data = torch.from_file(str(root / split), size=stats["real"], dtype=torch.int32)
    if len(index) != stats["windows"] or sum(row[2] for row in index) != stats["targets"]:
        raise ValueError("数据索引不符")
    return [(data[start : start + n].view(1, -1), count) for start, n, count in index if count]


def batches(rows, goal):
    start = count = 0
    for i, (_, n) in enumerate(rows, 1):
        count += n
        if count >= goal or i == len(rows):
            yield start, i, count
            start, count = i, 0


def rate(step, total, cfg):
    warmup = max(1, round(total * cfg["warmup"]))
    if step <= warmup:
        return cfg["lr"] * (0.1 + 0.9 * step / warmup)
    return cfg["lr"] * (0.55 + 0.45 * math.cos(math.pi * (step - warmup) / (total - warmup)))


def run(text, rows, cfg, count):
    loss = torch.zeros((), device="cuda")
    width = cfg["pipeline"]
    for i in range(0, len(rows), width):
        batch = [x.long() for x, _ in rows[i : i + width]]
        loss += pipeline(text, dist.get_rank(), batch, cfg, count)
    dist.broadcast(loss, 0)
    if not torch.isfinite(loss):
        raise ArithmeticError("非有限损失")
    return loss.item()


def sample(text):
    return {
        k: p.detach().flatten()[:65536].clone()
        for k, p in text.named_parameters()
        if k in ("embed_tokens.weight", "norm.weight") or k.endswith("mlp.down_proj.weight")
    }


def check_updates(text, before, states):
    changed = {k: int((v != before[k]).sum()) for k, v in sample(text).items()}
    print("updated", dist.get_rank(), changed, flush=True)
    if not any(changed.values()) or not all(
        changed[k] or states[k]["error"].flatten()[:65536].count_nonzero() for k in changed
    ):
        raise RuntimeError("代表参数未更新")


def due(end):
    stop = torch.tensor(int(time.time() >= end), device="cuda")
    dist.all_reduce(stop, op=dist.ReduceOp.MAX)
    return bool(stop)


def main():
    rank = dist.get_rank()
    base = Path(os.environ["CPT_ROOT"])
    tokens, root = base / "tokens", base / "run"
    root.mkdir(exist_ok=True)
    cfg = json.loads(Path(__file__).with_name("g1.json").read_text())
    meta = (tokens / "ready.json").read_bytes()
    stats = json.loads(meta)["splits"]
    identity = dict(
        base_commit=G0,
        code_commit=os.environ["CPT_COMMIT"],
        dataset_revision=hashlib.sha256(meta).hexdigest(),
        training_config=cfg,
    )
    if identity["dataset_revision"] != cfg["dataset_revision"]:
        raise ValueError("精选清单版本不符")
    for name in ("train.json", "validation.json"):
        if hashlib.sha256((tokens / name).read_bytes()).hexdigest() != json.loads(meta)["selection"][name]:
            raise ValueError(name)
    train, val = [corpus(tokens, s, stats[s]) for s in ("train", "validation")]
    random.Random(cfg["seed"]).shuffle(train)
    plan = list(batches(train, cfg["batch_tokens"]))
    pointer = root / "latest.json"
    pilot = not pointer.exists()
    path = None
    if not pilot:
        path = root / json.loads(pointer.read_text())["directory"]
        progress = json.loads((path / "progress.json").read_text())
        if any(progress[k] != v for k, v in identity.items()):
            raise ValueError("训练版本不匹配")
    loading = time.monotonic()
    text = load_g0(base / "G0", "cuda", rank, cfg["cut"], path)
    count = torch.tensor(sum(p.numel() for p in text.parameters() if p.requires_grad), device="cuda")
    print("rank", rank, "parameters", count.item(), "memory", torch.cuda.mem_get_info(), flush=True)
    dist.all_reduce(count)
    if count.item() != cfg["parameters"]:
        raise RuntimeError("全骨干参数量不符")
    log("ready", **identity, steps=len(plan), parameters=count.item(), data=stats)
    states = {}
    probe = val[:3]
    probe_n = sum(n for _, n in probe)
    if pilot:
        progress = dict(
            **identity,
            step=0,
            targets=0,
            validation_index=0,
            validation_sum=0.0,
            validating=False,
            history=[],
        )
        before = sample(text)
        with torch.no_grad():
            log("initial_probe", loss=run(text, probe, cfg, probe_n) / probe_n)
    else:
        restore(path, text, states, optimizer_only=True)
        log("resumed", step=progress["step"], targets=progress["targets"], seconds=time.monotonic() - loading)
    end = int(os.environ["SLURM_JOB_END_TIME"]) - cfg["reserve_seconds"]
    start_step = progress["step"]
    finishing = start_step == len(plan) and not progress["validating"]
    progress.pop("milestone", None)
    while not due(end):
        step = progress["step"]
        if progress["validating"]:
            i = progress["validation_index"]
            rows = val[i : i + cfg["pipeline"]]
            with torch.no_grad():
                progress["validation_sum"] += run(text, rows, cfg, 1)
            progress["validation_index"] += len(rows)
            if progress["validation_index"] == len(val):
                metric = progress["validation_sum"] / stats["validation"]["targets"]
                log("validation", step=step, loss=metric)
                progress["history"].append([step, metric])
                progress.update(validating=False, validation_index=0, validation_sum=0.0)
                if step == len(plan):
                    break
            continue
        if step == len(plan):
            break
        a, b, n = plan[step]
        step += 1
        start = time.monotonic()
        loss = run(text, train[a:b], cfg, n) / n
        lr = rate(step, len(plan), cfg)
        norm = optimize(text, states, step, lr)
        torch.cuda.synchronize()
        seconds = time.monotonic() - start
        progress.update(
            step=step,
            targets=progress["targets"] + n,
            validating=step % cfg["validate_every"] == 0 or step == len(plan),
        )
        print("memory", rank, torch.cuda.max_memory_allocated(), torch.cuda.mem_get_info(), flush=True)
        log(
            "train",
            step=step,
            targets=progress["targets"],
            loss=loss,
            lr=lr,
            norm=norm,
            seconds=seconds,
            tokens_s=n / seconds,
        )
        if pilot and step == 2:
            check_updates(text, before, states)
            break
        if step == round(len(plan) * cfg["warmup"]):
            progress["milestone"] = "before_decay"
        for threshold in cfg["milestones"]:
            if progress["targets"] - n < threshold <= progress["targets"]:
                progress["milestone"] = str(threshold)
        if step == len(plan):
            progress["milestone"] = "100M"
        if "milestone" in progress:
            break
    if progress["step"] == start_step and not progress["validation_index"] and progress["step"] != len(plan):
        raise RuntimeError("作业未推进")
    done = finishing
    if pilot and progress["step"] != 2:
        raise RuntimeError("预检超时")
    if done and progress["targets"] != stats["train"]["targets"]:
        raise ValueError("训练覆盖不完整")
    if pilot or done:
        with torch.no_grad():
            reference = run(text, probe, cfg, probe_n)
        snapshot = sample(text)
        opt_reference = {
            k: {key: t.flatten()[:1024].clone() for key, t in state.items()} for k, state in states.items()
        }
    start = time.monotonic()
    if not done:
        save(root, text, states, progress)
        log("saved", step=progress["step"], seconds=time.monotonic() - start)
    if pilot or done:
        with torch.no_grad():
            del text
            states.clear()
            path = root / json.loads(pointer.read_text())["directory"]
            text = load_g0(base / "G0", "cuda", rank, cfg["cut"], path)
            if restore(path, text, states, optimizer_only=True) != progress:
                raise ValueError("恢复进度不一致")
            for k, v in sample(text).items():
                torch.testing.assert_close(v, snapshot[k], rtol=0, atol=0)
            for k, state in opt_reference.items():
                for key, v in state.items():
                    torch.testing.assert_close(states[k][key].flatten()[:1024], v, rtol=0, atol=0)
            actual = run(text, probe, cfg, probe_n)
            if not math.isclose(actual, reference, rel_tol=1e-5):
                raise ArithmeticError("重载损失不符")
            log("reload", loss=actual / probe_n, step=progress["step"], seconds=time.monotonic() - start)
        if done:
            if rank == 0:
                export(base, path, progress)
            dist.barrier()
            del text
            states.clear()
            text = load_g0(base / "model", "cuda", rank, cfg["cut"])
            with torch.no_grad():
                exported = run(text, probe, cfg, probe_n)
                if not math.isclose(exported, reference, rel_tol=1e-5):
                    raise ArithmeticError("导出重载损失不一致")
                log("exported", loss=exported / probe_n)
    dist.barrier()
    if rank == 0:
        atomic(root / "result.json", dict(job=os.environ["SLURM_JOB_ID"], done=done, step=progress["step"]))


if __name__ == "__main__":
    torch.cuda.set_device(0)
    dist.init_process_group(
        "nccl", rank=int(os.environ["SLURM_PROCID"]), world_size=2, timeout=timedelta(minutes=55)
    )
    main()
    dist.destroy_process_group()
