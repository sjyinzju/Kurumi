"""Seal the two completed stage7500 lanes against the same terminal manifest."""

import argparse
import sys
from pathlib import Path

from kurumi.m2_final_ashare import atomic_json, file_sha, read
from kurumi.m2_step7500_archive import EVAL_ID, SOURCE
from m2_final_dual_state import COVERAGE, external_complete
from m2_step7500_pi import PI_QUESTIONS


def external_closure(stage, identity):
    root = stage / "external/karpo-m2" / EVAL_ID
    manifest = external_complete(root, identity, EVAL_ID)
    if manifest is None:
        return None
    track = root / "pi_round2_full/replay/rounds/round2/full"
    policies = track / "policies.json"
    if not policies.is_file():
        return None
    record = read(policies)
    if (record["decisions"] != 90 or record["questions"] != PI_QUESTIONS
            or set(record["policies"]) != {"pick>=0.5", "pick"}
            or any(file_sha(track / name) != digest for name, digest in record["files_sha256"].items())):
        raise ValueError("Both PI policies must replay the same 90 original benchmark rows")
    files = [manifest, policies, root / "summary.csv", stage / "gb10-external-first.json"]
    for key, count in COVERAGE.items():
        metrics = root / key / "metrics.json"
        if read(metrics)["success"] != count:
            raise ValueError(f"Incomplete metrics for {key}")
        files.extend((metrics, root / key / "responses.jsonl"))
    output = stage / "external-complete.json"
    closure = {**identity, "state": "COMPLETE", "eval_run_id": EVAL_ID, "coverage": COVERAGE,
               "files_sha256": {str(path.relative_to(stage)): file_sha(path) for path in files}}
    if output.exists():
        if read(output) != closure:
            raise ValueError("Completed external artifacts changed")
    else:
        atomic_json(output, closure)
    return output


def ashare_closure(stage, identity):
    path = stage / "ashare-complete.json"
    if not path.is_file():
        return None
    closure = read(path)
    if (closure["state"] != "COMPLETE" or closure["calibration_originals"] != 2000
            or closure["test_originals"] != 6000 or closure["selected_update"] != 7500
            or any(closure[key] != identity[key] for key in ("run_id", "hf_complete_commit", "model_manifest_sha256"))
            or file_sha(Path(closure["ledger"])) != closure["ledger_sha256"]):
        raise ValueError("A-share closure does not identify the complete terminal checkpoint run")
    result_path = Path(closure["result_manifest"])
    result = read(result_path)
    if (file_sha(result_path) != closure["result_manifest_sha256"]
            or any(file_sha(result_path.parent / name) != digest for name, digest in result["files_sha256"].items())):
        raise ValueError("A-share published files differ from their completed ledger")
    return path


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("external", "both"))
    parser.add_argument("stage", type=Path)
    parser.add_argument("run")
    args = parser.parse_args()
    stage = args.stage.resolve()
    received = read(stage / "gb10-received.json")
    if (args.run != EVAL_ID or received["gb10_received_verified"] is not True or received["selected_update"] != 7500
            or received["source_checkpoint"] != SOURCE or received["training_originals"] != 60000):
        raise ValueError("Evaluation receipt must be the step7500 candidate after 60,000 training originals")
    identity = {key: received[key] for key in ("run_id", "model_manifest_sha256", "hf_complete_commit",
                                              "selected_update", "source_checkpoint")}
    paths = {"external": external_closure(stage, identity)}
    if args.action == "both":
        paths["ashare"] = ashare_closure(stage, identity)
    if any(path is None for path in paths.values()):
        sys.exit(3)
    if args.action == "both":
        result = identity | {"eval_run_id": EVAL_ID, "state": "COMPLETE", "lanes": {
            key: {"path": str(path), "sha256": file_sha(path)} for key, path in paths.items()}}
        output = stage / "DUAL_COMPLETE.json"
        if output.exists():
            if read(output) != result:
                raise ValueError("Completed dual receipt differs from the individual closures")
        else:
            atomic_json(output, result)


if __name__ == "__main__":
    main()
