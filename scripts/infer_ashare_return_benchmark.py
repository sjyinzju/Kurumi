"""Run resumable GB10-only Karpo inference over the frozen A-share sample list."""

from __future__ import annotations

import argparse
import contextlib
import fcntl
import json
import os
import socket
import sqlite3
import subprocess
import time
from datetime import datetime, timezone
from pathlib import Path

import numpy as np
import pyarrow.parquet as pq
import torch
import transformers

from kurumi import m2_step2500, m2_step4800
from kurumi.cn_efficiency_data_v2 import CLASSES, file_sha
from kurumi.cn_efficiency_init import validate_frozen_m1, verify_original_model
from kurumi.cn_efficiency_train import View, native_source_hashes
from kurumi.karpo_numeric import TASK_IDS, KarpoNumericEncoder
from kurumi.m1_model import frozen_identity, load_frozen, write_json

INTERIM_MODELS = {model.MODEL_KEY: model.verify_received for model in (m2_step2500, m2_step4800)}
PROFILES = (("native", 4096), ("native", 8192), ("native", 16384), ("native", 24576),
            ("triton", 4096), ("triton", 8192), ("triton", 16384))
STAGES = ("calibration", "test_priority", "test_remaining")


def now():
    return datetime.now(timezone.utc).isoformat()


def log(event, **data):
    print(json.dumps({"event": event, "at": now(), **data}, allow_nan=False), flush=True)


def inputs(directory, lock_path, lock):
    manifest = json.loads((directory / "input_manifest.json").read_bytes())
    selection_path = directory / "selection.json"
    selection = json.loads(selection_path.read_bytes())
    expected = {
        "selection.json": manifest["selection_sha256"],
        "samples.parquet": selection["files_sha256"]["samples.parquet"],
        "native.sqlite": manifest["native_cache_sha256"],
    }
    if file_sha(lock_path) != selection["lock_sha256"]:
        raise ValueError("Benchmark lock differs from the selected inputs")
    for name, sha in expected.items():
        if file_sha(directory / name) != sha:
            raise ValueError(f"Inference input differs from its sealed digest: {name}")
    view = View(directory / "native.sqlite")
    if view.manifest != manifest["native"] or view.manifest["native_source_files_sha256"] != native_source_hashes():
        raise ValueError("Native cache provenance does not match its manifest and runtime source")
    if (view.manifest["native_revision"] != lock["model"]["native_revision"]
            or view.manifest["provenance"]["input_recipe"] != "v3_final_full60"):
        raise ValueError("Expected the frozen V3 full-60 native input")
    samples = pq.read_table(directory / "samples.parquet").to_pylist()
    by_id = {row["sample_id"]: row for row in samples}
    if len(by_id) != len(samples):
        raise ValueError("Duplicate sample ID in the evaluation list")
    stages = {stage: [] for stage in STAGES}
    for segment, split in (("fit", "calibration"), ("confirm", "test")):
        for rows in view.rows(segment, 256):
            for row in rows:
                _, sid, targets, weight, _, _ = row
                sample = by_id.pop(sid)
                if (sample["split"] != split or sample["weight"] != weight
                        or json.loads(targets) != [sample[k] if sample[k] is not None else -1 for k in CLASSES]):
                    raise ValueError(f"Cache metadata differs from the evaluation list at {sid}")
                stage = split if split == "calibration" else f"test_{'priority' if sample['priority'] else 'remaining'}"
                stages[stage].append(row)
    expected_counts = (lock["calibration"]["size"], lock["test_priority"]["size"],
                       lock["test"]["size"] - lock["test_priority"]["size"])
    if by_id or tuple(map(len, stages.values())) != expected_counts:
        raise ValueError("Evaluation list and native cache have different sample coverage")
    return view, stages, expected


def hardware():
    if not os.environ.get("SLURM_JOB_ID") or os.environ.get("SLURM_JOB_PARTITION") != "gpu":
        raise RuntimeError("Formal inference requires a Slurm GPU allocation")
    gpu = torch.cuda.get_device_properties(0)
    if torch.cuda.device_count() != 1 or "GB10" not in gpu.name:
        raise RuntimeError(f"Each worker must see exactly one GB10, got {gpu.name}")
    return {"name": gpu.name, "capability": [gpu.major, gpu.minor], "cuda": torch.version.cuda,
            "memory_bytes": gpu.total_memory, "torch": torch.__version__, "transformers": transformers.__version__}


