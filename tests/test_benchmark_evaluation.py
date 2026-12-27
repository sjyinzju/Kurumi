"""Pytest suite for Kurumi 7-sub-board evaluation library and benchmark pipelines."""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[1]
_BENCH_DIR = _REPO_ROOT / "benchmarks"
if str(_BENCH_DIR) not in sys.path:
    sys.path.insert(0, str(_BENCH_DIR))

from baseline_g0 import run_g0_baseline  # noqa: E402
from build_static_boards import generate_offline_demo_records, package_static_boards  # noqa: E402
from build_temporal_boards import (  # noqa: E402
    build_dataset,
    generate_synthetic_market_panel,
    package_temporal_boards,
)
from check_contamination import audit_training_file  # noqa: E402

from kurumi.evaluation import (  # noqa: E402
    BOARD_ORDER,
    GEMMA_31B_SPEC,
    VALID_BOARDS,
    ContaminationGuard,
    adaptive_ece,
    assign_grouped_split,
    brier_score,
    cross_sectional_backtest,
    evaluate_predictions,
    hl_gauss_targets,
    make_accounting_choices,
    pride_debias,
    render_markdown_leaderboard,
    rps_score,
    score_submission,
    softmax,
    validate_record,
    volatility_managed_backtest,
)


def test_gemma_layer_contract_and_hl_gauss() -> None:
    assert len(GEMMA_31B_SPEC["shared_front_layers"]) == 24
    assert GEMMA_31B_SPEC["expert_layers"]["E3_return_dist"]["layers"] == list(range(36, 48))
    assert GEMMA_31B_SPEC["expert_layers"]["E3_return_dist"]["r"] == 4
    assert GEMMA_31B_SPEC["shared_back_layers"] == list(range(48, 60))

    bins = [-0.10, -0.03, -0.01, 0.01, 0.03, 0.10]
    soft_q = hl_gauss_targets(0.0, bins)
    assert abs(sum(soft_q) - 1.0) < 1e-9
    assert max(range(5), key=soft_q.__getitem__) == 2


def test_accounting_choices_anti_shortcut_and_precision_matching() -> None:
    choices = make_accounting_choices(12.50, prev_val=10.00, non_recurring=1.80)
    assert len(set(choices.values())) == 4 and choices["opt_true"] == "12.50"

    zero_choices = make_accounting_choices(0.0, unit_suffix="%", seed_key="zero_case")
    assert len(set(zero_choices.values())) == 4 and zero_choices["opt_true"] == "0%"

    int_choices = make_accounting_choices(250.0, decimals=2, seed_key="int_case")
    assert all("." not in v for v in int_choices.values()) and int_choices["opt_true"] == "250"

    dec1_choices = make_accounting_choices(14.3, decimals=2, unit_suffix="%", seed_key="dec1_case")
    assert all(len(v.rstrip("%").split(".")[1]) == 1 for v in dec1_choices.values())
    assert dec1_choices["opt_true"] == "14.3%"

    rank_counts = [0, 0, 0, 0]
    blind_hits = 0
    for i in range(200):
        v = (-1.0 if i % 5 == 0 else 1.0) * (0.25 + (i * 17.3) % 500.0)
        ch = make_accounting_choices(v, decimals=2, seed_key=f"adv_{i}")
        nums = [float(ch[k]) for k in ("opt_true", "opt_d1", "opt_d2", "opt_d3")]
        assert len(set(ch.values())) == 4
        sorted_nums = sorted(nums)
        rank_counts[sorted_nums.index(nums[0])] += 1
        guess = sorted_nums[1]
        for x in nums:
            if any(abs(y + x) <= 0.02 and abs(x) > 0.05 for y in nums if y != x):
                guess = x
                break
        if abs(guess - nums[0]) <= 0.01:
            blind_hits += 1
    assert all(c >= 30 for c in rank_counts)
    assert blind_hits / 200.0 < 0.36


