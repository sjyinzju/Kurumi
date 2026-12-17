"""单卡 G0 CPT。输入由语料审核步骤生成，仅含获准的训练和验证文档。"""

import argparse
import hashlib
import json
import math
import os
import random
import time
from pathlib import Path

import torch
from safetensors.torch import save_file

from kurumi.backbone.cpt import G0, check_lm, load_g0, windows


def prepare(path, tokenizer, length):
    splits = {"train": [], "validation": []}
    works, hashes = {}, set()
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for line in stream:
            digest.update(line)
            doc = json.loads(line)
            split, work = doc["split"], doc["work_family"]
            if not work or works.setdefault(work, split) != split or doc["train_allowed"] is not True:
                raise ValueError("授权或作品分组异常")
            text = doc["text"].strip()
            key = hashlib.sha256(text.encode()).digest()
            if not text or key in hashes:
                raise ValueError("空文档或重复内容")
            hashes.add(key)
            tokens = tokenizer.encode(text, add_special_tokens=False)
            splits[split].extend(torch.tensor(w, dtype=torch.int32) for w in windows(tokens, length))
    train, valid = splits.values()
    if not train or not valid:
        raise ValueError("缺少训练或验证数据")
    return train, valid, digest.hexdigest()


def batches(rows, target):
    start = count = 0
    for i, row in enumerate(rows, 1):
        count += len(row) - 1
        if count >= target:
            yield start, i, count
            start = i
            count = 0
    if count:
        yield start, len(rows), count


def loss(lm, row):
    ids = row.to(device="cuda", dtype=torch.long)[None]
    with torch.autocast("cuda", dtype=torch.bfloat16):
        return lm(ids, labels=ids).loss


@torch.no_grad()
def validate(lm, rows):
    lm.eval()
    total = sum((len(row) - 1) * loss(lm, row) for row in rows)
    value = total.item() / sum(len(row) - 1 for row in rows)
    if not math.isfinite(value):
        raise ArithmeticError("验证损失异常")
    lm.train()
    return value


