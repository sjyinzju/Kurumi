"""Score the selected final M2 ledger against the published A-share v1 forecasts."""

from __future__ import annotations

import argparse
import json
from pathlib import Path

import numpy as np
import pyarrow.parquet as pq
from scipy.special import log_softmax
from score_ashare_return_benchmark import (
    METRICS,
    VARIANTS,
    collect,
    fit_temperatures,
    metric_table,
    metrics_rows,
    paired_rows,
    save_csv,
    save_pairs,
    save_predictions,
    write_json,
)

from kurumi.cn_efficiency_data_v2 import CLASSES, file_sha
from kurumi.m2_final_ashare import MODEL_KEY, publish_score, verify_final_received
from kurumi.numeric_math import HORIZONS

PRIOR = ("train_frequency", "prior")


def probabilities(logits, temperatures):
    scale = np.array([temperatures[str(h)]["temperature"] for h in HORIZONS])
    return log_softmax(logits, axis=-1), log_softmax(logits / scale[None, :, None], axis=-1)


def old_forecasts(path, samples, targets, key, temperature, manifest):
    filename = f"predictions_{key}.parquet"
    if file_sha(path / filename) != manifest["files_sha256"][filename]:
        raise ValueError(f"Published forecast changed: {filename}")
    table = pq.read_table(path / filename)
    if (table["sample_id"].to_pylist() != [r["sample_id"] for r in samples for _ in HORIZONS]
            or table["horizon"].to_pylist() != list(HORIZONS) * len(samples)
            or table["valid"].to_pylist() != (targets >= 0).ravel().tolist()):
        raise ValueError(f"Published forecast rows differ from the frozen sample list: {key}")
    logits = table["logits"].combine_chunks().values.to_numpy().astype(np.float64).reshape(*targets.shape, 7)
    arrays = probabilities(logits, temperature)
    for name, lp in zip(VARIANTS, arrays, strict=True):
        stored = table[f"{name}_probabilities"].combine_chunks().values.to_numpy().reshape(lp.shape)
        if not np.allclose(np.exp(lp), stored, rtol=1e-12, atol=1e-15):
            raise ValueError(f"Published temperature or forecast probabilities changed: {key} / {name}")
    return arrays


def write_report(path, rows, pairs, temp, model, *, model_key, update):
    overall = [r for r in rows if r["group_type"] == "overall" and r["horizon"] == "all"]
    headline = [r for r in overall if r["model"] in (model_key, "train_frequency")]
    raw, cal, prior = headline
    delta = {baseline: next(row for row in records if row["group_type"] == "overall" and row["horizon"] == "all"
                            and row["method"] == "calibrated")
             for baseline, records in pairs.items()}
    key = "delta_" + model_key + "_minus_"
    m1 = delta["m1"]
    lo, hi = m1["j_month_bootstrap_95"]
    runtime = model["throughput"]
    fit = " / ".join(f"{temp[str(h)]['temperature']:.5f}" for h in HORIZONS)
    lines = [
        f"# M2-step{update}（训练终点） · A 股收益预测", "",
        "沿用公开的 Kurumi A-share Return Benchmark v1，同一 2,000 条校准样本与 6,000 条测试样本。"
        "测试共有 17,971 个有效期限。M0 和 M1 取自原发布的预测文件。"
        "M2 同样使用 V3 final 30 因子、完整 60 日行情和七档目标。", "",
        *metric_table(overall, set()), "",
        f"M2 的 1 / 5 / 20 日温度为 {fit}，只用本模型的校准集 logits 拟合。"
        f"总体 J 从原始 {raw['j']:.5f} 变为 {cal['j']:.5f}。"
        f"校准后 J 相对 M1 的差值为 {m1[key+'m1']['j']:+.5f}，按月配对 95% 区间为 [{lo:+.5f}, {hi:+.5f}]。"
        f"相对历史频率基线的总体 J 差值为 {cal['j'] - prior['j']:+.5f}。", "",
        "## 分期限", "",
        *metric_table([r for r in rows if r["group_type"] == "overall" and r["horizon"] != "all"], {"horizon"}), "",
        "## 分行情", "",
        *metric_table([r for r in rows if r["group_type"] == "market_state" and r["horizon"] == "all"], {"group"}), "",
        f"GB10 完整前向吞吐为 {runtime['tokens_per_second']:.2f} tokens/s，包含 {runtime['tokens']:,} 个有效 tokens。"
        "使用与单原样本参照通过 logits 和概率核对的执行配置。 [模型身份和性能](model.json)", "",
        f"[逐样本 logits 与概率](predictions_{model_key}.parquet) · [逐目标 M2–M1 配对](paired_samples.parquet) · "
        "[分期限 × 行情指标](metrics.csv) · [总体与分组配对](paired.json)", "",
    ]
    path.write_text("\n".join(lines), encoding="utf-8", newline="\n")


