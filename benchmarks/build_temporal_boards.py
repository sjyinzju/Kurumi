"""Temporal 3-Board Builder (⑤ return, ⑥ risk, ⑦ asset_selection) & Teammate Feature Contract.

Implements the locked date-split interface required by `kurumi_benchmark_plan.md` Section 3:
    build_dataset(start_date, end_date, panel_rows, split=..., ...)

Teammates building E1/E2/E3/E4 market pipelines run `start_date..2025-02-28` for training;
the benchmark owner runs the EXACT same feature builder on:
  - calib (30%): 2025-04-01 .. 2025-09-30 (with label_end_date <= 2025-09-30 purge!)
  - test  (70%): 2025-11-01 .. 2026-12-01 (blind sealed test)
Embargo windows (2025-03 and 2025-10) are dropped automatically.

Pure Python stdlib implementation (zero external dependency required).
"""
from __future__ import annotations

import argparse
import csv
import datetime as dt
import json
import math
import random
import sys
from collections import defaultdict
from pathlib import Path
from typing import Any

_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from kurumi.evaluation.contract import (  # noqa: E402
    CALIB_END,
    CALIB_START,
    TEST_START,
    TRAIN_CUTOFF,
    TRAIN_LONG_HORIZON_CUTOFF,
    extract_sealed_truth,
    hl_gauss_targets,
    sha256_file,
    strip_truth_for_blind_input,
    validate_record,
)

TEMPORAL_BOARDS = ("return", "risk", "asset_selection")

RETURN_QUANTILE_CRITERIA = {
    "Q1": "Bottom 20% cross-sectional forward return (strong underperformance)",
    "Q2": "20%–40% cross-sectional forward return (moderate underperformance)",
    "Q3": "40%–60% cross-sectional forward return (neutral / market-like)",
    "Q4": "60%–80% cross-sectional forward return (moderate outperformance)",
    "Q5": "Top 20% cross-sectional forward return (strong outperformance)",
}

RISK_QUANTILE_CRITERIA = {
    "Q1": "Very low forward realized volatility / benign regime",
    "Q2": "Below-median forward realized volatility",
    "Q3": "Normal forward realized volatility",
    "Q4": "Elevated forward realized volatility / caution",
    "Q5": "Extreme forward realized volatility / tail-risk stress",
}

ASSET_SELECTION_CRITERIA = {
    "Q1": "Bottom 20% risk-adjusted forward utility (avoid / short candidate)",
    "Q2": "20%–40% risk-adjusted forward utility (underweight)",
    "Q3": "40%–60% risk-adjusted forward utility (neutral hold)",
    "Q4": "60%–80% risk-adjusted forward utility (overweight)",
    "Q5": "Top 20% risk-adjusted forward utility (top conviction long)",
}


def _parse_date(val: str) -> dt.date:
    return dt.date.fromisoformat(str(val)[:10])


def _mean(xs: list[float]) -> float:
    return sum(xs) / len(xs) if xs else 0.0


def _std(xs: list[float]) -> float:
    n = len(xs)
    if n < 2:
        return 0.0
    m = sum(xs) / n
    return math.sqrt(sum((x - m) ** 2 for x in xs) / (n - 1))


def _percentile_ranks_p01_p99(values_by_asset: dict[str, float]) -> dict[str, int]:
    """Cross-sectional rank mapped strictly to integer P01..P99 on a single date (zero future info)."""
    n = len(values_by_asset)
    if n == 0:
        return {}
    if n == 1:
        only = next(iter(values_by_asset))
        return {only: 50}
    ordered = sorted(values_by_asset.items(), key=lambda kv: (kv[1], kv[0]))
    out: dict[str, int] = {}
    for idx, (aid, _) in enumerate(ordered):
        pct = 1 + int(round(98.0 * idx / (n - 1)))
        out[aid] = max(1, min(99, pct))
    return out


def _quantile_edges(vals: list[float], k: int = 5) -> list[float]:
    if not vals:
        return [0.05, 0.12, 0.18, 0.25, 0.35, 0.60]
    s = sorted(vals)
    n = len(s)
    edges = []
    for i in range(k + 1):
        pos = min(n - 1, max(0, int(round(i * (n - 1) / k))))
        edges.append(s[pos])
    # Ensure strictly increasing edges for HL-Gauss
    for i in range(1, len(edges)):
        if edges[i] <= edges[i - 1]:
            edges[i] = edges[i - 1] + 1e-4
    return edges


def _safe_float(val: Any, default: float | None = None) -> float | None:
    if val is None:
        return default
    s = str(val).strip()
    if not s:
        return default
    try:
        x = float(s)
        return x if math.isfinite(x) else default
    except Exception:
        return default


