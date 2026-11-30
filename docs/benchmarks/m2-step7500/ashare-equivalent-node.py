"""Retain the exact native packing profile on an attested equivalent GB10 node."""

import json
import os
import socket
import sqlite3
import sys
from contextlib import closing
from pathlib import Path

import infer_m2_final_ashare as runner
import run_benchmarks as external
from kurumi.m2_final_ashare import atomic_json, file_sha


def read(path):
    return json.loads(path.read_bytes())


def main():
    ledger_root = Path(sys.argv[sys.argv.index("--output") + 1]).resolve() / runner.MODEL_KEY
    stage = ledger_root.parent.parent
    plan = read(stage / "ashare-node-switch.json")
    prior = read(ledger_root / "FIRST_PREDICTIONS.json")
    other = read(stage / "gb10-external-first.json")
    profile_path = ledger_root / "profile.json"
    profile = read(profile_path)
    with closing(sqlite3.connect((ledger_root / "predictions.sqlite").as_uri() + "?mode=ro", uri=True)) as db:
        baseline = json.loads(db.execute("SELECT data FROM identity").fetchone()[0])
        count = db.execute("SELECT count(*) FROM predictions").fetchone()[0]
    pinned = baseline["runtime"]
    actual = runner.hardware()
    expected = pinned | {"memory_bytes": plan["destination_memory_bytes"]}
    if (baseline != profile["identity"] or plan["model_manifest_sha256"] != baseline["model"]["final"]["model_manifest_sha256"]
            or plan["slurm_job_id"] != os.environ.get("SLURM_JOB_ID") or socket.gethostname() != plan["destination"]
            or count < plan["predictions_retained"] or actual != expected
            or abs(actual["memory_bytes"] - pinned["memory_bytes"]) != 20480
            or file_sha(profile_path) != plan["profile_sha256"] or profile["chosen"]["attention"] != "native"
            or profile["chosen"]["pack_tokens"] != 4096 or actual["memory_bytes"] <= profile["chosen"]["peak_reserved_bytes"]
            or actual["name"] != "NVIDIA GB10" or prior["probe"] != other["probe"]):
        raise ValueError("The replacement GB10 must reproduce the same model, native profile and runtime capability")
    verify_probe = external.verify_m2_probe

    def verify(decider, frozen, files):
        tested = verify_probe(decider, frozen, files)
        if tested != prior["probe"]:
            raise ValueError("Same-identity replacement GB10 changed the frozen native probe")
        receipt = plan | {"physical_runtime": actual, "pinned_ledger_runtime": pinned, "matched_probe": tested}
        atomic_json(stage / "ashare-node-equivalence.json", receipt)
        return tested

    # The ledger identity remains immutable. Physical runtime and every batch's node are recorded independently.
    runner.hardware = lambda: pinned
    external.verify_m2_probe = verify
    runner.main()


if __name__ == "__main__":
    main()