def run(history, ledger, output, completion, final):
    model_key = MODEL_KEY
    update = final["selected_update"]
    manifest = json.loads((history / "result_manifest.json").read_bytes())
    files = manifest["inputs"]
    for name in ("samples.parquet", "selection.json", "input_manifest.json", "temperatures.json", "metrics.json"):
        if file_sha(history / name) != manifest["files_sha256"][name]:
            raise ValueError(f"Published benchmark bytes changed: {name}")
    samples = pq.read_table(history / "samples.parquet").to_pylist()
    y = np.array([[r[label] if r[label] is not None else -1 for label in CLASSES] for r in samples])
    w = np.array([r["weight"] for r in samples])
    cal = np.array([r["split"] == "calibration" for r in samples])
    test = ~cal
    if (cal.sum(), test.sum(), (y[test] >= 0).sum()) != (2000, 6000, 17971):
        raise ValueError("Unexpected paired A-share denominators")
    native = json.loads((history / "input_manifest.json").read_bytes())["native"]
    logits, records, model, batches = collect(ledger, samples, files, model_key, native["effective_tokens"]["compact"])
    if model["model"]["model"].get("final") != final:
        raise ValueError("A-share ledger did not use the verified selected final M2 weights")
    fit = fit_temperatures(logits[cal], y[cal], w[cal])
    old_temperatures = json.loads((history / "temperatures.json").read_bytes())["models"]
    logp = {(key, method): value for key in ("m0", "m1") for method, value in
            zip(VARIANTS, old_forecasts(history, samples, y, key, old_temperatures[key], manifest), strict=True)}
    logp.update({(model_key, method): value for method, value in zip(VARIANTS, probabilities(logits, fit), strict=True)})
    # Use the original train-only frequency baseline for both comparison methods.
    counts = np.asarray(json.loads((history / "selection.json").read_bytes())["training_prior"]["counts"])
    freq = counts / counts.sum(axis=-1, keepdims=True)
    test_p = {key: value[test] for key, value in logp.items()}
    test_p[PRIOR] = np.broadcast_to(np.log(freq), (*y[test].shape, 7))

    selected = [r for r in samples if r["split"] == "test"]
    states = np.array([r["market_state"] or "unknown" for r in selected])
    months = np.array([r["local_trade_date"].isoformat()[:7] for r in selected])
    rows = list(metrics_rows(test_p, y[test], w[test], states))
    def metric_key(row):
        return tuple(row[k] for k in ("group_type", "group", "horizon", "model", "method"))

    old = {metric_key(r): r for r in json.loads((history / "metrics.json").read_bytes())["test"]}
    for row in rows:
        previous = old.get(metric_key(row))
        if previous and (row["targets"] != previous["targets"] or not np.allclose(
            [row[k] for k in METRICS], [previous[k] for k in METRICS], rtol=1e-12, atol=1e-13
        )):
            raise ValueError("Scoring the stored historical predictions no longer reproduces v1")
    pairs = {baseline: list(paired_rows(test_p, y[test], w[test], states, months, rows, models=(baseline, model_key),
                                       baseline_method="prior" if baseline == PRIOR[0] else None))
             for baseline in ("m0", "m1", PRIOR[0])}
    output.mkdir(parents=True, exist_ok=True)
    save_predictions(output / f"predictions_{model_key}.parquet", samples, logits, logp, records, model_key)
    save_pairs(output / "paired_samples.parquet", selected, y[test], test_p, models=("m1", model_key))
    write_json(output / "model.json", model)
    write_json(output / "temperatures.json", {"method": "weighted_calibration_nll", "models": {model_key: fit}})
    write_json(output / "metrics.json", {"inputs": files, "test": rows})
    write_json(output / "paired.json", {"models": pairs, "candidate": model_key, "bootstrap_draws": 2000})
    save_csv(output / "metrics.csv", rows, ("group_type", "group", "horizon", "model", "method",
                                           "originals", "targets", "weight_sum", *METRICS, "macro_class_ece"))
    save_csv(output / "throughput_batches.csv", batches, ("id", "stage", "job", "restart", "node", "originals", "tokens",
                                                         "forward_seconds", "seconds"))
    write_report(output / "report.md", rows, pairs, fit, model, model_key=model_key, update=update)
    publish_score(ledger, output, completion, final, files)
    print(f"Complete paired A-share evaluation saved at {output}", flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("history", "ledger", "output", "completion", "receive-receipt"):
        parser.add_argument(f"--{name}", type=Path, required=True)
    parser.add_argument("--source-pin", "--hf-commit", required=True)
    args = parser.parse_args()
    _, final = verify_final_received(args.receive_receipt, args.source_pin)
    run(args.history, args.ledger, args.output, args.completion, final)
