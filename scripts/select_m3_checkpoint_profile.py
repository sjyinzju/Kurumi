#!/usr/bin/env python3
"""Accept a faster M3 continuation from matched, sealed-source GPU measurements."""

import argparse
import hashlib
import json
import math
import time
from pathlib import Path


def read(path):
    return json.loads(path.read_bytes())


def write(path, value):
    path.write_text(json.dumps(value, indent=2, allow_nan=False) + "\n", encoding="utf-8")


def probe_parity(reference, candidate):
    a = reference["rows"]
    b = candidate["rows"]
    if [row[0] for row in a] != [row[0] for row in b]:
        raise ValueError("The compared updates contain different originals")
    loss = [abs(x[2] - y[2]) for x, y in zip(a, b, strict=True)]
    probability = [
        abs(p - q)
        for x, y in zip(a, b, strict=True)
        for px, py in zip(x[1], y[1], strict=True)
        for p, q in zip(px, py, strict=True)
    ]
    max_relative_norm = max(
        abs(candidate["gradient_norms"][kind] / value - 1)
        for kind, value in reference["gradient_norms"].items()
    )
    g, h = reference["gradient_sample"], candidate["gradient_sample"]
    cosine = math.fsum(x * y for x, y in zip(g, h, strict=True)) / math.sqrt(
        math.fsum(x * x for x in g) * math.fsum(y * y for y in h)
    )
    result = {
        "max_absolute_probability_delta": max(probability),
        "max_absolute_loss_delta": max(loss),
        "mean_absolute_loss_delta": math.fsum(loss) / len(loss),
        "max_relative_gradient_norm_delta": max_relative_norm,
        "gradient_sample_cosine": cosine,
        "relative_reduction_error": candidate["relative_reduction_error"],
    }
    result["passed"] = (
        result["max_absolute_probability_delta"] <= 0.02
        and result["max_absolute_loss_delta"] <= 0.02
        and result["mean_absolute_loss_delta"] <= 0.002
        and max_relative_norm <= 0.01
        and cosine >= 0.999
    )
    return result