def test_anti_leak_contract_and_hashed_contamination_guard(tmp_path: Path) -> None:
    assert len(VALID_BOARDS) == 7 and len(BOARD_ORDER) == 7
    assert assign_grouped_split("AAPL_2023_10K") == assign_grouped_split("AAPL_2023_10K")
    base_q = {"ret_q": {"type": "choice", "instructions": "5d quantile?", "criteria": {"q1": "1", "q2": "2"}}}

    assert (
        validate_record(
            {
                "sample_id": "ok_train",
                "board": "return",
                "split": "train",
                "as_of_date": "2024-12-20",
                "label_end_date": "2024-12-27",
                "filing_date": "2024-10-30",
                "state": {"news": "routine update"},
                "questions": base_q,
                "ground_truth": {"ret_q": "q1"},
                "routing_gt": {"primary": "E3_return_dist", "auxiliary": ["E2_macro_event"]},
            }
        )
        == []
    )
    assert (
        validate_record(
            {
                "sample_id": "ok_static_test",
                "board": "basic_finance",
                "split": "test",
                "as_of_date": "2023-06-30",
                "static_grouped_holdout": True,
                "state": {"stem": "会计恒等式判断"},
                "questions": base_q,
                "ground_truth": {"ret_q": "q1"},
            }
        )
        == []
    )

    assert any(
        "embargo leak" in e
        for e in validate_record(
            {
                "sample_id": "bad_calib_embargo",
                "board": "return",
                "split": "calib",
                "as_of_date": "2025-09-28",
                "label_end_date": "2025-10-05",
                "state": {},
                "questions": base_q,
                "ground_truth": {"ret_q": "q1"},
            }
        )
    )
    assert any(
        "filing_date" in e
        for e in validate_record(
            {
                "sample_id": "bad_filing",
                "board": "factor",
                "split": "train",
                "as_of_date": "2024-04-01",
                "filing_date": "2024-04-25",
                "state": {},
                "questions": base_q,
                "ground_truth": {"ret_q": "q1"},
            }
        )
    )
    assert any(
        "temporal leak" in e
        for e in validate_record(
            {
                "sample_id": "bad_1yr",
                "board": "risk",
                "split": "train",
                "as_of_date": "2024-11-15",
                "label_horizon_days": 252,
                "state": {},
                "questions": base_q,
                "ground_truth": {"ret_q": "q1"},
            }
        )
    )
    assert any(
        "duplicate choice" in e
        for e in validate_record(
            {
                "sample_id": "bad_dup_opt",
                "board": "basic_finance",
                "split": "train",
                "as_of_date": "2024-01-01",
                "state": {"stem": "macro"},
                "questions": {
                    "q": {"type": "choice", "instructions": "pick", "criteria": {"A": "Increase", "B": "Increase"}}
                },
                "ground_truth": {"q": "A"},
            }
        )
    )

    guard = ContaminationGuard(n=13)
    leak_doc = "美联储宣布维持联邦基金利率目标区间不变并提示核心通胀黏性与缩表节奏放缓风险"
    short_leak = "risks to the inflation projection also were seen as balanced"
    guard.index_benchmark_text(leak_doc)
    guard.index_benchmark_text(short_leak)

    idx_path = tmp_path / "contam.json"
    guard.save(idx_path)
    assert leak_doc not in idx_path.read_text(encoding="utf-8")
    reloaded = ContaminationGuard.load(idx_path)
    assert reloaded.overlap_ratio(short_leak) == 1.0
    assert reloaded.overlap_ratio("risks to the inflation projection also were seen as neutral") > 0.05
    assert any(
        "contamination" in e
        for e in validate_record(
            {
                "sample_id": "leaked_doc",
                "board": "market",
                "split": "train",
                "as_of_date": "2024-06-01",
                "state": {"report": leak_doc},
                "questions": base_q,
                "ground_truth": {"ret_q": "q1"},
            },
            guard=reloaded,
        )
    )