def run(root, corpus, output, config, commit, resume):
    if not os.environ.get("SLURM_JOB_ID") or not torch.cuda.is_available():
        raise RuntimeError("请通过 GPU 作业启动")
    torch.manual_seed(config["seed"])
    lm, tokenizer = load_g0(root, "cuda")
    train, valid, revision = prepare(corpus, tokenizer, config["length"])
    random.Random(config["seed"]).shuffle(train)
    groups = list(batches(train, config["batch_tokens"]))
    if len(groups) < 4:
        raise ValueError("不足以进行恢复验证")
    probe = max(train, key=len)[:32].long().cuda()[None]
    check_lm(lm, probe)
    if not 1 <= config["blocks"] <= len(lm.model.layers):
        raise ValueError("骨干层数越界")
    blocks = lm.model.layers[-config["blocks"] :]
    blocks.float().requires_grad_(True)
    params = list(blocks.parameters())
    optimizer = torch.optim.AdamW(params, betas=(0.9, 0.95), weight_decay=0.01, foreach=False)
    identity = dict(base=G0, code=commit, data=revision, config=config)
    print(
        json.dumps(
            dict(
                **identity,
                steps=len(groups),
                tokens=sum(g[2] for g in groups),
                parameters=sum(p.numel() for p in params),
            )
        ),
        flush=True,
    )
    path = output / "latest.pt"
    best_path = output / "best.safetensors"
    start = stale = 0

    def restore():
        state = torch.load(path, map_location="cpu", weights_only=True, mmap=True)
        if state["identity"] != identity:
            raise ValueError("断点版本不匹配")
        blocks.load_state_dict(state["weights"])
        optimizer.load_state_dict(state["optimizer"])
        torch.set_rng_state(state["cpu_rng"])
        torch.cuda.set_rng_state(state["gpu_rng"])
        return state["step"], state["best"], state["stale"]

    if resume:
        start, best, stale = restore()
        if stale >= 3 or start >= len(groups):
            raise ValueError("本次训练已结束")
    else:
        output.mkdir(parents=True, exist_ok=False)
        best = validate(lm, valid)
        print(json.dumps(dict(step=0, validation=best)), flush=True)
    lm.train()
    warmup = max(1, math.ceil(0.03 * len(groups)))
    for step in range(start + 1, len(groups) + 1):
        begin, end, count = groups[step - 1]
        progress = max(0, step - warmup) / (len(groups) - warmup)
        lr = config["lr"] * min(step / warmup, 1) * (0.55 + 0.45 * math.cos(math.pi * progress))
        optimizer.param_groups[0]["lr"] = lr
        optimizer.zero_grad(set_to_none=True)
        witness = blocks[-1].mlp.down_proj.weight
        before = witness[:128].detach().clone() if step <= 3 else None
        torch.cuda.synchronize()
        clock = time.monotonic()
        total = 0
        for row in train[begin:end]:
            part = loss(lm, row) * ((len(row) - 1) / count)
            part.backward()
            total += part.detach()
        norm = torch.nn.utils.clip_grad_norm_(params, 1.0, error_if_nonfinite=True)
        if not torch.isfinite(total) or norm == 0:
            raise ArithmeticError("训练损失或梯度异常")
        optimizer.step()
        torch.cuda.synchronize()
        record = dict(
            step=step,
            loss=total.item(),
            norm=norm.item(),
            lr=lr,
            tokens=count,
            tokens_s=count / (time.monotonic() - clock),
            peak_bytes=torch.cuda.max_memory_allocated(),
        )
        if before is not None:
            delta = (witness[:128] - before).detach().abs().max().item()
            if not math.isfinite(delta) or delta == 0:
                raise ArithmeticError("骨干更新异常")
            record["max_delta"] = delta
        evaluate = step in (3, len(groups)) or step % config["validate_every"] == 0
        if evaluate:
            value = validate(lm, valid)
            record["validation"] = value
            if value < best:
                best, stale = value, 0
                weights = {
                    "language_model." + k: v.detach().bfloat16().cpu()
                    for k, v in lm.model.named_parameters()
                    if v.requires_grad
                }
                save_file(
                    weights, str(best_path.with_suffix(".tmp")), metadata={"step": str(step), "base": G0}
                )
                best_path.with_suffix(".tmp").replace(best_path)
                del weights
            else:
                stale += 1
        if step == 2 or evaluate or step % config["save_every"] == 0:
            torch.save(
                dict(
                    identity=identity,
                    weights=blocks.state_dict(),
                    optimizer=optimizer.state_dict(),
                    step=step,
                    best=best,
                    stale=stale,
                    cpu_rng=torch.get_rng_state(),
                    gpu_rng=torch.cuda.get_rng_state(),
                ),
                path.with_suffix(".tmp"),
            )
            path.with_suffix(".tmp").replace(path)
        if step == 2:
            with torch.no_grad():
                reference = loss(lm, probe[0])
            optimizer.zero_grad(set_to_none=True)
            optimizer.state.clear()
            with torch.no_grad():
                witness[:128].zero_()
            if restore() != (step, best, stale) or len(optimizer.state) != len(params):
                raise RuntimeError("恢复失败")
            with torch.no_grad():
                torch.testing.assert_close(reference, loss(lm, probe[0]))
            record["restored"] = True
        print(json.dumps(record), flush=True)
        if stale >= 3 or step == 3:
            break


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    for name in ["root", "corpus", "output", "config"]:
        parser.add_argument("--" + name, type=Path, required=True)
    parser.add_argument("--commit", required=True)
    parser.add_argument("--resume", action="store_true")
    args = parser.parse_args()
    os.umask(0o077)
    run(args.root, args.corpus, args.output, json.loads(args.config.read_text()), args.commit, args.resume)