def load_market_panel(path: Path) -> list[dict[str, Any]]:
    """Load OHLCV/TRI market panel from CSV or JSONL.

    Required columns/fields: date, asset_id, close (or tri).
    Optional columns/fields: market, open, high, low, volume, tri, benchmark_return,
                             factor_card, news_summary, macro_regime.
    """
    rows: list[dict[str, Any]] = []
    if path.suffix.lower() == ".jsonl":
        for line in path.read_text(encoding="utf-8").splitlines():
            if line.strip():
                rows.append(json.loads(line))
    else:
        with path.open("r", encoding="utf-8-sig", newline="") as f:
            for r in csv.DictReader(f):
                close_v = _safe_float(r.get("close"))
                tri_v = _safe_float(r.get("tri"), close_v)
                if close_v is None and tri_v is None:
                    continue
                base_p = tri_v if tri_v is not None else close_v
                rec: dict[str, Any] = {
                    "date": str(r["date"])[:10],
                    "asset_id": str(r["asset_id"]).strip(),
                    "market": str(r.get("market") or "US").strip(),
                    "close": close_v if close_v is not None else base_p,
                    "tri": base_p,
                    "open": _safe_float(r.get("open"), base_p),
                    "high": _safe_float(r.get("high"), base_p),
                    "low": _safe_float(r.get("low"), base_p),
                    "volume": _safe_float(r.get("volume"), 1.0),
                }
                bmk_v = _safe_float(r.get("benchmark_return"))
                if bmk_v is not None:
                    rec["benchmark_return"] = bmk_v
                if r.get("factor_card"):
                    rec["factor_card"] = json.loads(r["factor_card"])
                if r.get("news_summary"):
                    rec["news_summary"] = str(r["news_summary"])
                if r.get("macro_regime"):
                    rec["macro_regime"] = str(r["macro_regime"])
                rows.append(rec)
    return rows


def generate_synthetic_market_panel(
    start_date: str = "2024-01-02",
    end_date: str = "2026-12-01",
    n_assets_per_market: int = 12,
    seed: int = 42,
) -> list[dict[str, Any]]:
    """Generate a realistic 3-year CN+US multi-regime daily panel for end-to-end pipeline verification.

    Includes:
      - Persistent factor drift + mild cross-sectional momentum/reversal alpha (so G0 learns real signal)
      - GARCH-like volatility clustering + a severe 2026 stress drawdown regime (tests E4 vol-managed backtest)
      - Strict business-day calendar spanning train (<=2025-02-28), calib (2025-04..09), test (>=2025-11)
    """
    rng = random.Random(seed)
    d0 = _parse_date(start_date)
    d1 = _parse_date(end_date)

    dates: list[dt.date] = []
    cur = d0
    while cur <= d1:
        if cur.weekday() < 5:
            dates.append(cur)
        cur += dt.timedelta(days=1)

    rows: list[dict[str, Any]] = []
    for market in ("CN", "US"):
        assets = [f"{market}_A{i:02d}" for i in range(1, n_assets_per_market + 1)]
        tri = {a: 100.0 for a in assets}
        vol_state = {a: 0.012 for a in assets}
        latent_score = {a: rng.gauss(0.0, 1.0) for a in assets}
        prev_ret = {a: 0.0 for a in assets}
        mkt_vol = 0.011

        for t_idx, d in enumerate(dates):
            # Inject realistic volatility stress episodes in both calib and test windows
            is_stress = (dt.date(2025, 6, 15) <= d <= dt.date(2025, 7, 15)) or (
                dt.date(2026, 3, 1) <= d <= dt.date(2026, 4, 20)
            ) or (dt.date(2026, 8, 15) <= d <= dt.date(2026, 9, 15))

            target_mkt_vol = 0.032 if is_stress else 0.010
            mkt_vol = 0.85 * mkt_vol + 0.15 * target_mkt_vol
            mkt_drift = -0.0045 if is_stress else 0.0005
            mkt_shock = rng.gauss(mkt_drift, mkt_vol)

            macro_regime = "risk_off_stress" if mkt_vol > 0.020 else ("bull_trend" if mkt_shock > 0 else "range_bound")

            for a_idx, aid in enumerate(assets):
                # Slowly mean-reverting latent quality/momentum signal + GARCH vol persistence
                latent_score[aid] = 0.94 * latent_score[aid] + rng.gauss(0.0, 0.35)
                vol_state[aid] = math.sqrt(
                    0.82 * (vol_state[aid] ** 2) + 0.14 * (prev_ret[aid] ** 2) + 0.04 * (mkt_vol ** 2)
                )
                vol_state[aid] = max(0.005, min(0.08, vol_state[aid]))

                alpha = 0.0012 * latent_score[aid] + 0.12 * prev_ret[aid]
                beta = 0.85 + 0.03 * (a_idx % 5)
                ret = beta * mkt_shock + alpha + rng.gauss(0.0, vol_state[aid])
                ret = max(-0.18, min(0.18, ret))

                prev_p = tri[aid]
                new_p = max(1.0, prev_p * (1.0 + ret))
                tri[aid] = new_p
                prev_ret[aid] = ret

                intraday = abs(ret) + vol_state[aid] * (0.6 + rng.random() * 0.6)
                high_p = max(prev_p, new_p) * (1.0 + 0.4 * intraday)
                low_p = min(prev_p, new_p) * max(0.5, 1.0 - 0.4 * intraday)
                volume = 1e6 * (1.0 + 2.5 * (vol_state[aid] / 0.012) + 0.3 * rng.random())

                has_event = (t_idx + a_idx * 7) % 19 == 0
                news = (
                    f"{aid}: {'Quarterly earnings beat consensus with margin expansion' if latent_score[aid] > 0 else 'Guidance lowered amid rising input costs'}."
                    if has_event
                    else "none"
                )
                rows.append(
                    {
                        "date": d.isoformat(),
                        "asset_id": aid,
                        "market": market,
                        "open": round(prev_p, 4),
                        "high": round(high_p, 4),
                        "low": round(low_p, 4),
                        "close": round(new_p, 4),
                        "tri": round(new_p, 4),
                        "volume": round(volume, 2),
                        "macro_regime": macro_regime,
                        "news_summary": news,
                        "factor_card": {
                            "roe_z": round(latent_score[aid] * 0.8 + rng.gauss(0, 0.3), 2),
                            "ep_z": round(0.5 * latent_score[aid] + rng.gauss(0, 0.5), 2),
                            "crowding_score": round(min(1.0, max(0.0, 0.3 + 0.25 * abs(latent_score[aid]))), 2),
                        },
                    }
                )
    return rows