def test_metrics_rps_pride_calibration_and_backtests() -> None:
    near_miss = [[0.0, 0.0, 0.0, 0.9, 0.1]]
    far_miss = [[0.9, 0.0, 0.0, 0.0, 0.1]]
    assert abs(brier_score(near_miss, [4]) - brier_score(far_miss, [4])) < 1e-12
    assert rps_score(far_miss, [4]) > 3.5 * rps_score(near_miss, [4])

    debiased = pride_debias([[0.6, 0.4], [6.0 / 7.0, 1.0 / 7.0]])
    assert debiased[1] > debiased[0]

    calib, test = [], []
    for idx in range(40):
        correct = idx % 4 != 0
        calib.append({"logits": [6.0, 0.0], "target": 0 if correct else 1})
        date_str = f"2025-11-{(idx // 5) + 1:02d}"
        aid = f"A{idx % 5}"
        q_logits = [0.0, 0.0, 0.0, 1.0, 3.0] if (idx % 5 >= 3) else [3.0, 1.0, 0.0, 0.0, 0.0]
        real_ret = 0.015 if (idx % 5 >= 3) else -0.012
        test.append(
            {
                "board": "asset_selection" if idx >= 20 else "return",
                "logits": q_logits,
                "target": 4 if (idx % 5 >= 3) else 0,
                "flip_group_id": f"g{idx // 2}",
                "date": date_str,
                "asset_id": aid,
                "realized_return": real_ret,
                "routing_gt": {"primary": "E3_return_dist", "auxiliary": ["E4_risk"]},
                "routing_pred": {"primary": "E3_return_dist", "auxiliary": ["E4_risk", "E2_macro_event"]},
            }
        )

    raw_ece = adaptive_ece([softmax(r["logits"], 1.0) for r in calib], [r["target"] for r in calib])
    rep = evaluate_predictions(calib, calib)
    assert rep["fitted_temperature"] > 2.5
    assert rep["adaptive_ece"] < raw_ece * 0.25

    full_rep = evaluate_predictions(calib_records=[], test_records=test)
    assert set(full_rep["sub_boards"].keys()) == {"asset_selection", "return"}
    assert full_rep["router_primary_acc"] == 1.0
    assert full_rep["router_aux_recall"] == 1.0
    assert full_rep["router_aux_precision"] == 0.5
    assert full_rep["router_avg_active_experts"] == 3.0
    assert full_rep["sub_boards"]["asset_selection"]["strategy_long_short"]["sharpe"] > 2.0
    assert full_rep["sub_boards"]["asset_selection"]["strategy_long_short"]["pairwise_acc"] > 0.9

    # Tie-invariant backtest: constant zero-skill scores must yield exact 0.0 Sharpe & cum_return
    const_snaps = {f"2025-11-{d:02d}": [(f"T{i}", 0.5, 0.02 * (i - 2)) for i in range(6)] for d in range(1, 12)}
    const_bt = cross_sectional_backtest(const_snaps)
    assert const_bt["sharpe"] == 0.0 and const_bt["cum_return"] == 0.0 and const_bt["rank_ic"] == 0.0

    # Causal Moreira & Muir Volatility-Managed Portfolio cuts drawdown during shocks
    bmk_rets = [0.004, 0.005, -0.06, -0.07, 0.004, 0.005, -0.05, 0.006]
    risk_scores = [0.2, 0.2, 0.95, 0.95, 0.2, 0.2, 0.90, 0.2]
    vm = volatility_managed_backtest([0.3, 0.4, 0.3], bmk_rets, risk_scores)
    assert vm["max_dd_reduction_vs_bmk"] > 0.05 and vm["sharpe_gain_vs_bmk"] > 0.5


