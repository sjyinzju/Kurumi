"""Assemble and check the single portable 60k M3 training archive."""

import argparse
import hashlib
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tarfile

from kurumi.cn_text_sources import file_hash, read_json, write_json


def stats_table(stats):
    result = []
    for stage, metrics in stats["cohorts"].items():
        title = "训练" if stage == "train" else "验证"
        t = metrics["tokens"]
        result.append("| " + " | ".join([
            title, f'{metrics["samples"]:,}', f'{t["m2_native"]["mean"]:.1f}',
            f'{t["news_area"]["mean"]:.1f}', f'{t["announcement_area"]["mean"]:.1f}',
            f'{t["m3_native"]["mean"]:.1f}', f'{t["m3_native"]["p50"]:.0f}',
            f'{t["m3_native"]["p95"]:.0f}', f'{t["m3_native"]["max"]:,}',
            f'+{t["m3_increase_vs_m2"]["mean"]:.1f} / +{metrics["net_increase_vs_m2_percent"]:.2f}%',
        ]) + " |")
    return "\n".join(result)


def documentation(stats):
    train = stats["cohorts"]["train"]
    tokens = train["tokens"]
    coverage = train["evidence"]
    return f"""# Kurumi M3 60,000 样本训练包

版本 **{stats["release"]}**。训练为原 M2 V3 的 60,000 条，另附原定 3,000 条验证。`native.sqlite` 是 Karpo 原生 GNA 训练入口，3 个期限为 1、5、20 交易会话，每个期限 7 个收益分档。样本、结构化输入、选项、标签、掩码、权重和顺序均已按 M2 原样本复核。

每条的结构化部分沿用 M2，包括 60 个历史交易会话及当时可得的个股、财务、行业和市场输入。文本使用样本截点前已经公开、且与发行人、历史行业或市场有明确关联的事件。同一期油品观测共用原刊日期，财报表格保留列角色、期别和单位。合同事件保留付款主体、触发条件、期限、计价基数及比例。

## 原生 token

| 分区 | 原样本 | M2 单条平均 | 新闻区新增平均 | 公告区新增平均 | M3 单条平均 | M3 P50 | M3 P95 | M3 最长 | 相对 M2 单条平均增量 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
{stats_table(stats)}

这些数值来自实际编码并通过 SQLite 读回。同一跨来源事件可在联合文本的新闻区共用一个出处。新闻区与公告区的合计为文本实际增加量。

训练原生总量从 M2 的 {tokens["m2_native"]["sum"]:,} 增至 {tokens["m3_native"]["sum"]:,}。相比上一正式 M3 训练预算 {tokens["prior_m3_native"]["sum"]:,}，本包变化 {train["prior_m3_to_delivered_total_change"]:+,}。有效独立事实引用共 {coverage["distinct_fact_occurrences"]:,} 次，平均每条 {coverage["distinct_fact_occurrences"]/train["samples"]:.2f} 条。训练新闻覆盖 {100*coverage["any_news"]/train["samples"]:.2f}%，公告覆盖 {100*coverage["announcement"]/train["samples"]:.2f}%。

## Linux 训练入口

沿用 M2 的固定依赖与基座版本。先在目标训练环境安装匹配 CUDA 的 PyTorch，并按 `requirements-linux.txt` 安装其余依赖。`BASE_MODEL`、`BASE_PROVENANCE`、`M1_MANIFEST` 和 `RUN_DIR` 分别指向原基座权重、权重来源清单、已封存 M1 的 epoch 1 清单和训练输出目录。M1 冻结资产身份见 `m1_source.json`。

```bash
sha256sum -c SHA256SUMS
bash scripts/run_training.sh "$BASE_MODEL" "$BASE_PROVENANCE" "$M1_MANIFEST" "$RUN_DIR"
```

这条命令沿用原 M2 单进程、单 GPU 入口及初始化设置。续跑在最后加 `--resume`。模型权重沿用既有资产路径。CPU 可复查包内的原生训练和验证入口。

```bash
CUDA_VISIBLE_DEVICES=-1 python scripts/verify_training_bundle.py
```

## 包内字段

- `train.parquet`、`validation.parquet` 保存 M2 原样本、监督信号和权重。
- `train_text.parquet`、`validation_text.parquet` 保存实际模型输入的文本，`joint_news` 和 `joint_announcements` 为 GNA 使用的字段。
- `sample_evidence.parquet` 记录逐样本、逐事实的来源与截点。`source_facts.parquet` 保存已选证据的出处、可得时间、历史实体和事实。
- `native_token_counts.parquet` 保存逐原样本 token。`stats.json`、`payload.json` 和 `native.export.json` 保存密度、采样契约和入口核验结果。
"""