def load_identity(root, model, lock, view, interim_receipt=None):
    base = root / "models/karpo-decision-31B"
    provenance = root / "runs/setup/model-manifest.json"
    frozen_path = root / "models/kurumi-m1" / lock["m1_train_run_id"] / "frozen/manifest.json"
    identity = verify_original_model(base, provenance, lock["repo_id"], lock["revision"])
    if (identity["provenance_sha256"] != lock["provenance_sha256"]
            or file_sha(base / "tokenizer.json") != lock["tokenizer_sha256"]):
        raise ValueError("Base manifest or tokenizer differs from the frozen benchmark identity")
    encoder = KarpoNumericEncoder.from_checkpoint(base, encoder_revision=lock["native_revision"])
    if encoder.tokenizer_revision != view.manifest["tokenizer_revision"]:
        raise ValueError("Checkpoint tokenizer and decision template differ from the CPU-encoded requests")
    import karpo_decision

    package = Path(karpo_decision.__file__).resolve().parent
    revision = subprocess.check_output(["git", "-C", str(package), "rev-parse", "HEAD"], text=True).strip()
    if revision != lock["native_revision"]:
        raise ValueError("Unexpected Karpo source revision")
    identity.update(native_revision=revision, tokenizer_sha256=lock["tokenizer_sha256"],
                    tokenizer_revision=encoder.tokenizer_revision)
    frozen = None
    if model == "m1":
        frozen = frozen_identity(frozen_path)
        actual = validate_frozen_m1(frozen, frozen["config"], identity, revision)
        if (actual["manifest_sha256"] != lock["m1_manifest_sha256"]
                or actual["train_run_id"] != lock["m1_train_run_id"]
                or actual["selected_epoch"] != lock["m1_selected_epoch"]
                or actual["weights_sha256"] != lock["m1_weights_sha256"]):
            raise ValueError("Expected the frozen M1 epoch 1 LoRA and Readout")
        identity["frozen"] = actual
    elif model in INTERIM_MODELS:
        manifest, interim = INTERIM_MODELS[model](interim_receipt)
        frozen = frozen_identity(manifest)
        original = frozen["identity"]
        if (original["base_provenance"] != identity["provenance_sha256"]
                or original["base_revision"] != identity["revision"]
                or original["original_readout"] != identity["readout_sha256"]
                or original["tokenizer_revision"] != encoder.tokenizer_revision
                or original["native_source_files_sha256"] != view.manifest["native_source_files_sha256"]):
            raise ValueError(f"{model} expects a different original base or native encoder")
        identity["interim"] = interim
    return base, frozen, identity


def ledger(path, identity):
    db = sqlite3.connect(path, timeout=10)
    db.execute("PRAGMA journal_mode=DELETE")
    db.execute("PRAGMA synchronous=FULL")
    db.execute("PRAGMA foreign_keys=ON")
    db.executescript("""
        CREATE TABLE IF NOT EXISTS identity (data TEXT PRIMARY KEY);
        CREATE TABLE IF NOT EXISTS batches (
            id INTEGER PRIMARY KEY, stage TEXT NOT NULL, job TEXT NOT NULL, restart INTEGER NOT NULL,
            node TEXT NOT NULL, originals INTEGER NOT NULL, tokens INTEGER NOT NULL,
            forward_seconds REAL NOT NULL, seconds REAL NOT NULL
        );
        CREATE TABLE IF NOT EXISTS predictions (
            sample_id TEXT PRIMARY KEY, logits TEXT NOT NULL, tokens INTEGER NOT NULL,
            batch INTEGER NOT NULL REFERENCES batches(id)
        );
    """)
    pinned = json.dumps(identity, sort_keys=True, allow_nan=False)
    old = db.execute("SELECT data FROM identity").fetchall()
    if old and old != [(pinned,)]:
        raise ValueError("Prediction ledger belongs to another model, code, input or runtime")
    if not old:
        with db:
            db.execute("INSERT INTO identity VALUES (?)", (pinned,))
    return db


def forward(decider, decoded):
    if any(len(parts) != 1 or parts[0].keys != TASK_IDS for parts in decoded):
        raise ValueError("Expected a single full native plan with the three original decisions")
    sequences = [parts[0] for parts in decoded]
    start = time.perf_counter()
    results = decider.logits(sequences)
    elapsed = time.perf_counter() - start
    logits = np.stack([torch.stack(item).numpy() for item in results])
    if logits.shape != (len(sequences), 3, 7) or not np.isfinite(logits).all():
        raise ValueError("Invalid native Readout logits")
    return logits, elapsed


