"""Unified Kurumi-31B Benchmark Evaluator (Backbone / Single Expert / Routed MoE).

Pure Python stdlib implementation covering:
  1. Prediction Quality: Accuracy, Macro-F1, Option-Order Flip Consistency, PriDe prior debiasing,
     Top-K Precision, Pairwise Ranking Accuracy, Routing Primary Acc / Auxiliary Recall
  2. Probability Calibration: Convex Temperature Scaling (global + per-board on calib split),
     Adaptive ECE, Brier, Ordered RPS, NLL, Sharpness (both raw and calibrated)
  3. Zero-Hyperparameter Causal Strategy Risk-Return:
     - Cross-Sectional Top-Bottom Long-Short Portfolio (return & asset_selection boards)
     - Moreira & Muir Causal Volatility-Managed Portfolio (risk board)
  4. Unified 7-Sub-Board Composite Report & Section-4 Markdown Comparison Table Renderer
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import math
from collections import defaultdict
from pathlib import Path
from typing import Any

from kurumi.evaluation.contract import BOARD_ORDER

EPS = 1e-12


def softmax(logits: list[float], temperature: float = 1.0) -> list[float]:
    inv_t = 1.0 / max(temperature, 1e-4)
    scaled = [z * inv_t for z in logits]
    m = max(scaled)
    exps = [math.exp(z - m) for z in scaled]
    s = sum(exps)
    return [e / s for e in exps]


def _to_target_dist(target: int | list[float], k: int) -> list[float]:
    if isinstance(target, int):
        return [1.0 if i == target else 0.0 for i in range(k)]
    s = sum(target)
    if s <= EPS:
        return [1.0 / k for _ in range(k)]
    return [t / s for t in target]


def nll_loss(probs_list: list[list[float]], targets: list[int | list[float]]) -> float:
    if not probs_list:
        return 0.0
    total = 0.0
    for probs, tgt in zip(probs_list, targets):
        y = _to_target_dist(tgt, len(probs))
        total -= sum(yk * math.log(max(pk, EPS)) for pk, yk in zip(probs, y) if yk > 0)
    return total / len(probs_list)


def log_softmax(logits: list[float], temperature: float = 1.0) -> list[float]:
    inv_t = 1.0 / max(temperature, 1e-4)
    scaled = [z * inv_t for z in logits]
    m = max(scaled)
    lse = m + math.log(sum(math.exp(z - m) for z in scaled))
    return [z - lse for z in scaled]


def fit_temperature(logits_list: list[list[float]], targets: list[int | list[float]]) -> float:
    """Exact global optimum for Temperature Scaling on Calibration Split.

    Cross-entropy -sum y_k log_softmax(beta * z)_k is strictly convex in beta = 1 / T
    with no underflow plateau when evaluated via log_softmax.
    """
    if not logits_list:
        return 1.0
    ydists = [_to_target_dist(t, len(z)) for z, t in zip(logits_list, targets)]

    def obj(beta: float) -> float:
        t = 1.0 / beta
        tot = 0.0
        for z, y in zip(logits_list, ydists):
            lp = log_softmax(z, t)
            tot -= sum(yk * lpk for lpk, yk in zip(lp, y) if yk > 0)
        return tot / len(logits_list)

    lo, hi = 0.05, 20.0
    phi = (math.sqrt(5.0) - 1.0) / 2.0
    c = hi - phi * (hi - lo)
    d = lo + phi * (hi - lo)
    fc, fd = obj(c), obj(d)
    for _ in range(60):
        if fc < fd:
            hi, d, fd = d, c, fc
            c = hi - phi * (hi - lo)
            fc = obj(c)
        else:
            lo, c, fc = c, d, fd
            d = lo + phi * (hi - lo)
            fd = obj(d)
    best_beta = 0.5 * (lo + hi)
    return 1.0 / best_beta


def pride_debias(cyclic_pos_probs: list[list[float]]) -> list[float]:
    """PriDe positional prior debiasing (Zheng et al., ICLR 2024) for raw backbone logits.

    cyclic_pos_probs[r][pos] is the probability assigned to slot `pos` on cyclic shift `r`,
    where option `i` sits at slot `(i + r) % K`. Returns debiased distribution over options 0..K-1.
    """
    k = len(cyclic_pos_probs)
    prior = [sum(cyclic_pos_probs[r][pos] for r in range(k)) / k for pos in range(k)]
    unnorm: list[float] = []
    for i in range(k):
        debiased_runs = [cyclic_pos_probs[r][(i + r) % k] / max(prior[(i + r) % k], EPS) for r in range(k)]
        unnorm.append(sum(debiased_runs) / k)
    s = sum(unnorm)
    return [u / max(s, EPS) for u in unnorm]


def accuracy_and_macro_f1(probs_list: list[list[float]], targets: list[int | list[float]]) -> tuple[float, float]:
    if not probs_list:
        return 0.0, 0.0
    max_k = max(len(p) for p in probs_list)
    preds = [max(range(len(p)), key=p.__getitem__) for p in probs_list]
    trues = [t if isinstance(t, int) else max(range(len(t)), key=t.__getitem__) for t in targets]
    acc = sum(1 for p, y in zip(preds, trues) if p == y) / len(trues)

    f1s: list[float] = []
    for cls in range(max_k):
        tp = sum(1 for p, y in zip(preds, trues) if p == cls and y == cls)
        fp = sum(1 for p, y in zip(preds, trues) if p == cls and y != cls)
        fn = sum(1 for p, y in zip(preds, trues) if p != cls and y == cls)
        if tp + fp + fn == 0:
            continue
        f1s.append((2.0 * tp) / max(2.0 * tp + fp + fn, EPS))
    return acc, (sum(f1s) / len(f1s) if f1s else 0.0)


def adaptive_ece(probs_list: list[list[float]], targets: list[int | list[float]], n_bins: int = 10) -> float:
    """Equal-mass (quantile) Expected Calibration Error — stable on 100~500 anchor subsets."""
    n = len(probs_list)
    if n == 0:
        return 0.0
    pairs: list[tuple[float, float]] = []
    for p, t in zip(probs_list, targets):
        pred = max(range(len(p)), key=p.__getitem__)
        true_idx = t if isinstance(t, int) else max(range(len(t)), key=t.__getitem__)
        pairs.append((p[pred], 1.0 if pred == true_idx else 0.0))
    pairs.sort(key=lambda x: x[0])

    bins = min(n_bins, n)
    ece = 0.0
    for b in range(bins):
        start = (b * n) // bins
        end = ((b + 1) * n) // bins
        chunk = pairs[start:end]
        if not chunk:
            continue
        avg_conf = sum(c for c, _ in chunk) / len(chunk)
        avg_acc = sum(a for _, a in chunk) / len(chunk)
        ece += (len(chunk) / n) * abs(avg_acc - avg_conf)
    return ece


def brier_score(probs_list: list[list[float]], targets: list[int | list[float]]) -> float:
    if not probs_list:
        return 0.0
    total = 0.0
    for p, t in zip(probs_list, targets):
        y = _to_target_dist(t, len(p))
        total += sum((pk - yk) ** 2 for pk, yk in zip(p, y))
    return total / len(probs_list)


def rps_score(probs_list: list[list[float]], targets: list[int | list[float]]) -> float:
    """Normalized Ranked Probability Score in [0, 1] for ordered quantile bins Q1..QK."""
    if not probs_list:
        return 0.0
    total = 0.0
    valid = 0
    for p, t in zip(probs_list, targets):
        k = len(p)
        if k < 2:
            continue
        y = _to_target_dist(t, k)
        cdf_p, cdf_y, item_rps = 0.0, 0.0, 0.0
        for m in range(k - 1):
            cdf_p += p[m]
            cdf_y += y[m]
            item_rps += (cdf_p - cdf_y) ** 2
        total += item_rps / (k - 1)
        valid += 1
    return total / max(valid, 1)


def sharpness(probs_list: list[list[float]]) -> float:
    """1 - normalized entropy in [0, 1]. Catches models collapsing to uniform 1/K."""
    if not probs_list:
        return 0.0
    vals: list[float] = []
    for p in probs_list:
        k = len(p)
        if k < 2:
            continue
        ent = -sum(pk * math.log(max(pk, EPS)) for pk in p)
        vals.append(1.0 - ent / math.log(k))
    return sum(vals) / len(vals) if vals else 0.0


def flip_consistency(canonical_probs_by_group: dict[str, list[list[float]]]) -> tuple[float, float]:
    """Measures option-order invariance after mapping shuffled runs back to canonical option IDs.

    Returns (top1_agreement_rate, mean_max_prob_swing).
    """
    groups = [runs for runs in canonical_probs_by_group.values() if len(runs) >= 2]
    if not groups:
        return 1.0, 0.0
    agree_cnt, swings = 0, []
    for runs in groups:
        top1s = [max(range(len(r)), key=r.__getitem__) for r in runs]
        if len(set(top1s)) == 1:
            agree_cnt += 1
        k = min(len(r) for r in runs)
        swings.append(max(max(r[i] for r in runs) - min(r[i] for r in runs) for i in range(k)))
    return agree_cnt / len(groups), sum(swings) / len(swings)


def _average_ranks(vals: list[float]) -> list[float]:
    n = len(vals)
    order = sorted(range(n), key=vals.__getitem__)
    ranks = [0.0] * n
    i = 0
    while i < n:
        j = i
        while j + 1 < n and vals[order[j + 1]] == vals[order[i]]:
            j += 1
        avg_r = 0.5 * (i + j) + 1.0
        for idx in range(i, j + 1):
            ranks[order[idx]] = avg_r
        i = j + 1
    return ranks


def spearman_rank_ic(scores: list[float], realized: list[float]) -> float:
    if len(scores) < 3 or len(scores) != len(realized):
        return 0.0
    rx, ry = _average_ranks(scores), _average_ranks(realized)
    mx, my = sum(rx) / len(rx), sum(ry) / len(ry)
    num = sum((a - mx) * (b - my) for a, b in zip(rx, ry))
    den_x = sum((a - mx) ** 2 for a in rx)
    den_y = sum((b - my) ** 2 for b in ry)
    if den_x <= EPS or den_y <= EPS:
        return 0.0
    return num / math.sqrt(den_x * den_y)


def pairwise_ranking_accuracy(scores: list[float], realized: list[float]) -> float:
    """Fraction of non-tied cross-sectional pairs ordered identically by score and realized return."""
    n = len(scores)
    if n < 2:
        return 0.5
    wins, total = 0, 0
    for i in range(n):
        for j in range(i + 1, n):
            dr = realized[i] - realized[j]
            if abs(dr) <= EPS:
                continue
            ds = scores[i] - scores[j]
            total += 1
            if ds * dr > 0:
                wins += 1
            elif abs(ds) <= EPS:
                wins += 0.5
    return wins / total if total > 0 else 0.5


def return_series_metrics(rets: list[float], periods_per_year: int = 252) -> dict[str, float]:
    n = len(rets)
    if n == 0:
        return {"sharpe": 0.0, "sortino": 0.0, "max_drawdown": 0.0, "cvar_95": 0.0, "cum_return": 0.0}
    mean_r = sum(rets) / n
    var_r = sum((r - mean_r) ** 2 for r in rets) / max(n - 1, 1)
    std_r = math.sqrt(var_r)
    down_sq = [min(0.0, r) ** 2 for r in rets]
    down_std = math.sqrt(sum(down_sq) / max(n, 1))

    sharpe = (mean_r / std_r * math.sqrt(periods_per_year)) if std_r > EPS else 0.0
    sortino = (mean_r / down_std * math.sqrt(periods_per_year)) if down_std > EPS else 0.0

    nav, peak, max_dd = 1.0, 1.0, 0.0
    for r in rets:
        nav *= max(0.0, 1.0 + r)
        peak = max(peak, nav)
        max_dd = max(max_dd, (peak - nav) / max(peak, EPS))

    sorted_r = sorted(rets)
    tail_k = max(1, int(math.ceil(0.05 * n)))
    cvar_95 = -sum(sorted_r[:tail_k]) / tail_k
    return {
        "sharpe": sharpe,
        "sortino": sortino,
        "max_drawdown": max_dd,
        "cvar_95": cvar_95,
        "cum_return": nav - 1.0,
    }


def expected_quantile_score(probs: list[float]) -> float:
    """Maps ordered quantile distribution (Q1..QK) to expected quantile in [0, 1]."""
    k = len(probs)
    if k <= 1:
        return probs[0] if probs else 0.5
    return sum((i / (k - 1)) * p for i, p in enumerate(probs))


def _tie_invariant_top_weights(items: list[tuple[str, float, float]], m: int, pick_highest: bool) -> dict[str, float]:
    """Allocate total weight 0.5 across the top (or bottom) m assets with exact tie-splitting.

    Completely invariant to input/alphabetical ticker order when model scores contain ties.
    """
    ordered = sorted(items, key=lambda x: x[1], reverse=pick_highest)
    cutoff = ordered[m - 1][1]
    strictly_in = [x[0] for x in ordered if (x[1] > cutoff + EPS if pick_highest else x[1] < cutoff - EPS)]
    at_boundary = [x[0] for x in ordered if abs(x[1] - cutoff) <= EPS]

    weights: dict[str, float] = {}
    slot_w = 0.5 / m
    for aid in strictly_in:
        weights[aid] = weights.get(aid, 0.0) + slot_w
    rem_slots = m - len(strictly_in)
    if rem_slots > 0 and at_boundary:
        tie_w = (rem_slots * slot_w) / len(at_boundary)
        for aid in at_boundary:
            weights[aid] = weights.get(aid, 0.0) + tie_w
    return weights


def cross_sectional_backtest(
    snapshots_by_date: dict[str, list[tuple[str, float, float]]],
    quantile: float = 0.2,
    fee_bps: float = 5.0,
    periods_per_year: int = 252,
) -> dict[str, float]:
    """Zero-hyperparameter Top-q vs Bottom-q cross-sectional long-short backtest with turnover fees.

    Tie-invariant: constant scores on a date yield zero position (zero fake alphabetical Sharpe).
    Transaction cost applies `fee_bps` per unit of traded notional `sum(|w_new - w_old|)`.
    """
    prev_weights: dict[str, float] = {}
    net_rets: list[float] = []
    turnovers: list[float] = []
    ics: list[float] = []
    pair_accs: list[float] = []
    top_k_hits: list[float] = []
    fee_rate = fee_bps * 1e-4

    for date_key in sorted(snapshots_by_date):
        items = snapshots_by_date[date_key]
        if len(items) < 5:
            continue
        scores = [x[1] for x in items]
        reals = [x[2] for x in items]
        ics.append(spearman_rank_ic(scores, reals))
        pair_accs.append(pairwise_ranking_accuracy(scores, reals))

        m = max(1, int(len(items) * quantile))
        if max(scores) - min(scores) <= EPS:
            # Constant zero-skill prediction -> flat cash position, exact random Top-K hit rate m/n
            weights: dict[str, float] = {}
            top_k_hits.append(m / len(items))
        else:
            long_w = _tie_invariant_top_weights(items, m=m, pick_highest=True)
            short_w = _tie_invariant_top_weights(items, m=m, pick_highest=False)
            weights = {}
            for aid, w in long_w.items():
                weights[aid] = weights.get(aid, 0.0) + w
            for aid, w in short_w.items():
                weights[aid] = weights.get(aid, 0.0) - w

            real_top_ids = {x[0] for x in sorted(items, key=lambda x: x[2])[-m:]}
            # Weight-averaged precision of predicted long leg against realized top-m
            top_k_hits.append(sum(w for aid, w in long_w.items() if aid in real_top_ids) / 0.5)

        all_assets = set(prev_weights) | set(weights)
        traded_notional = sum(abs(weights.get(a, 0.0) - prev_weights.get(a, 0.0)) for a in all_assets)
        turnover = 0.5 * traded_notional
        gross = sum(weights.get(aid, 0.0) * ret for aid, _, ret in items)
        net_rets.append(gross - traded_notional * fee_rate)
        turnovers.append(turnover)
        prev_weights = weights

    stats = return_series_metrics(net_rets, periods_per_year=periods_per_year)
    mean_ic = sum(ics) / len(ics) if ics else 0.0
    std_ic = math.sqrt(sum((x - mean_ic) ** 2 for x in ics) / max(len(ics) - 1, 1)) if len(ics) > 1 else 0.0
    stats.update(
        {
            "rank_ic": mean_ic,
            "icir": (mean_ic / std_ic) if std_ic > EPS else 0.0,
            "pairwise_acc": sum(pair_accs) / len(pair_accs) if pair_accs else 0.5,
            "top_k_precision": sum(top_k_hits) / len(top_k_hits) if top_k_hits else 0.0,
            "avg_turnover": sum(turnovers) / len(turnovers) if turnovers else 0.0,
            "num_rebalance_days": float(len(net_rets)),
        }
    )
    return stats


def volatility_managed_backtest(
    calib_pred_risk_scores: list[float],
    test_benchmark_returns: list[float],
    test_pred_risk_scores: list[float],
    fee_bps: float = 5.0,
    max_leverage: float = 1.5,
    periods_per_year: int = 252,
) -> dict[str, float]:
    """Causal Moreira & Muir (JF 2017) risk-managed portfolio for E4 Risk Expert & Fused Model.

    Scaling constant c_calib is anchored strictly on Calibration Split so test weights have zero look-ahead.
    """
    def var_proxy(s: float) -> float:
        return (0.05 + max(0.0, min(1.0, s))) ** 2
    c_calib = (
        sum(var_proxy(s) for s in calib_pred_risk_scores) / len(calib_pred_risk_scores)
        if calib_pred_risk_scores
        else var_proxy(0.5)
    )

    fee_rate = fee_bps * 1e-4
    prev_w = 1.0
    managed_rets: list[float] = []
    for r_bmk, s_risk in zip(test_benchmark_returns, test_pred_risk_scores):
        w = min(max_leverage, c_calib / var_proxy(s_risk))
        turnover = abs(w - prev_w)
        managed_rets.append(w * r_bmk - turnover * fee_rate)
        prev_w = w

    bmk_stats = return_series_metrics(test_benchmark_returns, periods_per_year=periods_per_year)
    mgd_stats = return_series_metrics(managed_rets, periods_per_year=periods_per_year)
    mgd_stats["bmk_sharpe"] = bmk_stats["sharpe"]
    mgd_stats["bmk_max_drawdown"] = bmk_stats["max_drawdown"]
    mgd_stats["sharpe_gain_vs_bmk"] = mgd_stats["sharpe"] - bmk_stats["sharpe"]
    mgd_stats["max_dd_reduction_vs_bmk"] = bmk_stats["max_drawdown"] - mgd_stats["max_drawdown"]
    return mgd_stats


def _infer_periods_per_year(dates: list[str], horizons: list[int] | None = None) -> int:
    """Infer causal annualization frequency from actual rebalance date spacing & horizon.

    Prevents inflating Sharpe/Sortino by sqrt(5) when evaluating weekly (h=5) non-overlapping snapshots.
    """
    unique_dates: list[dt.date] = []
    for d in sorted(set(dates)):
        try:
            unique_dates.append(dt.date.fromisoformat(str(d)[:10]))
        except Exception:
            continue
    if len(unique_dates) < 2:
        if horizons:
            h_med = sorted(horizons)[len(horizons) // 2]
            return max(1, int(round(252.0 / max(1, h_med))))
        return 252
    gaps = [(unique_dates[i] - unique_dates[i - 1]).days for i in range(1, len(unique_dates)) if unique_dates[i] > unique_dates[i - 1]]
    if not gaps:
        return 252
    gaps.sort()
    med_cal_gap = gaps[len(gaps) // 2]
    if med_cal_gap <= 2:
        return 252
    est_trading_gap = max(1, int(round(med_cal_gap * 5.0 / 7.0)))
    if horizons:
        h_med = sorted(horizons)[len(horizons) // 2]
        step = max(est_trading_gap, h_med) if med_cal_gap >= 4 else est_trading_gap
    else:
        step = est_trading_gap
    return max(1, int(round(252.0 / max(1, step))))


def _extract_risk_series(
    records: list[dict[str, Any]],
    temp: float,
) -> tuple[list[float], list[float], list[str], list[int]]:
    """Aggregate daily average predicted risk score and realized benchmark return in date order.

    When multiple markets exist (e.g. CN + US), computes per-(market, date) series and averages
    equal-weighted across active markets on each rebalance date so markets do not cross-contaminate.
    """
    by_mkt_date: dict[tuple[str, str], list[tuple[float, float]]] = defaultdict(list)
    horizons: list[int] = []
    for r in records:
        if "benchmark_return" not in r or r["benchmark_return"] is None:
            continue
        p = softmax(r["logits"], temperature=temp) if "logits" in r else r["probs"]
        risk_s = p[1] if len(p) == 2 else expected_quantile_score(p)
        date_key = str(r.get("date") or r.get("as_of_date") or "")
        mkt = str(r.get("market") or "ALL")
        if date_key:
            by_mkt_date[(mkt, date_key)].append((risk_s, float(r["benchmark_return"])))
            if r.get("label_horizon_days"):
                horizons.append(int(r["label_horizon_days"]))

    by_date_mkt_avgs: dict[str, list[tuple[float, float]]] = defaultdict(list)
    for (_, d), pairs in by_mkt_date.items():
        by_date_mkt_avgs[d].append(
            (sum(x[0] for x in pairs) / len(pairs), sum(x[1] for x in pairs) / len(pairs))
        )

    dates_sorted = sorted(by_date_mkt_avgs)
    risk_scores: list[float] = []
    bmk_rets: list[float] = []
    for d in dates_sorted:
        mkt_vals = by_date_mkt_avgs[d]
        risk_scores.append(sum(x[0] for x in mkt_vals) / len(mkt_vals))
        bmk_rets.append(sum(x[1] for x in mkt_vals) / len(mkt_vals))
    return risk_scores, bmk_rets, dates_sorted, horizons


def _score_subset(
    records: list[dict[str, Any]],
    temp: float,
    fee_bps: float,
    calib_subset: list[dict[str, Any]] | None = None,
    board_name: str | None = None,
) -> dict[str, Any]:
    probs_list: list[list[float]] = []
    raw_probs_list: list[list[float]] = []
    targets: list[int | list[float]] = []
    groups: dict[str, list[list[float]]] = defaultdict(list)
    cs_by_mkt_date: dict[str, dict[str, list[tuple[str, float, float]]]] = defaultdict(lambda: defaultdict(list))
    cs_horizons: list[int] = []

    pri_hits, pri_total = 0, 0
    aux_recalls: list[float] = []
    aux_precisions: list[float] = []
    active_expert_counts: list[int] = []

    for r in records:
        if "logits" in r:
            p = softmax(r["logits"], temperature=temp)
            raw_probs_list.append(softmax(r["logits"], temperature=1.0))
        else:
            p = r["probs"]
        probs_list.append(p)
        targets.append(r["target"])

        flip_key = r.get("flip_group_id") or r.get("group_id")
        if flip_key:
            groups[str(flip_key)].append(p)
        if all(k in r and r[k] is not None for k in ("date", "asset_id", "realized_return")):
            mkt = str(r.get("market") or "ALL")
            cs_by_mkt_date[mkt][str(r["date"])].append(
                (str(r["asset_id"]), expected_quantile_score(p), float(r["realized_return"]))
            )
            if r.get("label_horizon_days"):
                cs_horizons.append(int(r["label_horizon_days"]))
        if "routing_gt" in r and "routing_pred" in r and r["routing_gt"] and r["routing_pred"]:
            gt, pr = r["routing_gt"], r["routing_pred"]
            pri_total += 1
            if pr.get("primary") == gt.get("primary"):
                pri_hits += 1
            gt_aux = set(gt.get("auxiliary", []))
            pr_aux = set(pr.get("auxiliary", []))
            active_expert_counts.append(1 + len(pr_aux))
            if gt_aux:
                aux_recalls.append(len(gt_aux & pr_aux) / len(gt_aux))
            if pr_aux:
                aux_precisions.append(len(gt_aux & pr_aux) / len(pr_aux))
            elif not gt_aux:
                aux_precisions.append(1.0)

    acc, macro_f1 = accuracy_and_macro_f1(probs_list, targets)
    flip_agree, flip_swing = flip_consistency(groups)

    rep: dict[str, Any] = {
        "num_test_samples": len(records),
        "fitted_temperature": round(temp, 4),
        "accuracy": round(acc, 4),
        "macro_f1": round(macro_f1, 4),
        "flip_consistency": round(flip_agree, 4),
        "flip_max_prob_swing": round(flip_swing, 4),
        "adaptive_ece": round(adaptive_ece(probs_list, targets), 4),
        "brier_score": round(brier_score(probs_list, targets), 4),
        "rps_ordered": round(rps_score(probs_list, targets), 4),
        "nll": round(nll_loss(probs_list, targets), 4),
        "sharpness": round(sharpness(probs_list), 4),
    }
    if len(raw_probs_list) == len(targets) and raw_probs_list:
        rep["raw_adaptive_ece"] = round(adaptive_ece(raw_probs_list, targets), 4)
        rep["raw_brier_score"] = round(brier_score(raw_probs_list, targets), 4)
        rep["raw_nll"] = round(nll_loss(raw_probs_list, targets), 4)

    if pri_total > 0:
        r_rec = sum(aux_recalls) / len(aux_recalls) if aux_recalls else 1.0
        r_prec = sum(aux_precisions) / len(aux_precisions) if aux_precisions else 1.0
        r_f1 = (2.0 * r_prec * r_rec / (r_prec + r_rec)) if (r_prec + r_rec) > EPS else 0.0
        rep["router_primary_acc"] = round(pri_hits / pri_total, 4)
        rep["router_aux_recall"] = round(r_rec, 4)
        rep["router_aux_precision"] = round(r_prec, 4)
        rep["router_aux_f1"] = round(r_f1, 4)
        rep["router_avg_active_experts"] = round(sum(active_expert_counts) / len(active_expert_counts), 4)
    if cs_by_mkt_date:
        all_cs_dates = [d for mdict in cs_by_mkt_date.values() for d in mdict.keys()]
        ppy = _infer_periods_per_year(all_cs_dates, cs_horizons)
        if len(cs_by_mkt_date) == 1:
            only_dict = next(iter(cs_by_mkt_date.values()))
            bt = cross_sectional_backtest(only_dict, fee_bps=fee_bps, periods_per_year=ppy)
            bt["periods_per_year_used"] = float(ppy)
            rep["strategy_long_short"] = {k: round(v, 4) for k, v in bt.items()}
        else:
            per_mkt = {
                mkt: cross_sectional_backtest(mdict, fee_bps=fee_bps, periods_per_year=ppy)
                for mkt, mdict in sorted(cs_by_mkt_date.items())
            }
            valid_mkts = [v for v in per_mkt.values() if v.get("num_rebalance_days", 0.0) > 0]
            if valid_mkts:
                avg_keys = valid_mkts[0].keys()
                agg = {k: round(sum(m[k] for m in valid_mkts) / len(valid_mkts), 4) for k in avg_keys}
                agg["periods_per_year_used"] = float(ppy)
                agg["by_market"] = {m: {k: round(v, 4) for k, v in stats.items()} for m, stats in per_mkt.items()}
                rep["strategy_long_short"] = agg

    # Only run Moreira-Muir vol-managed backtest on explicit risk signals (never on return/asset_selection!)
    is_risk_subset = board_name == "risk" or (
        board_name is None and all(r.get("board", "risk") == "risk" for r in records if r.get("benchmark_return") is not None)
    )
    if is_risk_subset:
        test_risk_scores, test_bmk_rets, risk_dates, risk_horizons = _extract_risk_series(records, temp=temp)
        if len(test_bmk_rets) >= 3:
            calib_risk_scores, _, _, _ = _extract_risk_series(calib_subset or [], temp=temp)
            ppy_risk = _infer_periods_per_year(risk_dates, risk_horizons)
            vm = volatility_managed_backtest(
                calib_risk_scores,
                test_bmk_rets,
                test_risk_scores,
                fee_bps=fee_bps,
                periods_per_year=ppy_risk,
            )
            vm["periods_per_year_used"] = float(ppy_risk)
            rep["strategy_vol_managed"] = {k: round(v, 4) for k, v in vm.items()}
    return rep


def evaluate_predictions(
    calib_records: list[dict[str, Any]],
    test_records: list[dict[str, Any]],
    fee_bps: float = 5.0,
    min_board_calib_samples: int = 20,
) -> dict[str, Any]:
    """Unified multi-leaderboard evaluation: fits T on calib (global + per-board), scores overall + 7 sub-boards."""
    calib_logits = [r["logits"] for r in calib_records if "logits" in r]
    calib_targets = [r["target"] for r in calib_records if "logits" in r]
    global_temp = fit_temperature(calib_logits, calib_targets) if calib_logits else 1.0

    report = _score_subset(test_records, temp=global_temp, fee_bps=fee_bps, calib_subset=calib_records)
    report["fitted_temperature"] = round(global_temp, 4)

    by_board: dict[str, list[dict[str, Any]]] = defaultdict(list)
    calib_by_board: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for r in test_records:
        if "board" in r:
            by_board[r["board"]].append(r)
    for r in calib_records:
        if "board" in r:
            calib_by_board[r["board"]].append(r)

    if by_board:
        sub_boards: dict[str, Any] = {}
        ordered_boards = [b for b in BOARD_ORDER if b in by_board] + sorted(
            b for b in by_board if b not in BOARD_ORDER
        )
        for b in ordered_boards:
            cb = calib_by_board.get(b, [])
            cb_logits = [r["logits"] for r in cb if "logits" in r]
            cb_targets = [r["target"] for r in cb if "logits" in r]
            board_temp = fit_temperature(cb_logits, cb_targets) if len(cb_logits) >= min_board_calib_samples else global_temp
            sub_boards[b] = _score_subset(by_board[b], temp=board_temp, fee_bps=fee_bps, calib_subset=cb, board_name=b)

        report["sub_boards"] = sub_boards
        n_b = len(sub_boards)
        report["macro_board_accuracy"] = round(sum(sb["accuracy"] for sb in sub_boards.values()) / n_b, 4)
        report["macro_board_macro_f1"] = round(sum(sb["macro_f1"] for sb in sub_boards.values()) / n_b, 4)
        report["macro_board_ece"] = round(sum(sb["adaptive_ece"] for sb in sub_boards.values()) / n_b, 4)
        report["macro_board_brier"] = round(sum(sb["brier_score"] for sb in sub_boards.values()) / n_b, 4)
        report["macro_board_rps"] = round(sum(sb["rps_ordered"] for sb in sub_boards.values()) / n_b, 4)
    return report


def render_markdown_leaderboard(model_reports: dict[str, dict[str, Any]]) -> str:
    """Render the Section-4 7-Sub-Board attribution comparison table in Markdown."""
    headers = [
        "Model",
        "① basic_finance\n(Acc / ECE)",
        "② factor\n(Acc / F1)",
        "③ market\n(Acc / F1)",
        "④ text\n(Acc / F1)",
        "⑤ return\n(RPS↓ / IC↑ / Shp↑)",
        "⑥ risk\n(RPS↓ / ΔDD↑)",
        "⑦ asset_selection\n(TopK / Shp↑ / DD↓)",
        "Macro\n(Acc↑ / ECE↓)",
    ]
    lines = [
        "| " + " | ".join(h.replace("\n", "<br>") for h in headers) + " |",
        "| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |",
    ]
    for name, rep in model_reports.items():
        sb = rep.get("sub_boards", {})

        def fmt_cls(b: str, second: str = "macro_f1") -> str:
            if b not in sb:
                return "—"
            d = sb[b]
            return f"{d['accuracy']:.3f} / {d[second]:.3f}"

        def fmt_ret() -> str:
            if "return" not in sb:
                return "—"
            d = sb["return"]
            ls = d.get("strategy_long_short", {})
            ic = ls.get("rank_ic", 0.0)
            shp = ls.get("sharpe", 0.0)
            return f"{d['rps_ordered']:.3f} / {ic:+.3f} / {shp:+.2f}"

        def fmt_risk() -> str:
            if "risk" not in sb:
                return "—"
            d = sb["risk"]
            vm = d.get("strategy_vol_managed", {})
            ddd = vm.get("max_dd_reduction_vs_bmk", 0.0)
            return f"{d['rps_ordered']:.3f} / {ddd:+.3f}"

        def fmt_asset() -> str:
            if "asset_selection" not in sb:
                return "—"
            d = sb["asset_selection"]
            ls = d.get("strategy_long_short", {})
            tk = ls.get("top_k_precision", d["accuracy"])
            shp = ls.get("sharpe", 0.0)
            dd = ls.get("max_drawdown", 0.0)
            return f"{tk:.3f} / {shp:+.2f} / {dd:.3f}"

        macro_str = (
            f"{rep.get('macro_board_accuracy', rep['accuracy']):.3f} / "
            f"{rep.get('macro_board_ece', rep['adaptive_ece']):.3f}"
        )
        row = [
            f"`{name}`",
            fmt_cls("basic_finance", "adaptive_ece"),
            fmt_cls("factor", "macro_f1"),
            fmt_cls("market", "macro_f1"),
            fmt_cls("text", "macro_f1"),
            fmt_ret(),
            fmt_risk(),
            fmt_asset(),
            macro_str,
        ]
        lines.append("| " + " | ".join(row) + " |")
    return "\n".join(lines)


def main() -> None:
    parser = argparse.ArgumentParser(description="Kurumi-31B Unified Benchmark Evaluator")
    parser.add_argument("--calib", type=Path, help="Calibration split predictions JSONL (optional)")
    parser.add_argument("--test", type=Path, required=True, help="Blind test split predictions JSONL")
    parser.add_argument("--fee-bps", type=float, default=5.0)
    parser.add_argument("--markdown", action="store_true", help="Also print Markdown summary table")
    parser.add_argument("--model-name", type=str, default="candidate")
    args = parser.parse_args()

    def load(p: Path) -> list[dict[str, Any]]:
        return [json.loads(line) for line in p.read_text(encoding="utf-8").splitlines() if line.strip()]
    calib_recs = load(args.calib) if args.calib and args.calib.exists() else []
    test_recs = load(args.test)
    report = evaluate_predictions(calib_recs, test_recs, fee_bps=args.fee_bps)
    print(json.dumps(report, indent=2, ensure_ascii=False))
    if args.markdown:
        print("\n" + render_markdown_leaderboard({args.model_name: report}))


if __name__ == "__main__":
    main()