def _compute_causal_features_and_targets(
    panel_rows: list[dict[str, Any]],
    horizon_days: int = 5,
) -> list[dict[str, Any]]:
    """Compute strictly causal point-in-time features (<=t) and post-hoc forward labels (t+1..t+h)."""
    by_mkt_asset: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
    mkt_dates: dict[str, set[str]] = defaultdict(set)
    for r in panel_rows:
        mkt = str(r.get("market") or "US")
        aid = str(r["asset_id"])
        d_str = str(r["date"])[:10]
        by_mkt_asset[(mkt, aid)].append(r)
        mkt_dates[mkt].add(d_str)

    # Canonical exchange trading calendar per market so suspensions never shift t+h silently
    mkt_calendar = {m: sorted(ds) for m, ds in mkt_dates.items()}
    mkt_date_idx = {m: {d: idx for idx, d in enumerate(cal)} for m, cal in mkt_calendar.items()}

    # First compute per-asset causal time series and forward outcomes
    enriched_by_mkt_date: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
    for (mkt, aid), series in by_mkt_asset.items():
        series.sort(key=lambda x: str(x["date"])[:10])
        n = len(series)
        cal = mkt_calendar[mkt]
        d_to_cal = mkt_date_idx[mkt]
        date_to_pos = {str(x["date"])[:10]: idx for idx, x in enumerate(series)}
        tris = [float(x.get("tri", x["close"])) for x in series]
        highs = [float(x.get("high", tris[i])) for i, x in enumerate(series)]
        lows = [float(x.get("low", tris[i])) for i, x in enumerate(series)]
        vols = [float(x.get("volume", 1.0)) for x in series]
        daily_rets = [0.0] + [(tris[i] / max(tris[i - 1], 1e-12) - 1.0) for i in range(1, n)]

        for i in range(60, n):
            if tris[i] <= 0.0:
                continue
            d_str = str(series[i]["date"])[:10]
            cal_pos = d_to_cal[d_str]
            if cal_pos + horizon_days >= len(cal):
                continue
            end_str = cal[cal_pos + horizon_days]
            # Strict exchange-calendar target lookup: skip if suspended/missing on target trading day
            end_pos = date_to_pos.get(end_str)
            if end_pos is None or end_pos <= i:
                continue

            # Causal return / volume features (strictly <= i)
            ret_1d = daily_rets[i]
            ret_5d = tris[i] / max(tris[i - 5], 1e-12) - 1.0
            ret_20d = tris[i] / max(tris[i - 20], 1e-12) - 1.0
            ret_60d = tris[i] / max(tris[i - 60], 1e-12) - 1.0
            ma20 = _mean(tris[i - 19 : i + 1])
            ma20_ratio = tris[i] / max(ma20, 1e-12) - 1.0
            vol_5 = _mean(vols[i - 4 : i + 1])
            vol_20 = _mean(vols[i - 19 : i + 1])
            vol_ratio = vol_5 / max(vol_20, 1e-12)

            # Causal HAR-RV & tail-risk features (strictly <= i)
            rv_1d = abs(daily_rets[i]) * math.sqrt(252.0)
            rv_5d = _std(daily_rets[i - 4 : i + 1]) * math.sqrt(252.0)
            rv_22d = _std(daily_rets[i - 21 : i + 1]) * math.sqrt(252.0)
            down_sq_20 = [min(0.0, r) ** 2 for r in daily_rets[i - 19 : i + 1]]
            downside_vol_20d = math.sqrt(_mean(down_sq_20) * 252.0)
            peak_20 = max(tris[i - 19 : i + 1])
            drawdown_20d = (peak_20 - tris[i]) / max(peak_20, 1e-12)
            hl_logs = [
                (math.log(max(highs[j], 1e-12) / max(lows[j], 1e-12)) ** 2) / (4.0 * math.log(2.0))
                for j in range(i - 4, i + 1)
            ]
            parkinson_vol_5d = math.sqrt(max(0.0, _mean(hl_logs)) * 252.0)
            abs_rets_20 = [abs(r) for r in daily_rets[i - 19 : i + 1]]
            vol_of_vol_20d = _std(abs_rets_20) * math.sqrt(252.0)

            # Post-hoc forward labels (strictly > i, up to exact exchange calendar target date end_pos)
            fwd_ret = tris[end_pos] / max(tris[i], 1e-12) - 1.0
            fwd_daily = daily_rets[i + 1 : end_pos + 1]
            fwd_rv = (_std(fwd_daily) if len(fwd_daily) >= 2 else abs(fwd_ret)) * math.sqrt(252.0)
            # Forward max drawdown over t+1..t+h
            peak_fwd = tris[i]
            fwd_mdd = 0.0
            for p_f in tris[i + 1 : end_pos + 1]:
                peak_fwd = max(peak_fwd, p_f)
                fwd_mdd = max(fwd_mdd, (peak_fwd - p_f) / max(peak_fwd, 1e-12))

            row_meta = series[i]
            enriched_by_mkt_date[(mkt, d_str)].append(
                {
                    "date": d_str,
                    "label_end_date": end_str,
                    "market": mkt,
                    "asset_id": aid,
                    "raw_features": {
                        "ret_1d": round(ret_1d, 6),
                        "ret_5d": round(ret_5d, 6),
                        "ret_20d": round(ret_20d, 6),
                        "ret_60d": round(ret_60d, 6),
                        "ma20_ratio": round(ma20_ratio, 6),
                        "vol_ratio_5_20": round(vol_ratio, 6),
                        "rv_1d": round(rv_1d, 6),
                        "rv_5d": round(rv_5d, 6),
                        "rv_22d": round(rv_22d, 6),
                        "downside_vol_20d": round(downside_vol_20d, 6),
                        "drawdown_20d": round(drawdown_20d, 6),
                        "parkinson_vol_5d": round(parkinson_vol_5d, 6),
                        "vol_of_vol_20d": round(vol_of_vol_20d, 6),
                    },
                    "factor_card": row_meta.get("factor_card") or {},
                    "news_summary": row_meta.get("news_summary") or "none",
                    "macro_regime": row_meta.get("macro_regime") or "neutral",
                    "benchmark_return_override": row_meta.get("benchmark_return"),
                    "fwd_ret": fwd_ret,
                    "fwd_rv": fwd_rv,
                    "fwd_mdd": fwd_mdd,
                    "fwd_sharpe_proxy": fwd_ret / max(fwd_rv, 0.10),
                }
            )

    # Cross-sectional P01..P99 standardization + equal-weight market benchmark per (market, date)
    p01_keys = ("ret_1d", "ret_5d", "ret_20d", "ret_60d", "ma20_ratio", "vol_ratio_5_20", "rv_5d", "rv_22d")
    all_snapshots: list[dict[str, Any]] = []
    for (mkt, d_str), items in sorted(enriched_by_mkt_date.items()):
        if len(items) < 5:
            continue
        # Causal cross-sectional P01..P99 ranks
        ranks_by_feat = {
            k: _percentile_ranks_p01_p99({it["asset_id"]: it["raw_features"][k] for it in items})
            for k in p01_keys
        }
        # Causal market-level summary at date t
        mkt_breadth_20d = sum(1 for it in items if it["raw_features"]["ret_20d"] > 0) / len(items)
        mkt_avg_rv_22d = _mean([it["raw_features"]["rv_22d"] for it in items])
        mkt_avg_ret_5d = _mean([it["raw_features"]["ret_5d"] for it in items])

        # Post-hoc cross-sectional forward return & risk-adjusted utility percentiles (labels only)
        fwd_ret_ranks = _percentile_ranks_p01_p99({it["asset_id"]: it["fwd_ret"] for it in items})
        fwd_util_ranks = _percentile_ranks_p01_p99({it["asset_id"]: it["fwd_sharpe_proxy"] for it in items})
        ew_bmk_fwd_ret = _mean([it["fwd_ret"] for it in items])

        for it in items:
            aid = it["asset_id"]
            it["p01_p99_card"] = {f"{k}_pct": ranks_by_feat[k][aid] for k in p01_keys}
            it["market_state"] = {
                "market": mkt,
                "macro_regime": it["macro_regime"],
                "breadth_20d": round(mkt_breadth_20d, 4),
                "market_avg_rv_22d": round(mkt_avg_rv_22d, 4),
                "market_avg_ret_5d": round(mkt_avg_ret_5d, 4),
            }
            it["fwd_ret_u"] = (fwd_ret_ranks[aid] - 1) / 98.0
            it["fwd_util_u"] = (fwd_util_ranks[aid] - 1) / 98.0
            it["benchmark_return"] = (
                float(it["benchmark_return_override"])
                if it["benchmark_return_override"] is not None
                else ew_bmk_fwd_ret
            )
            all_snapshots.append(it)
    return all_snapshots