def attention(decider, implementation):
    decider.model.global_attend = None
    if implementation == "triton":
        from karpo_decision.families.gemma.triton_attention import enable

        enable(decider.model, decider.max_length)


def probabilities(logits):
    mass = np.exp(logits - logits.max(axis=-1, keepdims=True))
    return mass / mass.sum(axis=-1, keepdims=True)


def profile(decider, view, rows, path, resume_identity):
    if path.exists():
        receipt = json.loads(path.read_bytes())
        if receipt["identity"] != resume_identity:
            raise ValueError("Profile receipt belongs to a different run")
        return receipt
    rows = rows[:12]
    results, reference = [], None
    for implementation, budget in PROFILES:
        row = {"attention": implementation, "pack_tokens": budget}
        try:
            attention(decider, implementation)
            groups = view.batches(rows, "compact", budget, optimize=True)
            forward(decider, view.decode(groups[0]))
            torch.cuda.reset_peak_memory_stats()
            start = time.perf_counter()
            predictions = {}
            for group in groups:
                values, _ = forward(decider, view.decode(group))
                predictions.update((record[1], val) for record, val in zip(group, values, strict=True))
            seconds = time.perf_counter() - start
            logits = np.stack([predictions[record[1]] for record in rows])
            if reference is None:
                reference = logits
            discrepancy = np.abs(logits - reference)
            max_abs = float(discrepancy.max())
            mean_abs = float(discrepancy.mean())
            max_prob = float(np.abs(probabilities(logits) - probabilities(reference)).max())
            tokens = sum(r[-1] for g in groups for r in g)
            memory = torch.cuda.max_memory_reserved()
            row.update(
                originals=len(rows), pack_count=len(groups), tokens=tokens, seconds=seconds,
                originals_per_second=len(rows)/seconds, tokens_per_second=tokens/seconds,
                max_logit_delta=max_abs, mean_logit_delta=mean_abs, max_probability_delta=max_prob,
                peak_reserved_bytes=memory,
                accepted=max_abs <= 0.05 and mean_abs <= 0.012 and max_prob <= 0.01
                and memory < (100 << 30),
            )
        except (RuntimeError, ValueError) as exc:
            if reference is None:
                raise
            row.update(accepted=False, error=str(exc))
        finally:
            torch.cuda.empty_cache()
        results.append(row)
        log("profile", model=resume_identity["model_key"], **row)
    chosen = max((row for row in results if row["accepted"]), key=lambda row: row["tokens_per_second"])
    receipt = {"identity": resume_identity, "sample_ids": [row[1] for row in rows],
               "reference": {"attention": "native", "pack_tokens": 4096}, "candidates": results, "chosen": chosen,
               "validation": {"max_logit_delta": 0.05, "mean_logit_delta": 0.012, "max_probability_delta": 0.01}}
    write_json(path, receipt)
    return receipt