def test_end_to_end_seven_board_pipeline(tmp_path: Path) -> None:
    root = tmp_path

    # 1. Static 4 boards
    static_manifest = package_static_boards(generate_offline_demo_records(), out_dir=root, flip_probe_limit_per_board=10)
    assert static_manifest["contamination_guard"]["disjointness_verified"] is True
    for b in ("basic_finance", "factor", "market", "text"):
        assert static_manifest["boards"][b]["train_count"] > 0
        assert static_manifest["boards"][b]["test_count"] > 0
        first_blind = json.loads((root / "sealed" / "test_inputs" / f"{b}.jsonl").read_text(encoding="utf-8").splitlines()[0])
        assert "ground_truth" not in first_blind

    clean_audit = audit_training_file(root / "dist" / "train" / "factor.jsonl", root / "sealed" / "contamination_index.json")
    assert clean_audit["passed"] is True

    # 2. Temporal 3 boards + suspension calendar-gap protection
    panel = generate_synthetic_market_panel(n_assets_per_market=8, seed=7)
    temp_manifest = package_temporal_boards(panel, out_dir=root, horizon_days=5, rebalance_stride=5)
    for b in ("return", "risk", "asset_selection"):
        assert temp_manifest["boards"][b]["train_count"] > 0
        assert temp_manifest["boards"][b]["calib_count"] > 0
        assert temp_manifest["boards"][b]["test_count"] > 0
        tr0 = json.loads((root / "dist" / "train" / f"{b}.jsonl").read_text(encoding="utf-8").splitlines()[0])
        te0 = json.loads((root / "sealed" / "test_truth" / f"{b}.jsonl").read_text(encoding="utf-8").splitlines()[0])
        assert isinstance(next(iter(tr0["ground_truth"].values())), list)
        assert isinstance(next(iter(te0["ground_truth"].values())), str)

    panel_gap = [r for r in panel if not (r["asset_id"] == "CN_A01" and r["date"] == "2025-11-10")]
    out_gap, _ = build_dataset(
        "2025-11-01", "2026-01-31", panel_gap, split="test", boards=("return",), horizon_days=5, rebalance_stride=1
    )
    assert not any(r["asset_id"] == "CN_A01" and r["as_of_date"] == "2025-11-03" for r in out_gap["return"])

    # 3. G0 baseline & validation guards
    g0_info = run_g0_baseline(root, root / "preds" / "g0")
    g0_report = score_submission(
        sealed_dir=root / "sealed",
        calib_preds_path=Path(g0_info["calib_preds_path"]),
        test_preds_path=Path(g0_info["test_preds_path"]),
        boards=["return", "risk", "asset_selection"],
        model_name="G0_ShallowNumeric",
    )
    assert set(g0_report["sub_boards"].keys()) == {"return", "risk", "asset_selection"}
    assert "by_market" in g0_report["sub_boards"]["return"]["strategy_long_short"]
    assert g0_report["sub_boards"]["return"]["strategy_long_short"]["periods_per_year_used"] <= 55.0
    assert g0_report["sub_boards"]["risk"]["strategy_vol_managed"]["periods_per_year_used"] <= 55.0
    assert "strategy_vol_managed" not in g0_report["sub_boards"]["asset_selection"]

    first_te = json.loads((root / "sealed" / "test_truth" / "return.jsonl").read_text(encoding="utf-8").splitlines()[0])
    nan_p = root / "nan_preds.jsonl"
    nan_p.write_text(json.dumps({"sample_id": first_te["sample_id"], "qid": "ret_q", "logits": [float("nan")] * 5}) + "\n", encoding="utf-8")
    with pytest.raises(ValueError, match="NaN"):
        score_submission(sealed_dir=root / "sealed", test_preds_path=nan_p, boards=["return"])

    empty_p = root / "unknown_preds.jsonl"
    empty_p.write_text(json.dumps({"sample_id": "nonexistent_id", "qid": "ret_q", "logits": [0.0] * 5}) + "\n", encoding="utf-8")
    with pytest.raises(ValueError, match="No test predictions matched"):
        score_submission(sealed_dir=root / "sealed", test_preds_path=empty_p, boards=["return"])

    # 4. Full 7-board oracle scoring + cyclic PriDe + Markdown leaderboard rendering
    all_calib_preds, all_test_preds, all_flip_preds = [], [], []
    for split_name, collector in (("calib", all_calib_preds), ("test", all_test_preds)):
        for b in BOARD_ORDER:
            for line in (root / "sealed" / f"{split_name}_truth" / f"{b}.jsonl").read_text(encoding="utf-8").splitlines():
                if not line.strip():
                    continue
                t = json.loads(line)
                qid = next(iter(t["ground_truth"].keys()))
                opts = t["canonical_options"][qid]
                gt = t["ground_truth"][qid]
                idx = opts.index(gt) if isinstance(gt, str) and gt in opts else (1 if gt else 0)
                pred_row = {"sample_id": t["sample_id"], "qid": qid, "logits": [2.5 if i == idx else 0.0 for i in range(len(opts))]}
                if "routing_gt" in t:
                    pred_row["routing_pred"] = t["routing_gt"]
                collector.append(pred_row)

    for b in ("basic_finance", "factor", "market", "text"):
        for line in (root / "sealed" / "test_flip_truth" / f"{b}.jsonl").read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            t = json.loads(line)
            qid = next(iter(t["ground_truth"].keys()))
            opts = t["canonical_options"][qid]
            idx = opts.index(t["ground_truth"][qid])
            logits = [(3.0 if i == idx else 0.0) + (0.2 if i == 0 else 0.0) for i in range(len(opts))]
            all_flip_preds.append({"sample_id": t["sample_id"], "qid": qid, "logits": logits})

    p_ca, p_te, p_fl = root / "m3_calib.jsonl", root / "m3_test.jsonl", root / "m3_flip.jsonl"
    for p, rows in ((p_ca, all_calib_preds), (p_te, all_test_preds), (p_fl, all_flip_preds)):
        p.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")

    m3_report = score_submission(
        sealed_dir=root / "sealed",
        calib_preds_path=p_ca,
        test_preds_path=p_te,
        flip_preds_path=p_fl,
        require_full_coverage=True,
        model_name="M3_KurumiOracleCheck",
    )
    assert set(m3_report["sub_boards"].keys()) == set(BOARD_ORDER)
    assert m3_report["macro_board_accuracy"] > 0.95
    assert m3_report["sub_boards"]["return"]["adaptive_ece"] < 0.04
    assert m3_report["sub_boards"]["risk"]["adaptive_ece"] < 0.04
    assert m3_report["flip_probe_audit"]["overall_flip_consistency"] == 1.0
    assert m3_report["flip_probe_audit"]["pride_debiased_accuracy"] == 1.0

    md = render_markdown_leaderboard({"G0_ShallowNumeric": g0_report, "M3_KurumiOracleCheck": m3_report})
    assert "basic_finance" in md and "asset_selection" in md and "G0_ShallowNumeric" in md