def _hard_quantile_label(value: float, bin_edges: list[float]) -> str:
    """Map a realized scalar strictly onto its hard quantile bin label Q1..QK for calib/test evaluation."""
    k = len(bin_edges) - 1
    idx = 0
    for edge in bin_edges[1:-1]:
        if value >= edge:
            idx += 1
    return f"Q{min(max(idx, 0), k - 1) + 1}"


def build_dataset(
    start_date: str,
    end_date: str,
    panel_rows: list[dict[str, Any]],
    split: str,
    boards: tuple[str, ...] = TEMPORAL_BOARDS,
    horizon_days: int = 5,
    risk_vol_edges: list[float] | None = None,
    rebalance_stride: int = 5,
) -> tuple[dict[str, list[dict[str, Any]]], list[float]]:
    """Standardized teammate & owner dataset builder: `build_dataset(start_date, end_date)`.

    Generates contract-validated Karpo JSONL records for `return`, `risk`, and `asset_selection`
    within `[start_date, end_date]`, strictly respecting purge boundaries so `label_end_date`
    never crosses into an embargo or later split.

    Returns (records_by_board, risk_vol_edges_fitted_on_train).
    """
    d_start = _parse_date(start_date)
    d_end = _parse_date(end_date)
    snapshots = _compute_causal_features_and_targets(panel_rows, horizon_days=horizon_days)

    # Fit volatility quantile edges strictly on training window (<= 2025-02-28) to avoid test leakage
    if risk_vol_edges is None:
        train_rvs = [
            s["fwd_rv"]
            for s in snapshots
            if _parse_date(s["date"]) <= TRAIN_CUTOFF and _parse_date(s["label_end_date"]) <= TRAIN_CUTOFF
        ]
        risk_vol_edges = _quantile_edges(train_rvs, k=5)

    # Subsample non-overlapping rebalance dates PER MARKET so CN/US holiday calendars never distort stride
    dates_by_mkt: dict[str, set[str]] = defaultdict(set)
    for s in snapshots:
        if d_start <= _parse_date(s["date"]) <= d_end and _parse_date(s["label_end_date"]) <= d_end:
            dates_by_mkt[s["market"]].add(s["date"])
    selected_mkt_dates = {
        (m, d)
        for m, ds in dates_by_mkt.items()
        for d in sorted(ds)[:: max(1, rebalance_stride)]
    }

    out: dict[str, list[dict[str, Any]]] = {b: [] for b in boards}
    unit_edges = [0.0, 0.2, 0.4, 0.6, 0.8, 1.0]

    for s in snapshots:
        if (s["market"], s["date"]) not in selected_mkt_dates:
            continue
        d_as_of = _parse_date(s["date"])
        d_end_lbl = _parse_date(s["label_end_date"])

        # Hard date/embargo lock (including 1-year horizon cutoff when horizon_days >= 180)
        train_cutoff = TRAIN_LONG_HORIZON_CUTOFF if horizon_days >= 180 else TRAIN_CUTOFF
        if split == "train" and (d_as_of > train_cutoff or d_end_lbl > TRAIN_CUTOFF):
            continue
        if split == "calib" and not (CALIB_START <= d_as_of <= CALIB_END and d_end_lbl <= CALIB_END):
            continue
        if split == "test" and d_as_of < TEST_START:
            continue

        aid = s["asset_id"]
        mkt = s["market"]
        d_str = s["date"]
        num_vec = [
            s["p01_p99_card"]["ret_1d_pct"] / 100.0,
            s["p01_p99_card"]["ret_5d_pct"] / 100.0,
            s["p01_p99_card"]["ret_20d_pct"] / 100.0,
            s["p01_p99_card"]["ret_60d_pct"] / 100.0,
            s["p01_p99_card"]["ma20_ratio_pct"] / 100.0,
            s["p01_p99_card"]["vol_ratio_5_20_pct"] / 100.0,
            s["raw_features"]["rv_1d"],
            s["raw_features"]["rv_5d"],
            s["raw_features"]["rv_22d"],
            s["raw_features"]["downside_vol_20d"],
            s["raw_features"]["drawdown_20d"],
            s["raw_features"]["parkinson_vol_5d"],
            s["raw_features"]["vol_of_vol_20d"],
            s["market_state"]["breadth_20d"],
            s["market_state"]["market_avg_rv_22d"],
            float(s["factor_card"].get("roe_z", 0.0)),
            float(s["factor_card"].get("ep_z", 0.0)),
        ]

        # ⑤ return board (E3): HL-Gauss soft targets for train; hard realized quantile bin for calib/test
        if "return" in out:
            soft_ret = hl_gauss_targets(s["fwd_ret_u"], unit_edges, sigma=0.15)
            ret_gt: Any = [round(x, 6) for x in soft_ret] if split == "train" else _hard_quantile_label(s["fwd_ret_u"], unit_edges)
            rec_ret = {
                "sample_id": f"ret_{mkt}_{aid}_{d_str}_h{horizon_days}",
                "board": "return",
                "split": split,
                "as_of_date": d_str,
                "label_end_date": s["label_end_date"],
                "label_horizon_days": horizon_days,
                "market": mkt,
                "asset_id": aid,
                "source": "kurumi_e3_p01_p99",
                "state": {
                    "market": mkt,
                    "asset_id": aid,
                    "as_of_date": d_str,
                    "horizon_days": horizon_days,
                    "p01_p99_card": s["p01_p99_card"],
                    "numeric_features": [round(x, 6) for x in num_vec[:8]],
                },
                "questions": {
                    "ret_q": {
                        "type": "choice",
                        "instructions": f"Predict the forward {horizon_days}-trading-day cross-sectional return quantile (Q1..Q5).",
                        "criteria": RETURN_QUANTILE_CRITERIA,
                    }
                },
                "ground_truth": {"ret_q": ret_gt},
                "routing_gt": {"primary": "E3_return_dist", "auxiliary": []},
                "realized_return": round(s["fwd_ret"], 6),
            }
            errs = validate_record(rec_ret)
            if errs:
                raise ValueError(f"Invalid return record {rec_ret['sample_id']}: {errs}")
            out["return"].append(rec_ret)

        # ⑥ risk board (E4): HL-Gauss soft targets for train; hard realized volatility bin for calib/test
        if "risk" in out:
            soft_rv = hl_gauss_targets(s["fwd_rv"], risk_vol_edges)
            risk_gt: Any = [round(x, 6) for x in soft_rv] if split == "train" else _hard_quantile_label(s["fwd_rv"], risk_vol_edges)
            rec_risk = {
                "sample_id": f"risk_{mkt}_{aid}_{d_str}_h{horizon_days}",
                "board": "risk",
                "split": split,
                "as_of_date": d_str,
                "label_end_date": s["label_end_date"],
                "label_horizon_days": horizon_days,
                "market": mkt,
                "asset_id": aid,
                "source": "kurumi_e4_har_rv",
                "state": {
                    "market": mkt,
                    "asset_id": aid,
                    "as_of_date": d_str,
                    "horizon_days": horizon_days,
                    "har_rv_card": {
                        "rv_1d": s["raw_features"]["rv_1d"],
                        "rv_5d": s["raw_features"]["rv_5d"],
                        "rv_22d": s["raw_features"]["rv_22d"],
                        "downside_vol_20d": s["raw_features"]["downside_vol_20d"],
                        "drawdown_20d": s["raw_features"]["drawdown_20d"],
                        "parkinson_vol_5d": s["raw_features"]["parkinson_vol_5d"],
                        "vol_of_vol_20d": s["raw_features"]["vol_of_vol_20d"],
                    },
                    "market_vol_context": s["market_state"],
                    "numeric_features": [round(x, 6) for x in num_vec[6:15]],
                },
                "questions": {
                    "risk_q": {
                        "type": "choice",
                        "instructions": f"Predict the forward {horizon_days}-trading-day realized volatility & tail-risk bucket (Q1..Q5).",
                        "criteria": RISK_QUANTILE_CRITERIA,
                    }
                },
                "ground_truth": {"risk_q": risk_gt},
                "routing_gt": {"primary": "E4_risk", "auxiliary": []},
                "realized_vol": round(s["fwd_rv"], 6),
                "realized_drawdown": round(s["fwd_mdd"], 6),
                "benchmark_return": round(s["benchmark_return"], 6),
            }
            errs = validate_record(rec_risk)
            if errs:
                raise ValueError(f"Invalid risk record {rec_risk['sample_id']}: {errs}")
            out["risk"].append(rec_risk)

        # ⑦ asset_selection board (Pre-Router + Staged Fusion): HL-Gauss soft for train; hard realized utility bin for calib/test
        if "asset_selection" in out:
            soft_util = hl_gauss_targets(s["fwd_util_u"], unit_edges, sigma=0.15)
            util_gt: Any = [round(x, 6) for x in soft_util] if split == "train" else _hard_quantile_label(s["fwd_util_u"], unit_edges)
            aux_experts = ["E4_risk"]
            if s["factor_card"]:
                aux_experts.append("E1_factor")
            if s["news_summary"] != "none" or s["market_state"]["macro_regime"] == "risk_off_stress":
                aux_experts.append("E2_macro_event")

            rec_sel = {
                "sample_id": f"sel_{mkt}_{aid}_{d_str}_h{horizon_days}",
                "board": "asset_selection",
                "split": split,
                "as_of_date": d_str,
                "label_end_date": s["label_end_date"],
                "label_horizon_days": horizon_days,
                "market": mkt,
                "asset_id": aid,
                "source": "kurumi_composite_4d",
                "state": {
                    "market": mkt,
                    "asset_id": aid,
                    "as_of_date": d_str,
                    "horizon_days": horizon_days,
                    "market_state": s["market_state"],
                    "text_event": s["news_summary"],
                    "factor_card": s["factor_card"],
                    "return_panel_p01_p99": s["p01_p99_card"],
                    "risk_panel_har_rv": {
                        "rv_1d": s["raw_features"]["rv_1d"],
                        "rv_5d": s["raw_features"]["rv_5d"],
                        "rv_22d": s["raw_features"]["rv_22d"],
                        "drawdown_20d": s["raw_features"]["drawdown_20d"],
                    },
                    "numeric_features": [round(x, 6) for x in num_vec],
                },
                "questions": {
                    "select_q": {
                        "type": "choice",
                        "instructions": (
                            f"Jointly integrate market regime, news/events, factor panel, return quantiles, and HAR-RV risk "
                            f"to rate this asset's forward {horizon_days}-day risk-adjusted attractiveness (Q1..Q5)."
                        ),
                        "criteria": ASSET_SELECTION_CRITERIA,
                    }
                },
                "ground_truth": {"select_q": util_gt},
                "routing_gt": {"primary": "E3_return_dist", "auxiliary": sorted(aux_experts)},
                "realized_return": round(s["fwd_ret"], 6),
                "realized_vol": round(s["fwd_rv"], 6),
            }
            errs = validate_record(rec_sel)
            if errs:
                raise ValueError(f"Invalid asset_selection record {rec_sel['sample_id']}: {errs}")
            out["asset_selection"].append(rec_sel)

    return out, risk_vol_edges


