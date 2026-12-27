"""Owner-side Sealed Submission Scorer & Multi-Model Leaderboard Renderer.

Joins a model's blind predictions JSONL (`sample_id`, `qid`, `logits` or `probs`, optional `routing_pred`)
against the benchmark owner's sealed ground-truth files (`sealed/calib_truth/*.jsonl`, `sealed/test_truth/*.jsonl`,
and optional `sealed/test_flip_truth/*.jsonl`), handles option-permutation unmapping for Flip Consistency & PriDe,
calls `evaluate.evaluate_predictions`, and renders the Section-4 7-Board Markdown comparison table.
"""
from __future__ import annotations

import argparse
import json
import math
from collections import defaultdict
from pathlib import Path
from typing import Any

from kurumi.evaluation.contract import BOARD_ORDER, sha256_file
from kurumi.evaluation.metrics import evaluate_predictions, pride_debias, render_markdown_leaderboard, softmax


def _load_truth_dir(truth_dir: Path, boards: list[str] | None = None) -> tuple[dict[str, dict[str, Any]], dict[str, str]]:
    truth_by_id: dict[str, dict[str, Any]] = {}
    hashes: dict[str, str] = {}
    if not truth_dir.exists():
        return truth_by_id, hashes
    files = sorted(truth_dir.glob("*.jsonl"))
    for p in files:
        if boards and p.stem not in boards:
            continue
        hashes[p.name] = sha256_file(p)
        for line in p.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            rec = json.loads(line)
            truth_by_id[rec["sample_id"]] = rec
    return truth_by_id, hashes


def _load_preds(path: Path | None) -> list[dict[str, Any]]:
    if not path or not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def _ground_truth_to_target(gt_val: Any, canonical_options: list[str]) -> int | list[float]:
    if isinstance(gt_val, list):
        return [float(x) for x in gt_val]
    if isinstance(gt_val, dict):
        return [float(gt_val[k]) for k in canonical_options]
    if isinstance(gt_val, str) and gt_val in canonical_options:
        return canonical_options.index(gt_val)
    if isinstance(gt_val, bool):
        return 1 if gt_val else 0
    if gt_val in (0, 1):
        return int(gt_val)
    low = str(gt_val).strip().lower()
    if low in ("yes", "true"):
        return 1
    if low in ("no", "false"):
        return 0
    raise ValueError(f"Cannot convert ground_truth={gt_val!r} with canonical_options={canonical_options}")


def _unpermute_to_canonical(vec: list[float], perm_canonical_at_slot: list[int]) -> list[float]:
    """Map slot-order logits/probs back to canonical option indices.

    `perm_canonical_at_slot[slot_pos] = canonical_idx`.
    """
    k = len(vec)
    out = [0.0] * k
    for slot_pos, canon_idx in enumerate(perm_canonical_at_slot):
        out[canon_idx] = vec[slot_pos]
    return out


