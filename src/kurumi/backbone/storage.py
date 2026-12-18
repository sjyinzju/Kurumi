"""双段共用同一个提交点；只有两侧文件都写完才移动指针。"""

import hashlib
import json
import shutil
import time
from pathlib import Path

import torch
import torch.distributed as dist
from safetensors import SafetensorError, safe_open
from safetensors.torch import save_file


def atomic(path, content):
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(content, sort_keys=True))
    tmp.replace(path)


def groups(text):
    for name, module in text.named_children():
        if name == "layers":
            for i, layer in module.items():
                yield f"layers.{i}", layer
        elif name in ("embed_tokens", "norm"):
            yield name, module


def _write_shard(tensors, path):
    # 进程同步不会清除另一节点的 NFS 目录负缓存。
    deadline = time.monotonic() + 65
    while True:
        try:
            save_file(tensors, path)
            return
        except SafetensorError as exc:
            if "(os error 2)" not in str(exc) or time.monotonic() >= deadline:
                raise
            time.sleep(1)


def save(root, text, states, progress):
    name = f"step-{progress['step']}-{progress['validation_index']}"
    if progress["history"] and progress["history"][-1][0] == progress["step"]:
        name += "-validated"
    path = root / name
    if dist.get_rank() == 0:
        if (path / "progress.json").exists():
            raise FileExistsError(path)
        if shutil.disk_usage(root).free < 11 * sum(p.numel() for p in text.parameters()):
            raise OSError("检查点空间不足")
        path.mkdir(exist_ok=True)
    dist.barrier()
    for prefix, module in groups(text):
        weights = {"language_model." + prefix + "." + k: v.cpu() for k, v in module.state_dict().items()}
        _write_shard(weights, path / f"{prefix}.safetensors")
        del weights
        aux = {
            key + "." + k: v.cpu()
            for key, _ in module.named_parameters()
            for k, v in states[prefix + "." + key].items()
        }
        _write_shard(aux, path / f"{prefix}.optim.safetensors")
        del aux
    dist.barrier()
    if dist.get_rank() == 0:
        atomic(path / "progress.json", progress)
        atomic(root / "latest.json", {"directory": name})
        for old in root.glob("step-*-*"):
            if (
                old != path
                and (old / "progress.json").exists()
                and not json.loads((old / "progress.json").read_text()).get("milestone")
            ):
                shutil.rmtree(old)
    dist.barrier()


@torch.no_grad()
def restore(path: Path, text, states, *, optimizer_only=False):
    for prefix, module in groups(text):
        if not optimizer_only:
            with safe_open(path / f"{prefix}.safetensors", framework="pt") as f:
                for k, w in module.state_dict().items():
                    w.copy_(f.get_tensor("language_model." + prefix + "." + k))
        with safe_open(path / f"{prefix}.optim.safetensors", framework="pt") as f:
            for key, p in module.named_parameters():
                names = ("error", "row", "col") if p.ndim == 2 else ("error", "row")
                states[prefix + "." + key] = {k: f.get_tensor(key + "." + k).to(p.device) for k in names}
    return json.loads((path / "progress.json").read_text())


def export(base, path, progress):
    """复用当前检查点的文本分片，以原生 Karpo 键名装配完整目录。"""
    source, output = base / "G0", base / "model"
    output.mkdir(exist_ok=True)
    for name in (
        "config.json",
        "tokenizer.json",
        "tokenizer_config.json",
        "chat_template.jinja",
        "decision_config.json",
        "readout.safetensors",
    ):
        shutil.copyfile(source / name, output / name)
    index = json.loads((source / "model.safetensors.index.json").read_text())
    weights = index["weight_map"]
    vision = {}
    for key, file in weights.items():
        if not key.startswith("language_model."):
            with safe_open(source / file, framework="pt") as f:
                vision[key] = f.get_tensor(key)
            weights[key] = "vision.safetensors"
    save_file(vision, output / "vision.safetensors")
    for file in path.glob("*.safetensors"):
        if file.name.endswith(".optim.safetensors"):
            continue
        dst = output / file.name
        if not dst.exists():
            dst.hardlink_to(file)
        elif not dst.samefile(file):
            raise FileExistsError(dst)
        with safe_open(dst, framework="pt") as f:
            for key in f.keys():
                if key not in weights:
                    raise KeyError(key)
                weights[key] = file.name
    if any(name.startswith("model-") for name in weights.values()):
        raise ValueError("导出缺少文本张量")
    atomic(output / "model.safetensors.index.json", index)
    hashes = {}
    for file in sorted(output.glob("*.safetensors")):
        with file.open("rb") as stream:
            hashes[file.name] = hashlib.file_digest(stream, "sha256").hexdigest()
    atomic(
        output / "manifest.json",
        dict(
            **progress,
            weights_sha256=hashes,
            base_revision="G0",
            module="backbone",
            experiment_id="g0/backbone/002",
            interface_version="G0",
            metrics={"validation_ce": progress["history"][-1][1]},
        ),
    )