def infer(args, directory, view, stages, lock, files):
    from karpo_decision import checkpoint
    from karpo_decision.decider import Decider

    gpu = hardware()
    base, frozen, model = load_identity(args.root, args.model, lock["model"], view, args.interim_receipt)
    identity = {"schema": lock["schema"], "model_key": args.model, "model": model, "inputs": files,
                "runner_sha256": file_sha(Path(__file__)), "runtime": gpu}
    with contextlib.closing(ledger(directory / "predictions.sqlite", identity)) as db:
        done = {row[0] for row in db.execute("SELECT sample_id FROM predictions")}
        completed_stages = STAGES[:-1] if args.priority_only else STAGES
        job = os.environ["SLURM_JOB_ID"]
        restart = int(os.environ.get("SLURM_RESTART_COUNT", "0"))
        node = socket.gethostname()
        task = {"job": job, "restart": restart, "node": node}

        def checkpoint_progress(stage):
            n, tokens, seconds, forward_seconds = db.execute(
                "SELECT count(*), sum(tokens), sum(seconds), sum(forward_seconds) FROM batches"
            ).fetchone()
            counts = {name: sum(row[1] in done for row in rows) for name, rows in stages.items()}
            result = {"model": args.model, "stage": stage, "selected": sum(counts.values()), "counts": counts,
                      "batches": n, "tokens": tokens or 0, "seconds": seconds or 0,
                      "forward_seconds": forward_seconds or 0, "updated_at": now(), **task}
            if seconds:
                result.update(originals_per_second=len(done)/seconds, tokens_per_second=tokens/seconds)
            write_json(directory / "progress.json", result)
            return result

        if not all(all(row[1] in done for row in stages[stage]) for stage in completed_stages):
            if args.stop.exists():
                return
            log("loading", model=args.model, existing_predictions=len(done), **task)
            start = time.perf_counter()
            ckpt = (load_frozen(base, frozen, "cuda:0") if frozen
                    else checkpoint.load(base, "cuda:0", dtype=torch.bfloat16))
            ckpt.backbone.eval().requires_grad_(False)
            ckpt.readout.eval().requires_grad_(False)
            precision = {"backbone": str(next(ckpt.backbone.parameters()).dtype),
                         "readout": str(ckpt.readout.weight.dtype)}
            if precision != {"backbone": "torch.bfloat16", "readout": "torch.float32"}:
                raise ValueError(f"Unexpected model precision: {precision}")
            decider = Decider(ckpt, max_length=view.manifest["max_length"])
            log("loaded", model=args.model, seconds=time.perf_counter()-start, **precision, **task)
            probe = {}
            if args.model in INTERIM_MODELS:
                from run_benchmarks import verify_m2_probe

                probe = {"probe": verify_m2_probe(decider, frozen, model["interim"]["probe_sha256"])}
                log("verified_interim_probe", **probe, **task)
            chosen = profile(decider, view, stages["calibration"], directory / "profile.json", identity)["chosen"]
            attention(decider, chosen["attention"])
            write_json(directory / "model_identity.json", identity | probe | {"precision": precision,
                       "checkpoint_choice_temperature": ckpt.config.temperatures["choice"], "execution": chosen})
            with torch.inference_mode():
                for stage in completed_stages:
                    rows = stages[stage]
                    for start in range(0, len(rows), 256):
                        groups = view.batches(rows[start:start+256], "compact", chosen["pack_tokens"], optimize=True)
                        for group in groups:
                            if args.stop.exists():
                                log("paused", **checkpoint_progress(stage))
                                return
                            if all(row[1] in done for row in group):
                                continue
                            if any(row[1] in done for row in group):
                                raise ValueError("A previously committed pack is only partly present")
                            t0 = time.perf_counter()
                            logits, elapsed = forward(decider, view.decode(group))
                            tokens = sum(row[-1] for row in group)
                            with db:
                                batch = db.execute(
                                    "INSERT INTO batches(stage,job,restart,node,originals,tokens,"
                                    "forward_seconds,seconds) VALUES (?,?,?,?,?,?,?,?)",
                                    (stage, job, restart, node, len(group), tokens, elapsed, time.perf_counter()-t0),
                                ).lastrowid
                                db.executemany("INSERT INTO predictions VALUES (?,?,?,?)", [
                                    (row[1], json.dumps(val.tolist(), allow_nan=False, separators=(",", ":")),
                                     row[-1], batch) for row, val in zip(group, logits, strict=True)
                                ])
                            done.update(row[1] for row in group)
                            if db.total_changes % 100 < len(group) + 1:
                                log("progress", **checkpoint_progress(stage))
                    log("stage_complete", **checkpoint_progress(stage))
        progress = checkpoint_progress("priority_complete" if args.priority_only else "complete")
        if not args.priority_only:
            write_json(directory / "complete.json", progress | {"ledger_sha256": file_sha(directory / "predictions.sqlite")})


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("root", "inputs", "output", "lock", "stop"):
        parser.add_argument(f"--{name}", type=Path, required=True)
    parser.add_argument("--model", choices=("m0", "m1", *INTERIM_MODELS), required=True)
    parser.add_argument("--priority-only", action="store_true")
    parser.add_argument("--interim-receipt", type=Path)
    args = parser.parse_args()
    if (args.model in INTERIM_MODELS) != (args.interim_receipt is not None):
        parser.error("--interim-receipt identifies the exact M2 model selected by --model")
    directory = args.output / args.model
    directory.mkdir(parents=True, exist_ok=True)
    with (directory / "worker.lock").open("a") as worker:
        fcntl.flock(worker, fcntl.LOCK_EX | fcntl.LOCK_NB)
        lock = json.loads(args.lock.read_bytes())
        view, stages, files = inputs(args.inputs, args.lock, lock)
        with contextlib.closing(view.db):
            infer(args, directory, view, stages, lock, files)


if __name__ == "__main__":
    main()