def package_temporal_boards(
    panel_rows: list[dict[str, Any]],
    out_dir: Path,
    horizon_days: int = 5,
    rebalance_stride: int = 5,
    train_start: str = "2020-01-01",
    test_end: str = "2026-12-31",
) -> dict[str, Any]:
    """Generate locked train / calib / test temporal splits and seal calib/test answer keys."""
    train_by_b, risk_edges = build_dataset(
        start_date=train_start,
        end_date=TRAIN_CUTOFF.isoformat(),
        panel_rows=panel_rows,
        split="train",
        horizon_days=horizon_days,
        risk_vol_edges=None,
        rebalance_stride=rebalance_stride,
    )
    calib_by_b, _ = build_dataset(
        start_date=CALIB_START.isoformat(),
        end_date=CALIB_END.isoformat(),
        panel_rows=panel_rows,
        split="calib",
        horizon_days=horizon_days,
        risk_vol_edges=risk_edges,
        rebalance_stride=rebalance_stride,
    )
    test_by_b, _ = build_dataset(
        start_date=TEST_START.isoformat(),
        end_date=test_end,
        panel_rows=panel_rows,
        split="test",
        horizon_days=horizon_days,
        risk_vol_edges=risk_edges,
        rebalance_stride=rebalance_stride,
    )

    dist_train = out_dir / "dist" / "train"
    sealed = out_dir / "sealed"
    for d in (
        dist_train,
        sealed / "calib_inputs",
        sealed / "calib_truth",
        sealed / "test_inputs",
        sealed / "test_truth",
    ):
        d.mkdir(parents=True, exist_ok=True)

    def _write_jsonl(path: Path, recs: list[dict[str, Any]]) -> str:
        with path.open("w", encoding="utf-8") as f:
            for r in recs:
                f.write(json.dumps(r, ensure_ascii=False) + "\n")
        return sha256_file(path)

    hashes: dict[str, str] = {}
    summary: dict[str, Any] = {}
    for b in TEMPORAL_BOARDS:
        tr, ca, te = train_by_b[b], calib_by_b[b], test_by_b[b]
        for p, data in [
            (dist_train / f"{b}.jsonl", tr),
            (sealed / "calib_inputs" / f"{b}.jsonl", [strip_truth_for_blind_input(r) for r in ca]),
            (sealed / "calib_truth" / f"{b}.jsonl", [extract_sealed_truth(r) for r in ca]),
            (sealed / "test_inputs" / f"{b}.jsonl", [strip_truth_for_blind_input(r) for r in te]),
            (sealed / "test_truth" / f"{b}.jsonl", [extract_sealed_truth(r) for r in te]),
        ]:
            hashes[str(p.relative_to(out_dir)).replace("\\", "/")] = _write_jsonl(p, data)

        summary[b] = {
            "train_count": len(tr),
            "calib_count": len(ca),
            "test_count": len(te),
            "train_dates": [tr[0]["as_of_date"], tr[-1]["as_of_date"]] if tr else [],
            "calib_dates": [ca[0]["as_of_date"], ca[-1]["as_of_date"]] if ca else [],
            "test_dates": [te[0]["as_of_date"], te[-1]["as_of_date"]] if te else [],
        }

    manifest = {
        "schema_version": "kurumi-temporal-v1",
        "generated_at_utc": dt.datetime.now(dt.timezone.utc).isoformat(),
        "horizon_days": horizon_days,
        "rebalance_stride": rebalance_stride,
        "locked_windows": {
            "train_cutoff": TRAIN_CUTOFF.isoformat(),
            "calib": [CALIB_START.isoformat(), CALIB_END.isoformat()],
            "test_start": TEST_START.isoformat(),
        },
        "risk_vol_edges_fitted_on_train": [round(e, 6) for e in risk_edges],
        "boards": summary,
        "sha256": hashes,
    }
    (sealed / "temporal_manifest.json").write_text(json.dumps(manifest, indent=2, ensure_ascii=False), encoding="utf-8")
    return manifest