def checksums(bundle):
    rows = {}
    for p in sorted(bundle.rglob("*")):
        if p.is_symlink():
            raise ValueError(f"Portable package unexpectedly contains a link: {p}")
        if p.is_file() and p.name != "SHA256SUMS":
            rows[p.relative_to(bundle).as_posix()] = file_hash(p)
    text = "".join(f"{sha}  {rel}\n" for rel,sha in rows.items())
    (bundle / "SHA256SUMS").write_text(text, encoding="utf-8", newline="\n")
    return rows | {"SHA256SUMS": file_hash(bundle / "SHA256SUMS")}


def write_archive(bundle, archive, expected):
    tmp = archive.with_name(archive.name+".part")
    if archive.exists() or tmp.exists():
        raise FileExistsError("The package output path is already in use")
    with tarfile.open(tmp, "w:gz", compresslevel=3) as tar:
        tar.add(bundle, arcname=bundle.name, recursive=True)
    matched = set()
    with tarfile.open(tmp, "r|gz") as tar:
        for item in tar:
            if item.isdir():
                continue
            root, _, relative = item.name.partition("/")
            f = tar.extractfile(item) if item.isfile() else None
            if root != bundle.name or relative not in expected or relative in matched or f is None:
                raise ValueError(f"Unexpected item in the delivered archive: {item.name}")
            with f:
                if hashlib.file_digest(f,"sha256").hexdigest() != expected[relative]:
                    raise ValueError(f"The archived byte stream changed for {relative}")
            matched.add(relative)
    if matched != set(expected):
        raise ValueError("The accessible archive is incomplete")
    tmp.replace(archive)
    sha = file_hash(archive)
    archive.with_name(archive.name+".sha256").write_text(f"{sha}  {archive.name}\n",encoding="ascii",newline="\n")
    return {"absolute_path":archive.resolve().as_posix(),"bytes":archive.stat().st_size,"sha256":sha,"file_count":len(expected)}


def assemble(view, bundle, summary, contracts, archive):
    stats = read_json(summary)
    lookup = read_json(view / "payload.json")
    if file_hash(bundle / "native.sqlite") != stats["training_export"]["sha256"]:
        raise ValueError("The training database changed after native readback")
    for file in ("train.parquet","validation.parquet","train_text.parquet","validation_text.parquet",
                 "sample_evidence.parquet","source_facts.parquet","native_token_counts.parquet",
                 "native_audit.json","frozen.json","payload.json"):
        target = bundle / file
        if not target.exists():
            target.hardlink_to(view / file)
        if file in lookup["files"] and file_hash(target) != lookup["files"][file]:
            raise ValueError(f"The train evidence changed after the native census: {file}")
    shutil.copyfile(summary,bundle/"stats.json")
    shutil.copyfile(contracts,bundle/"restored_contracts.json")
    (bundle/"README.md").write_text(documentation(stats),encoding="utf-8",newline="\n")
    expected=checksums(bundle)
    subprocess.run([sys.executable,"-B",str(bundle/"scripts/verify_training_bundle.py")],
                   cwd=bundle,check=True,env=os.environ | {"CUDA_VISIBLE_DEVICES":"-1"})
    shipped=write_archive(bundle,archive,expected)
    receipt=summary.with_name("shipped-training-package.json")
    write_json(receipt,shipped | {"text_release":stats["release"],"archive_contents_verified":True,
                                     "sqlite_native_loader_cpu_readback":True})
    print(shipped,flush=True)


if __name__ == "__main__":
    p=argparse.ArgumentParser(description=__doc__)
    for name in ("view","bundle","summary","contracts","archive"):
        p.add_argument("--"+name,type=Path,required=True)
    assemble(**vars(p.parse_args()))