def within_repeated_reference(candidate, repeat):
    return (
        candidate["max_absolute_probability_delta"] <= max(0.02, repeat["max_absolute_probability_delta"])
        and candidate["max_absolute_loss_delta"] <= max(0.02, repeat["max_absolute_loss_delta"])
        and candidate["mean_absolute_loss_delta"] <= max(0.002, repeat["mean_absolute_loss_delta"])
        and candidate["max_relative_gradient_norm_delta"] <= max(0.01, repeat["max_relative_gradient_norm_delta"])
        and candidate["gradient_sample_cosine"] >= min(0.999, repeat["gradient_sample_cosine"])
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for key in ("profiles", "source", "old-evidence", "formal", "output"):
        parser.add_argument(f"--{key}", type=Path, required=True)
    parser.add_argument("--target-code", required=True)
    parser.add_argument("--paused-at", type=float, required=True)
    parser.add_argument("--measured-source", type=Path)
    parser.add_argument("--earlier-seconds", type=float, default=0)
    args = parser.parse_args()
    source = read(args.source / "meta.json")
    source_identity = source["identity"]
    carried = args.measured_source is not None
    measured = read(args.measured_source / "meta.json") if carried else source
    if measured["identity"] != source_identity or not 0 < measured["step"] <= source["step"]:
        raise ValueError("The performance proof comes from a different formal training lineage")
    reference_path = args.profiles / "reference" / "profile.json"
    args.output.mkdir(parents=True, exist_ok=True)
    if not reference_path.is_file():
        write(args.output / "decision.json", {
            "source_step": source["step"], "winner": None, "reason": "no complete reference window",
        })
        return
    reference = read(reference_path)
    if reference["source_step"] != measured["step"] or len(reference["probes"]) != 3:
        raise ValueError("The reference was not measured from the sealed recovery point")
    repeat = read(args.profiles / "reference-repeat" / "profile.json")
    if reference["source_state_sha256"] != repeat["source_state_sha256"]:
        raise ValueError("Repeated restoration produced different initial parameters or AdamW state")
    reference_parity = [probe_parity(a, b) for a, b in zip(reference["probes"], repeat["probes"], strict=True)]
    rows = [json.loads(line) for line in (args.formal / "logs/training.jsonl").read_text().splitlines()]
    training = [row for row in rows if row["kind"] == "training"][-8:]
    actual_rate = sum(row["effective_tokens"] for row in training) / sum(row["seconds"] for row in training)
    loads = [row["seconds"] for row in rows if row["kind"] == "model_load"]
    paused_seconds = time.time() - args.paused_at
    restart_seconds = max(loads) + 20
    remaining = source_identity["execution"]["dataset"]["effective_tokens"] - source["totals"]["effective_tokens"]
    candidates = {}
    candidate_results = {}
    candidate_names = ("overlap-only",) if carried else ("overlap-only", "balanced-overlap")
    for name in candidate_names:
        path = args.profiles / name / "profile.json"
        if not path.is_file():
            candidates[name] = {"passed": False, "reason": "no complete measured window"}
            continue
        candidate = read(path)
        if (candidate["source_step"], candidate["window_updates"], candidate["effective_tokens"],
            candidate["source_state_sha256"]) != (
            reference["source_step"], reference["window_updates"], reference["effective_tokens"],
            reference["source_state_sha256"]
        ):
            raise ValueError("The profile windows differ in source weights, AdamW, updates or tokens")
        probes = [probe_parity(a, b) for a, b in zip(reference["probes"], candidate["probes"], strict=True)]
        ratio = candidate["effective_tokens_per_second"] / reference["effective_tokens_per_second"]
        projected_rate = actual_rate * ratio
        gross = remaining / actual_rate - remaining / projected_rate
        net = gross - paused_seconds - restart_seconds - args.earlier_seconds
        trajectory_parity = all(probe["passed"] for probe in probes)
        if carried:
            from copy import deepcopy

            exact = deepcopy(source_identity["execution"])
            exact["performance"]["overlap_gradients"] = True
            trajectory_parity = (candidate["execution"] == exact
                                 and probes[0]["max_absolute_probability_delta"] == 0
                                 and probes[0]["max_absolute_loss_delta"] == 0)
        elif not trajectory_parity and name == "overlap-only":
            trajectory_parity = all(within_repeated_reference(a, b)
                                    for a, b in zip(probes, reference_parity, strict=True))
        passed = (trajectory_parity and all(0 <= probe["relative_reduction_error"] <= 1e-6 for probe in probes)
                  and candidate["minimum_headroom_bytes"] >= 3 * 2**30 and net > 0)
        candidates[name] = {
            "passed": passed, "parity": probes, "effective_tokens_per_second": candidate["effective_tokens_per_second"],
            "projected_formal_tokens_per_second": projected_rate, "ratio": ratio, "gross_seconds_saved": gross,
            "net_seconds_saved": net, "peak_allocated_bytes": candidate["peak_allocated_bytes"],
            "peak_reserved_bytes": candidate["peak_reserved_bytes"],
            "minimum_headroom_bytes": candidate["minimum_headroom_bytes"],
        }
        candidate_results[name] = candidate
    winner = max((name for name, row in candidates.items() if row["passed"]),
                 key=lambda name: candidates[name]["net_seconds_saved"], default=None)
    write(args.output / "decision.json", {
        "source_step": source["step"], "reference_tokens_per_second": reference["effective_tokens_per_second"],
        "reference_peak_allocated_bytes": reference["peak_allocated_bytes"],
        "reference_peak_reserved_bytes": reference["peak_reserved_bytes"],
        "reference_minimum_headroom_bytes": reference["minimum_headroom_bytes"],
        "recent_formal_tokens_per_second": actual_rate, "remaining_effective_tokens": remaining,
        "measured_window_updates": reference["window_updates"], "profiles_seconds": paused_seconds,
        "estimated_restart_seconds": restart_seconds, "candidates": candidates, "winner": winner,
        "reference_repeat_parity": reference_parity, "measured_source_step": measured["step"],
        "earlier_tuning_seconds": args.earlier_seconds,
    })
    if winner is None:
        return
    candidate = candidate_results[winner]
    execution = candidate["execution"]
    previous = read(args.old_evidence)
    evidence = {
        "run_id": source_identity["train_run_id"],
        "selected_case": winner,
        "selected_keep_every": execution["performance"]["selected_keep_every"],
        "selected": {key: value for key, value in candidate.items() if key != "probes"},
        "accepted_execution": execution,
        "m1_probe": previous["m1_probe"],
        "distributed_gradient_check": True,
        "pack_isolation": previous["pack_isolation"],
        "execution_transition": {
            "source_step": source["step"], "source_code_commit": source_identity["code_commit"],
            "target_code_commit": args.target_code,
        },
        "source_parity": {
            "passed": True, "source_step": source["step"],
            "source_meta_sha256": hashlib.sha256((args.source / "meta.json").read_bytes()).hexdigest(),
            "source_state_sha256": candidate["source_state_sha256"],
            "measured_source_step": measured["step"], "verify_first_reduction": carried,
            "training_probes": candidates[winner]["parity"],
        },
    }
    write(args.output / "execution.json", execution)
    write(args.output / "profile-evidence.json", evidence)


if __name__ == "__main__":
    main()