def main() -> None:
    parser = argparse.ArgumentParser(description="Build & Seal Kurumi Temporal Boards (⑤ return, ⑥ risk, ⑦ asset_selection)")
    parser.add_argument("--panel", type=Path, help="Input market panel CSV or JSONL (date, asset_id, market, close/tri, ...)")
    parser.add_argument("--out-dir", type=Path, default=Path("benchmarks/data"), help="Output root directory")
    parser.add_argument("--horizon-days", type=int, default=5, help="Forward prediction horizon in trading days")
    parser.add_argument("--rebalance-stride", type=int, default=5, help="Trading-day stride between rebalance snapshots")
    parser.add_argument(
        "--demo-synthetic",
        action="store_true",
        help="Generate synthetic 3-year CN+US market panel to verify temporal boards end-to-end",
    )
    args = parser.parse_args()

    if args.demo_synthetic:
        panel_rows = generate_synthetic_market_panel()
    elif args.panel and args.panel.exists():
        panel_rows = load_market_panel(args.panel)
    else:
        raise SystemExit("Provide --panel <market_panel.csv|jsonl> or pass --demo-synthetic.")

    manifest = package_temporal_boards(
        panel_rows=panel_rows,
        out_dir=args.out_dir,
        horizon_days=args.horizon_days,
        rebalance_stride=args.rebalance_stride,
    )
    print(json.dumps(manifest, indent=2, ensure_ascii=False))


if __name__ == "__main__":
    main()
