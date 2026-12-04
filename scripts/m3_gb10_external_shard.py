#!/usr/bin/env python
"""Evaluate disjoint final M3 benchmarks in the original response directories."""

import argparse
import fcntl
import os
import socket
import tomllib
from pathlib import Path

import run_benchmarks as benchmark
from m3_gb10_identity import receive


LANES = {
    "bigdata-acl": ("finben_bigdata", "finben_acl"),
    "alphafin-pi": ("alphafin_test", "pi_round2_full"),
}


def evaluate(runtime_path, receipt_path, lane, stop):
    runtime = tomllib.loads(runtime_path.read_text(encoding="utf-8"))
    frozen, published = receive(receipt_path)
    if published["step"] != 7500 or runtime["model"]["key"] != "karpo-m3":
        raise ValueError("Parallel external evaluation requires the published final M3 checkpoint")

    protocol = tomllib.loads(benchmark.PROTOCOL.read_text(encoding="utf-8"))
    lock_path = benchmark.ROOT / protocol["sources_lock"]
    lock = benchmark.read_json(lock_path)["benchmarks"]
    paths = runtime["paths"]
    data = Path(paths["data_root"])
    run_id = f"{published['run_id']}-step-{published['step']:08d}"
    run = Path(paths["run_root"]) / "karpo-m3" / run_id
    manifest_path = runtime_path.parent / f"external-{lane}.json"
    complete_path = runtime_path.parent / f"external-{lane}-complete.json"

    # The serial worker holds this lock exclusively. Both parallel workers can
    # hold it while writing their disjoint benchmark response files.
    with (run / ".lock").open("a") as guard:
        fcntl.flock(guard, fcntl.LOCK_SH | fcntl.LOCK_NB)
        initial = benchmark.read_json(run / "run_manifest.json")
        identity = initial["identity"]
        adapter_sha = benchmark.sha256(Path(benchmark.adapters.__file__))
        datasets, inputs = benchmark.load_datasets(data, protocol["benchmark_order"], lock, adapter_sha)
        if (identity["model"]["published"] != published or identity["model"]["frozen"] != frozen
                or identity["inputs"] != inputs or identity["adapter_sha256"] != adapter_sha
                or identity["protocol_sha256"] != benchmark.sha256(benchmark.PROTOCOL)
                or identity["sources_lock_sha256"] != benchmark.sha256(lock_path)):
            raise ValueError("The parallel worker differs from the original external evaluation")

        selected = {key: datasets[key] for key in LANES[lane]}
        digest = identity["cache_identity_sha256"]
        results = {}
        for key, rows in selected.items():
            directory = run / key
            directory.mkdir(exist_ok=True)
            (directory / "errors.jsonl").touch(exist_ok=True)
            results[key] = benchmark.saved_responses(directory, rows, recover=True, cache_identity=digest)

        def score_complete(key):
            if not (run / key / "metrics.json").is_file():
                metrics = benchmark.score_dataset(
                    run, key, selected[key], results[key], data, lock[key], protocol, runtime, identity["model"]
                )
                print(f"scored {key}: {metrics['success']}/{metrics['expected']}", flush=True)

        pending = {}
        for key, rows in selected.items():
            if len(results[key]) == len(rows):
                score_complete(key)
            else:
                pending[key] = rows

        manifest = {
            "published": published, "cache_identity_sha256": digest, "benchmarks": list(selected),
            "job": os.environ["SLURM_JOB_ID"], "node": socket.gethostname(), "state": "RUNNING",
            "started_utc": benchmark.now(),
        }
        if "gpu" in initial:
            manifest["gpu"] = initial["gpu"]
        benchmark.write_json(manifest_path, manifest)
        if pending and not stop.exists():
            benchmark.model_forward(runtime, identity, manifest, manifest_path, pending, results, run,
                                    stop_file=stop, on_dataset=score_complete)
        counts = {key: len(records) for key, records in results.items()}
        complete = all(counts[key] == len(rows) for key, rows in selected.items())
        manifest.update(state="COMPLETE" if complete else "PARTIAL", coverage=counts, ended_utc=benchmark.now())
        benchmark.write_json(manifest_path, manifest)
    if complete:
        benchmark.write_json(complete_path, manifest)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--runtime", type=Path, required=True)
    parser.add_argument("--receipt", type=Path, required=True)
    parser.add_argument("--lane", choices=LANES, required=True)
    parser.add_argument("--stop", type=Path, required=True)
    args = parser.parse_args()
    evaluate(args.runtime, args.receipt, args.lane, args.stop)
