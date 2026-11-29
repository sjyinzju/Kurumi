"""Evaluate a disjoint native A-share packing suffix and merge its committed batches."""

import argparse
import contextlib
import fcntl
import hashlib
import json
import os
import shutil
import sqlite3
import sys
import tempfile
from pathlib import Path


STAGES = ("calibration", "test_priority", "test_remaining")
MODEL = "m2_step4800"
CHUNK = 256


def read(path):
    return json.loads(path.read_bytes())


def packs(view, rows, budget):
    return [{row[1]: row[-1] for row in group}
            for start in range(0, len(rows), CHUNK)
            for group in view.batches(rows[start:start + CHUNK], "compact", budget, optimize=True)]


@contextlib.contextmanager
def exclusive(directory):
    directory.mkdir(parents=True, exist_ok=True)
    with (directory / "worker.lock").open("a") as worker:
        fcntl.flock(worker, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield


def suffix(args, runner, view, stages, lock, inputs, primary, side):
    profile = (primary / "profile.json").read_bytes()
    with exclusive(side):
        path = side / "profile.json"
        if path.exists() and path.read_bytes() != profile:
            raise ValueError("Supplemental worker must use the primary ledger's pinned profile")
        path.write_bytes(profile)
        subset = dict.fromkeys(STAGES, []) | {"test_remaining": stages["test_remaining"][args.boundary:]}
        runner.infer(args, side, view, subset, lock, inputs)


def database(path):
    return sqlite3.connect(path.as_uri() + "?mode=ro&immutable=1", uri=True)


def extract(db):
    db.row_factory = sqlite3.Row
    if db.execute("PRAGMA quick_check").fetchone()[0] != "ok" or db.execute("PRAGMA foreign_key_check").fetchone():
        raise ValueError("Invalid SQLite batch log")
    ledger_identity = read_identity(db)
    batches = [dict(r) for r in db.execute("SELECT * FROM batches ORDER BY id")]
    by_batch = {batch["id"]: [] for batch in batches}
    for row in db.execute("SELECT sample_id,logits,tokens,batch FROM predictions"):
        by_batch[row["batch"]].append((row["sample_id"], row["logits"], row["tokens"]))
    for batch in batches:
        predictions = by_batch[batch["id"]]
        if len(predictions) != batch["originals"] or sum(row[2] for row in predictions) != batch["tokens"]:
            raise ValueError("A committed batch does not contain all of its samples or tokens")
    return ledger_identity, batches, by_batch


def read_identity(db):
    (value,) = db.execute("SELECT data FROM identity").fetchone()
    return json.loads(value)


def groups(batches, predictions):
    return [(batch["stage"], {sid: tokens for sid, _, tokens in predictions[batch["id"]]}) for batch in batches]


def merge(args, runner, view, stages, primary, side):
    part_done = read(side / "complete.json")
    if part_done["stage"] != "complete" or part_done["selected"] != len(stages["test_remaining"]) - args.boundary:
        raise ValueError("The supplemental worker did not complete its full preassigned suffix")
    source = side / "predictions.sqlite"
    ledger = primary / "predictions.sqlite"
    profile = read(primary / "profile.json")
    profile_sha = runner.file_sha(primary / "profile.json")
    with exclusive(primary), exclusive(side):
        if runner.file_sha(source) != part_done["ledger_sha256"] or runner.file_sha(side / "profile.json") != profile_sha:
            raise ValueError("Sealed supplemental predictions or profile changed before merge")
        receipt = side / "merge_receipt.json"
        pending_receipt = side / "merge_prepared.json"
        before = runner.file_sha(ledger)
        if receipt.exists():
            print(receipt.read_text(), flush=True)
            return
        if pending_receipt.exists() and read(pending_receipt)["merged_primary_sha256"] == before:
            os.replace(pending_receipt, receipt)
            print(receipt.read_text(), flush=True)
            return
        with contextlib.closing(database(ledger)) as left, contextlib.closing(database(source)) as right:
            li, lb, lp = extract(left)
            ri, rb, rp = extract(right)
        if li != ri or li != profile["identity"] or any(batch["job"] != "4460" or batch["node"] != "pgx03" for batch in rb):
            raise ValueError("Supplemental run and primary model or hardware identity disagree")
        budget = profile["chosen"]["pack_tokens"]
        expected_prefix = [(stage, group) for stage in STAGES for group in packs(
            view, stages[stage][:args.boundary] if stage == "test_remaining" else stages[stage], budget)]
        expected_suffix = [("test_remaining", group) for group in packs(
            view, stages["test_remaining"][args.boundary:], budget)]
        if groups(lb, lp) != expected_prefix[:len(lb)] or groups(rb, rp) != expected_suffix:
            raise ValueError("Ledgers do not match the disjoint full-pack native split")
        if not lb or lb[-1]["stage"] != "test_remaining":
            raise ValueError("Primary must have completed the calibration and priority cohorts")

        backup = side / "primary-before-merge.sqlite"
        if not backup.exists():
            shutil.copy2(ledger, backup)
        if runner.file_sha(backup) != before:
            raise ValueError("Primary backup differs from the committed ledger")
        with tempfile.TemporaryDirectory(prefix=".merge-", dir=primary) as scratch:
            merged = Path(scratch) / "predictions.sqlite"
            shutil.copy2(ledger, merged)
            with contextlib.closing(sqlite3.connect(merged)) as db, db:
                db.execute("PRAGMA synchronous=FULL")
                db.execute("PRAGMA foreign_keys=ON")
                for batch in rb:
                    id_before = batch.pop("id")
                    insert = db.execute("INSERT INTO batches(stage,job,restart,node,originals,tokens,forward_seconds,seconds) "
                                        "VALUES (:stage,:job,:restart,:node,:originals,:tokens,:forward_seconds,:seconds)", batch)
                    db.executemany("INSERT INTO predictions VALUES (?,?,?,?)",
                                   [(sid, logits, tokens, insert.lastrowid) for sid, logits, tokens in rp[id_before]])
                _, joined, predictions = extract(db)
                expected = expected_prefix[:len(lb)] + expected_suffix
                if groups(joined, predictions) != expected:
                    raise ValueError("Merged native packs differ from independently checked inputs")
            after = runner.file_sha(merged)
            runner.write_json(pending_receipt, {
                "job_id": "4460", "node": "pgx03", "primary_prefix_end": args.boundary,
                "added_originals": part_done["selected"], "added_batches": len(rb),
                "previous_primary_sha256": before, "suffix_sha256": part_done["ledger_sha256"],
                "merged_primary_sha256": after, "packing_profile_sha256": profile_sha,
                "model_manifest_sha256": li["model"]["interim"]["model_manifest_sha256"],
                "suffix_ids_sha256": hashlib.sha256("\n".join(sid for _, group in expected_suffix for sid in group).encode()).hexdigest(),
            })
            os.replace(merged, ledger)
        os.replace(pending_receipt, receipt)
        runner.log("merged_suffix", suffix_originals=part_done["selected"], boundary=args.boundary, ledger_sha256=after)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("infer", "merge"))
    for name in ("root", "code", "inputs", "run", "stop"):
        parser.add_argument(f"--{name}", required=True, type=Path)
    parser.add_argument("--boundary", required=True, type=int)
    args = parser.parse_args()
    sys.path.insert(0, str(args.code / "scripts"))
    import infer_ashare_return_benchmark as runner

    args.model = MODEL
    args.interim_receipt = args.run / "gb10_stage_received.json"
    args.priority_only = False
    lock_path = args.code / "configs/benchmarks/ashare_return_v1.json"
    lock = read(lock_path)
    view, stages, inputs = runner.inputs(args.inputs, lock_path, lock)
    with contextlib.closing(view.db):
        if not 0 < args.boundary < len(stages["test_remaining"]) or args.boundary % CHUNK:
            raise ValueError("The fixed split must fall between complete native packing chunks")
        primary = args.run / "ashare" / MODEL
        side = primary.with_name(f"{MODEL}_suffix_{args.boundary}")
        if args.action == "infer":
            suffix(args, runner, view, stages, lock, inputs, primary, side)
        else:
            merge(args, runner, view, stages, primary, side)


if __name__ == "__main__":
    main()