def _join_split(
    preds: list[dict[str, Any]],
    truth_by_id: dict[str, dict[str, Any]],
    require_full_coverage: bool = False,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    joined: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()
    unknown_ids: list[str] = []

    for p in preds:
        sid = p["sample_id"]
        if sid not in truth_by_id:
            unknown_ids.append(sid)
            continue
        t = truth_by_id[sid]
        gt_map = t["ground_truth"]
        qid = p.get("qid") or next(iter(gt_map.keys()))
        if (sid, qid) in seen:
            raise ValueError(f"Duplicate prediction for ({sid}, {qid})")
        seen.add((sid, qid))

        canon_opts = t["canonical_options"][qid]
        target = _ground_truth_to_target(gt_map[qid], canon_opts)

        rec: dict[str, Any] = {
            "sample_id": sid,
            "board": t["board"],
            "target": target,
            "date": t.get("as_of_date"),
        }
        perm = t.get("option_permutation")
        if "logits" in p:
            raw_logits = [float(x) for x in p["logits"]]
            if len(raw_logits) != len(canon_opts):
                raise ValueError(f"{sid}/{qid}: expected {len(canon_opts)} logits, got {len(raw_logits)}")
            if not all(math.isfinite(x) for x in raw_logits):
                raise ValueError(f"{sid}/{qid}: logits contain NaN or Inf")
            rec["logits"] = _unpermute_to_canonical(raw_logits, perm) if perm else raw_logits
            if perm:
                # Re-map target back to canonical index as well
                if isinstance(target, int):
                    rec["target"] = perm[target]
                elif isinstance(target, list):
                    rec["target"] = _unpermute_to_canonical(target, perm)
                rec["slot_logits"] = raw_logits
                rec["shift_idx"] = t.get("shift_idx")
        elif "probs" in p:
            raw_probs = [float(x) for x in p["probs"]]
            if len(raw_probs) != len(canon_opts):
                raise ValueError(f"{sid}/{qid}: expected {len(canon_opts)} probs, got {len(raw_probs)}")
            if not all(math.isfinite(x) and x >= 0.0 for x in raw_probs) or abs(sum(raw_probs) - 1.0) > 1e-2:
                raise ValueError(f"{sid}/{qid}: probs must be finite non-negative numbers summing to 1")
            rec["probs"] = _unpermute_to_canonical(raw_probs, perm) if perm else raw_probs
            if perm:
                if isinstance(target, int):
                    rec["target"] = perm[target]
                elif isinstance(target, list):
                    rec["target"] = _unpermute_to_canonical(target, perm)
                rec["slot_probs"] = raw_probs
                rec["shift_idx"] = t.get("shift_idx")
        else:
            raise ValueError(f"{sid}/{qid}: prediction must provide 'logits' or 'probs'")

        for opt_k in (
            "flip_group_id",
            "asset_id",
            "market",
            "label_horizon_days",
            "realized_return",
            "benchmark_return",
            "routing_gt",
        ):
            if opt_k in t and t[opt_k] is not None:
                rec[opt_k] = t[opt_k]
        if "routing_pred" in p and p["routing_pred"] is not None:
            rec["routing_pred"] = p["routing_pred"]

        joined.append(rec)

    total_q_pairs = sum(len(t["ground_truth"]) for t in truth_by_id.values())
    missing_count = max(0, total_q_pairs - len(seen))
    if require_full_coverage and missing_count > 0:
        raise ValueError(f"Incomplete submission: missing {missing_count} of {total_q_pairs} sealed (sample_id, qid) items")

    cov_info = {
        "total_sealed_items": total_q_pairs,
        "scored_items": len(joined),
        "missing_items": missing_count,
        "unknown_prediction_ids": len(unknown_ids),
    }
    return joined, cov_info


def _compute_pride_summary(
    flip_joined: list[dict[str, Any]],
    default_temp: float,
    board_temps: dict[str, float] | None = None,
) -> dict[str, Any]:
    """Compute PriDe debiased accuracy (overall & per-board) using per-board calibrated temperatures."""
    by_grp: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for r in flip_joined:
        fg = r.get("flip_group_id")
        if fg and r.get("shift_idx") is not None:
            by_grp[fg].append(r)

    hits, total = 0, 0
    board_hits: dict[str, int] = defaultdict(int)
    board_totals: dict[str, int] = defaultdict(int)
    btemps = board_temps or {}
    for fg, runs in by_grp.items():
        runs.sort(key=lambda x: int(x["shift_idx"]))
        k = len(runs[0].get("slot_logits") or runs[0].get("slot_probs") or [])
        if k < 2 or len(runs) != k:
            continue
        b = runs[0].get("board", "unknown")
        t_use = btemps.get(b, default_temp)
        cyclic_slot_probs = [
            softmax(r["slot_logits"], t_use) if "slot_logits" in r else r["slot_probs"]
            for r in runs
        ]
        debiased = pride_debias(cyclic_slot_probs)
        pred = max(range(k), key=debiased.__getitem__)
        tgt = runs[0]["target"]
        true_idx = tgt if isinstance(tgt, int) else max(range(len(tgt)), key=tgt.__getitem__)
        total += 1
        board_totals[b] += 1
        if pred == true_idx:
            hits += 1
            board_hits[b] += 1
    return {
        "pride_groups": total,
        "pride_debiased_accuracy": round(hits / total, 4) if total else None,
        "pride_by_board": {
            b: round(board_hits[b] / board_totals[b], 4) for b in sorted(board_totals) if board_totals[b] > 0
        },
    }


def score_submission(
    sealed_dir: Path,
    test_preds_path: Path,
    calib_preds_path: Path | None = None,
    flip_preds_path: Path | None = None,
    boards: list[str] | None = None,
    fee_bps: float = 5.0,
    require_full_coverage: bool = False,
    model_name: str = "candidate",
) -> dict[str, Any]:
    calib_truth, calib_hashes = _load_truth_dir(sealed_dir / "calib_truth", boards=boards)
    test_truth, test_hashes = _load_truth_dir(sealed_dir / "test_truth", boards=boards)

    calib_joined, calib_cov = _join_split(_load_preds(calib_preds_path), calib_truth, require_full_coverage=False)
    test_joined, test_cov = _join_split(
        _load_preds(test_preds_path), test_truth, require_full_coverage=require_full_coverage
    )
    if not test_joined:
        raise ValueError(
            f"No test predictions matched any sealed test item (unknown_ids={test_cov['unknown_prediction_ids']})"
        )

    report = evaluate_predictions(calib_joined, test_joined, fee_bps=fee_bps)

    # Optional dedicated flip-probe evaluation (Flip Consistency + PriDe)
    if flip_preds_path and flip_preds_path.exists():
        flip_truth, flip_hashes = _load_truth_dir(sealed_dir / "test_flip_truth", boards=boards)
        flip_joined, flip_cov = _join_split(_load_preds(flip_preds_path), flip_truth, require_full_coverage=False)
        if flip_joined:
            flip_rep = evaluate_predictions(calib_joined, flip_joined, fee_bps=fee_bps)
            board_temps = {
                b: float(sb.get("fitted_temperature", report["fitted_temperature"]))
                for b, sb in report.get("sub_boards", {}).items()
            }
            pride_res = _compute_pride_summary(
                flip_joined,
                default_temp=report["fitted_temperature"],
                board_temps=board_temps,
            )
            report["flip_probe_audit"] = {
                "coverage": flip_cov,
                "overall_flip_consistency": flip_rep["flip_consistency"],
                "overall_flip_max_prob_swing": flip_rep["flip_max_prob_swing"],
                "pride_groups": pride_res["pride_groups"],
                "pride_debiased_accuracy": pride_res["pride_debiased_accuracy"],
                "by_board": {
                    b: {
                        "flip_consistency": sb["flip_consistency"],
                        "flip_max_prob_swing": sb["flip_max_prob_swing"],
                        "pride_debiased_accuracy": pride_res["pride_by_board"].get(b),
                    }
                    for b, sb in flip_rep.get("sub_boards", {}).items()
                },
            }
            test_hashes = {**test_hashes, **{f"flip/{k}": v for k, v in flip_hashes.items()}}

    report["model_name"] = model_name
    report["coverage"] = {"calib": calib_cov, "test": test_cov}
    report["audit_sha256"] = {
        "calib_truth": calib_hashes,
        "test_truth": test_hashes,
        "test_preds": sha256_file(test_preds_path),
        "calib_preds": sha256_file(calib_preds_path) if calib_preds_path and calib_preds_path.exists() else None,
    }
    return report


def main() -> None:
    parser = argparse.ArgumentParser(description="Score Blind Model Predictions Against Kurumi Sealed Truth")
    parser.add_argument("--sealed-dir", type=Path, default=Path("benchmarks/data/sealed"))
    parser.add_argument("--calib-preds", type=Path, help="Model predictions JSONL on sealed/calib_inputs")
    parser.add_argument("--test-preds", type=Path, help="Model predictions JSONL on sealed/test_inputs")
    parser.add_argument("--flip-preds", type=Path, help="Optional predictions JSONL on sealed/test_flip_inputs")
    parser.add_argument("--boards", nargs="*", choices=BOARD_ORDER, help="Restrict scoring to selected boards")
    parser.add_argument("--fee-bps", type=float, default=5.0)
    parser.add_argument("--require-full-coverage", action="store_true")
    parser.add_argument("--model-name", type=str, default="candidate")
    parser.add_argument("--out-json", type=Path, help="Save structured evaluation report JSON")
    parser.add_argument("--compare", type=Path, nargs="*", help="Compare saved report JSONs and print Markdown table")
    args = parser.parse_args()

    if args.compare:
        reports: dict[str, dict[str, Any]] = {}
        for p in args.compare:
            r = json.loads(p.read_text(encoding="utf-8"))
            reports[r.get("model_name") or p.stem] = r
        print(render_markdown_leaderboard(reports))
        return

    if not args.test_preds:
        raise SystemExit("Provide --test-preds <predictions.jsonl> or --compare <report1.json> <report2.json> ...")

    report = score_submission(
        sealed_dir=args.sealed_dir,
        test_preds_path=args.test_preds,
        calib_preds_path=args.calib_preds,
        flip_preds_path=args.flip_preds,
        boards=args.boards,
        fee_bps=args.fee_bps,
        require_full_coverage=args.require_full_coverage,
        model_name=args.model_name,
    )
    if args.out_json:
        args.out_json.parent.mkdir(parents=True, exist_ok=True)
        args.out_json.write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8")

    print(json.dumps(report, indent=2, ensure_ascii=False))
    print("\n" + render_markdown_leaderboard({args.model_name: report}))


if __name__ == "__main__":
    main()
