"""Join qualified, sealed acquisition shards to a copy of the formal M3 catalog."""

from __future__ import annotations

import argparse
import os
from collections import defaultdict
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

from kurumi.cn_m3_enhance import merge_partition
from kurumi.cn_text_sources import file_hash, read_json, write_json


def merge_year(base, target, sources, tokenizer):
    temp = target.with_name("restore.parquet")
    try:
        os.link(base, temp)
        counts = merge_partition(temp, sources, tokenizer)
        temp.replace(target)
    finally:
        temp.unlink(missing_ok=True)
    return target.parent.name, {"sha256": file_hash(target), "counts": counts}


def merge_catalog(legacy, acquisition, output, tokenizer, workers):
    source_root = acquisition.parent.resolve()
    signature = read_json(acquisition)
    if signature["baseline_manifest_sha256"] != file_hash(legacy / "manifest.json"):
        raise ValueError("Acquisition receipts refer to another published catalog")
    if not signature.get("freeze_acquisition_before_selection"):
        raise ValueError("Acquisition has not been finalized")
    source_files = defaultdict(list)
    for group in signature["issued_source_candidates"].values():
        for info in group["index"]:
            source = (source_root / info["path"]).resolve()
            if not source.is_relative_to(source_root) or source.stat().st_size != info["bytes"]:
                raise ValueError(f"Source partition differs from acquisition receipt: {source}")
            if file_hash(source) != info["sha256"]:
                raise ValueError(f"Source partition checksum differs from acquisition receipt: {source}")
            source_files[source.parent.name].append(source)
    old_paths = sorted((legacy / "documents").glob("year=*/part.parquet"))
    if output.resolve().is_relative_to(legacy.resolve()) or not old_paths:
        raise ValueError("Provide a separate output and a complete baseline")
    if source_files.keys() - {path.parent.name for path in old_paths}:
        raise ValueError("One or more acquisition years fall outside the baseline calendar")
    receipt = output / "acquisition_merge.json"
    if receipt.exists():
        saved = read_json(receipt)
        if file_hash(acquisition) != saved["acquisition_sha256"]:
            raise ValueError("The completed catalog depends on another acquisition")
        for year, part in saved["partitions"].items():
            if file_hash(output / "documents" / year / "part.parquet") != part["sha256"]:
                raise ValueError(f"The completed catalog partition changed: {year}")
        return saved
    jobs = []
    with ProcessPoolExecutor(max_workers=workers) as pool:
        for base in old_paths:
            target = output / "documents" / base.parent.name / base.name
            target.parent.mkdir(parents=True, exist_ok=True)
            jobs.append(pool.submit(merge_year, base, target, source_files[base.parent.name], tokenizer))
        partitions = {}
        for job in jobs:
            key, part = job.result()
            partitions[key] = part
            print(key, sum(n for k, n in part["counts"].items() if k.startswith("documents/")), flush=True)
    result = {"acquisition_sha256": file_hash(acquisition), "partitions": partitions}
    write_json(receipt, result)
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for arg in ("legacy", "acquisition", "output", "tokenizer"):
        parser.add_argument("--" + arg, required=True, type=Path)
    parser.add_argument("--workers", type=int, default=3)
    args = parser.parse_args()
    merge_catalog(args.legacy, args.acquisition, args.output, args.tokenizer, args.workers)
