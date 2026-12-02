"""Encode every changed request and verify byte-identical requests against a signed prior view."""

import argparse
from pathlib import Path
from tempfile import TemporaryDirectory

import pyarrow as pa
import pyarrow.parquet as pq
import prepare_cn_m3_view as prepared
from kurumi.cn_text_sources import file_hash, read_json, write_json


def indexed(rows):
    items = rows.to_pylist()
    index = {row["sample_id"]: row for row in items}
    if len(index) != len(items):
        raise ValueError("Duplicate frozen model requests")
    return index


def audit(previous, output, m2, pool, tokenizer, *, checked_replay=None):
    old = previous / "training"
    seal = read_json(previous / "manifest.json")
    expected_counts = {name: count for name, _, count in prepared.SEGMENTS}
    signature = file_hash(previous / "manifest.json")
    receipt = read_json(checked_replay) if checked_replay else None
    if receipt:
        if (receipt["comparison_policy"] != "verified_frozen_native_requests"
                or receipt["replay_manifest_sha256"] != signature):
            raise ValueError("The preceding replay proof belongs to a different set of requests")
        base_sha = receipt["installed_manifest_sha256"]
        stage_sha = signature
    else:
        if seal.get("dataset_status") != "TEXT_READY":
            raise ValueError("The prior encoder census must belong to the installed signed package")
        base_sha = signature
        stage_sha = seal["audited_candidate_manifest_sha256"]
    proof_names = ("native_token_counts.parquet", "native_audit.json", "frozen.json", *(
        f"{key}{text}.parquet" for key in expected_counts for text in ("", "_text")
    ))
    for name in proof_names:
        metadata = receipt["files"][name] if receipt else seal["files"]["training/" + name]
        path = old / name
        if metadata["bytes"] != path.stat().st_size or metadata["sha256"] != file_hash(path):
            raise ValueError(f"The signed prior native view changed: {name}")
    prior_audit = read_json(old / "native_audit.json")
    equality = ("m2_encoded_baseline_equal", "labels_masks_weight_equal", "all_conditions_keep_native_branches_and_readout")
    if prior_audit["sample_count"] != sum(expected_counts.values()) or not all(prior_audit[k] for k in equality):
        raise ValueError("The prior native proof is incomplete")
    if receipt and prior_audit["prior_manifest_sha256"] != base_sha:
        raise ValueError("The preceding replay was checked against a different installed release")
    previous_freeze = read_json(old / "frozen.json")
    frozen = read_json(output / "frozen.json")
    keys = ("m2_package_manifest_sha256", "numeric_manifest_sha256", "train_text_condition", "inference_text_condition")
    if (frozen["status"] != "frozen" or previous_freeze["text_manifest_sha256"] != stage_sha
            or any(previous_freeze[k] != frozen[k] for k in keys)
            or frozen["m2_package_manifest_sha256"] != file_hash(m2 / "manifest.json")):
        raise ValueError("The structured training package, labels or text conditions have changed")
    prior = indexed(pq.read_table(old / "native_token_counts.parquet"))
    if len(prior) != sum(expected_counts.values()):
        raise ValueError("Incorrect prior native census size")
    print("Verifying exact frozen requests against the signed native census", flush=True)
    with TemporaryDirectory(prefix=".changed-native-", dir=output) as stage:
        location = Path(stage)
        changed = set()
        controls = set()
        subset = {}
        for name, expected in expected_counts.items():
            if file_hash(old / f"{name}.parquet") != file_hash(output / f"{name}.parquet"):
                raise ValueError(f"The full frozen labels or row order have changed: {name}")
            snapshots = [indexed(pq.read_table(folder / f"{name}_text.parquet")) for folder in (old, output)]
            before, after = snapshots
            if len(after) != expected or before.keys() != after.keys() or any(prior[id]["split"] != name for id in after):
                raise ValueError(f"Frozen request membership has changed: {name}")
            delta = {id for id in after if before[id] != after[id]}
            changed.update(delta)
            control = next((id for id in after if id not in delta), None)
            if control is not None:
                controls.add(control)
                delta.add(control)
            subset[name] = {"samples": len(delta)}
            pq.write_table(pa.Table.from_pylist([after[id] for id in after if id in delta], schema=prepared.OVERLAY),
                           location / f"{name}_text.parquet", compression="zstd")
        write_json(location / "frozen.json", frozen | {"counts": subset})
        # The partial calculation can be checked only after full inherited lengths are joined below.
        full_packing = prepared.packing_counts
        prepared.packing_counts = lambda *_: {}
        try:
            actual = prepared.audit(m2, pool, tokenizer, location)
        finally:
            prepared.packing_counts = full_packing
        computed = indexed(pq.read_table(location / "native_token_counts.parquet"))
        if (computed.keys() != changed | controls or actual["tokenizer"] != prior_audit["tokenizer"]
                or any(computed[id] != prior[id] for id in controls)
                or any(computed[id]["G0"] != prior[id]["G0"] for id in changed)):
            raise ValueError("The re-encoded requests disagree with the signed frozen contract")
        unified = [computed.get(id, row) for id, row in prior.items()]
        path = output / "native_token_counts.parquet"
        pq.write_table(pa.Table.from_pylist(unified, schema=prepared.TOKEN_TABLE), path, compression="zstd")
        final = actual | {
            "sample_count": len(unified), "explicit_reencodings": len(computed),
            "identical_signed_inputs_reused": len(unified) - len(computed),
            "prior_manifest_sha256": base_sha,
            "median_and_tail": prepared.compute_costs(path, actual["pack_tokens"]),
            "packing_by_condition": full_packing(m2, read_json(m2 / "training.json"), path),
        }
        if receipt:
            final["previous_exact_replay_sha256"] = signature
            final["previous_exact_replay_proof_sha256"] = file_hash(checked_replay)
        write_json(output / "native_audit.json", final)
        print({k: final[k] for k in ("sample_count", "explicit_reencodings", "identical_signed_inputs_reused")}, flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("previous", "output", "m2", "pool", "tokenizer"):
        parser.add_argument("--" + name, type=Path, required=True)
    parser.add_argument("--checked-replay", type=Path)
    args = parser.parse_args()
    prepared.m2_runtime(args.m2.resolve())
    audit(args.previous, args.output, args.m2.resolve(), args.pool, args.tokenizer, checked_replay=args.checked_replay)
