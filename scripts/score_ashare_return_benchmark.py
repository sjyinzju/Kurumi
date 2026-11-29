"""Fit calibration-only temperatures and score complete paired A-share predictions."""

from __future__ import annotations

import argparse
import csv
import json
import sqlite3
from collections import Counter
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory

import numpy as np
import pyarrow as pa
import pyarrow.parquet as pq
from scipy.optimize import minimize_scalar
from scipy.special import log_softmax

from kurumi.cn_efficiency_data_v2 import CLASSES, file_sha
from kurumi.cn_efficiency_metrics import calibration, paired_originals, probability_scores
from kurumi.m2_selection import json_bytes
from kurumi.numeric_math import HORIZONS

MODELS = ("m0", "m1")
VARIANTS = ("raw", "calibrated")
PROPER_FIELDS = ("nll", "brier", "rps", "accuracy_7", "j")
METRICS = ("nll", "brier", "rps", "j", "accuracy_7", "direction_accuracy", "mcc", "direction_mcc", "ece")
DIRECTIONS = ("down", "flat", "up")
CLASS_DIRECTION = np.array([0, 0, 0, 1, 2, 2, 2])
TEMP_LIMITS = (0.01, 100.0)


def write_json(path, value):
    path.write_bytes(json_bytes(value))


def collect(directory, samples, inputs, key, total_tokens):
    path = directory / "predictions.sqlite"
    complete = json.loads((directory / "complete.json").read_bytes())
    identity = json.loads((directory / "model_identity.json").read_bytes())
    profile = json.loads((directory / "profile.json").read_bytes())
    if (file_sha(path) != complete["ledger_sha256"] or identity["inputs"] != inputs
            or identity["model_key"] != key or complete["stage"] != "complete"
            or complete["selected"] != len(samples) or complete["tokens"] != total_tokens
            or identity["execution"] != profile["chosen"]):
        raise ValueError(f"Incomplete or inconsistent model receipt for {key}")
    with closing(sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro&immutable=1", uri=True)) as db:
        if db.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
            raise ValueError(f"Damaged prediction ledger for {key}")
        if db.execute("PRAGMA foreign_key_check").fetchall():
            raise ValueError(f"Prediction ledger has unmatched batches for {key}")
        (identity_row,) = db.execute("SELECT data FROM identity").fetchone()
        if json.loads(identity_row) != profile["identity"]:
            raise ValueError(f"Execution profile differs from the ledger for {key}")
        db.row_factory = sqlite3.Row
        records = {r["sample_id"]: dict(r) for r in db.execute("""
            SELECT p.*, b.stage, b.job, b.restart, b.node
            FROM predictions p JOIN batches b ON p.batch=b.id
        """)}
        batches = [dict(row) for row in db.execute("SELECT * FROM batches ORDER BY id")]
    if records.keys() != {row["sample_id"] for row in samples}:
        raise ValueError(f"Prediction IDs disagree with the evaluation list for {key}")
    stage_counts = Counter(row["stage"] for row in records.values())
    if stage_counts != complete["counts"]:
        raise ValueError(f"Split or priority coverage differs from the completion receipt for {key}")
    if not all(
        records[s["sample_id"]]["stage"] == (
            s["split"] if s["split"] == "calibration" else f"test_{'priority' if s['priority'] else 'remaining'}"
        ) for s in samples
    ):
        raise ValueError(f"Predicted sample assigned to the wrong cohort for {key}")
    aligned = [records[row["sample_id"]] for row in samples]
    if sum(row["tokens"] for row in aligned) != total_tokens:
        raise ValueError(f"Prediction token count differs from the full native cache for {key}")
    logits = np.asarray([json.loads(r["logits"]) for r in aligned], dtype=np.float64)
    if logits.shape != (len(samples), len(HORIZONS), 7) or not np.isfinite(logits).all():
        raise ValueError(f"Invalid logits in the final ledger for {key}")
    return logits, aligned, {"model": identity, "throughput": complete, "profile": profile}, batches


def fit_temperatures(logits, targets, weights):
    receipt = {}
    for i, horizon in enumerate(HORIZONS):
        valid = targets[:, i] >= 0
        y, z, w = targets[valid, i], logits[valid, i], weights[valid]
        if not len(y):
            raise ValueError(f"No valid calibration labels for {horizon}")

        def loss(log_temperature):
            chosen = log_softmax(z / np.exp(log_temperature), axis=-1)[np.arange(len(y)), y]
            return float(np.average(-chosen, weights=w))

        bounds = tuple(np.log(TEMP_LIMITS))
        fit = minimize_scalar(loss, method="bounded", bounds=bounds, options={"xatol": 1e-10})
        if not fit.success or not np.isfinite(fit.fun):
            raise ValueError(f"Temperature optimization failed for {horizon}: {fit.message}")
        result = min((0.0, float(fit.x), *bounds), key=loss)
        receipt[str(horizon)] = {
            "temperature": float(np.exp(result)), "valid_calibration_targets": len(y),
            "nll_raw": loss(0.0), "nll_calibrated": loss(result), "at_bound": result in bounds,
        }
    return receipt


def direction_probabilities(prob):
    return np.stack((prob[..., :3].sum(-1), prob[..., 3], prob[..., 4:].sum(-1)), axis=-1)


def mcc(targets, predictions, weights, size):
    confusion = np.bincount(size * targets + predictions, weights=weights, minlength=size * size).reshape(size, size)
    truth, predicted = confusion.sum(axis=1), confusion.sum(axis=0)
    mass = confusion.sum()
    denom = max(0.0, (mass**2 - truth @ truth) * (mass**2 - predicted @ predicted)) ** 0.5
    return float((mass * np.trace(confusion) - truth @ predicted) / denom) if denom else 0.0


def metrics(log_prob, targets, weights, horizon=None):
    valid = targets >= 0
    if horizon is not None:
        valid[:, np.arange(len(HORIZONS)) != horizon] = False
    support = valid.sum(axis=1)
    # Across horizons, each original carries its full inverse-inclusion weight once.
    effective = np.broadcast_to((weights / np.maximum(1, support))[:, None], valid.shape)[valid]
    if not len(effective):
        return {"originals": 0, "targets": 0} | dict.fromkeys((*METRICS, "macro_class_ece"))
    prob, y = np.exp(log_prob[valid]), targets[valid]
    pred = prob.argmax(-1)
    direction = direction_probabilities(prob).argmax(-1)
    scores = probability_scores(log_prob, targets)[valid]
    reliability = calibration(prob, y, effective)
    return dict(
        originals=int(np.count_nonzero(support)), targets=len(y), weight_sum=float(effective.sum()),
        **dict(zip(PROPER_FIELDS, map(float, np.average(scores, weights=effective, axis=0)), strict=True)),
        direction_accuracy=float(np.average(direction == CLASS_DIRECTION[y], weights=effective)),
        mcc=mcc(y, pred, effective, 7), direction_mcc=mcc(CLASS_DIRECTION[y], direction, effective, 3),
        ece=reliability["top_ece"], macro_class_ece=reliability["macro_class_ece"],
        class_ece=reliability["class_ece"], top_reliability=reliability["top_reliability"],
        target_classes=np.bincount(y, minlength=7).tolist(),
    )


def group_keys(states):
    yield "overall", "all", np.ones(len(states), dtype=bool)
    for state in sorted(set(states)):
        yield "market_state", state, states == state


def metrics_rows(log_probs, targets, weights, states):
    for category, group, mask in group_keys(states):
        for horizon in (None, *range(len(HORIZONS))):
            bucket = "all" if horizon is None else str(HORIZONS[horizon])
            for (model, method), log_prob in log_probs.items():
                yield {"group_type": category, "group": group, "horizon": bucket, "model": model, "method": method,
                       **metrics(log_prob[mask], targets[mask], weights[mask], horizon)}


def paired_rows(log_probs, targets, weights, states, months, metric_rows, *, models=MODELS, baseline_method=None):
    baseline, candidate = models
    delta_name = f"delta_{candidate}_minus_{baseline}"
    index = {(r["group_type"], r["group"], r["horizon"], r["model"], r["method"]): r for r in metric_rows}
    for method in VARIANTS:
        control_method = baseline_method or method
        a = probability_scores(log_probs[baseline, control_method], targets)[..., -1]
        b = probability_scores(log_probs[candidate, method], targets)[..., -1]
        for category, group, mask in group_keys(states):
            for horizon in (None, *range(len(HORIZONS))):
                bucket = "all" if horizon is None else str(HORIZONS[horizon])
                r0 = index[category, group, bucket, baseline, control_method]
                r1 = index[category, group, bucket, candidate, method]
                if r0["targets"] != r1["targets"]:
                    raise ValueError("Paired models have different scoring denominators")
                record = {"group_type": category, "group": group, "horizon": bucket, "method": method,
                          "originals": r0["originals"], "targets": r0["targets"]}
                if r0["targets"]:
                    k = mask.copy()
                    valid = targets >= 0
                    if horizon is not None:
                        k &= valid[:, horizon]
                        valid[:, np.arange(len(HORIZONS)) != horizon] = False
                    paired = paired_originals(b[k], a[k], valid[k], months[k], weights[k], draws=2000, seed=17)
                    delta = {key: r1[key] - r0[key] for key in METRICS}
                    if not np.isclose(paired["original_weighted_objective_delta"], delta["j"]):
                        raise ValueError("Matched pair objective disagrees with aggregate J")
                    record.update({delta_name: delta,
                                   "j_month_bootstrap_95": paired["original_weighted_month_bootstrap_95"],
                                   "months": paired["months"]})
                yield record


def save_csv(path, rows, fields):
    with path.open("w", encoding="utf-8", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=fields, extrasaction="ignore", lineterminator="\n")
        writer.writeheader()
        writer.writerows(rows)


def save_predictions(path, samples, logits, log_probs, records, key):
    n = len(samples)
    out = {
        "sample_id": pa.array([r["sample_id"] for r in samples for _ in HORIZONS]),
        "split": pa.array([r["split"] for r in samples for _ in HORIZONS]),
        "horizon": pa.array(HORIZONS * n, type=pa.int16()),
        "valid": pa.array([r[label] is not None for r in samples for label in CLASSES]),
        "effective_tokens": pa.array([r["tokens"] for r in records for _ in HORIZONS], type=pa.int16()),
        "job_id": pa.array([r["job"] for r in records for _ in HORIZONS]),
        "restart": pa.array([r["restart"] for r in records for _ in HORIZONS], type=pa.int16()),
        "node": pa.array([r["node"] for r in records for _ in HORIZONS]),
        "logits": pa.FixedSizeListArray.from_arrays(pa.array(logits.reshape(-1), type=pa.float32()), 7),
    }
    for method in VARIANTS:
        p = np.exp(log_probs[(key, method)]).reshape(n * len(HORIZONS), 7)
        direction = direction_probabilities(p)
        out[f"{method}_probabilities"] = pa.FixedSizeListArray.from_arrays(pa.array(p.reshape(-1)), 7)
        out[f"{method}_direction_probabilities"] = pa.FixedSizeListArray.from_arrays(
            pa.array(direction.reshape(-1)), len(DIRECTIONS)
        )
    pq.write_table(pa.table(out), path, compression="zstd")


def save_pairs(path, samples, targets, log_probs, *, models=MODELS):
    valid = targets >= 0
    rows, horizons = np.nonzero(valid)
    out = {
        "sample_id": [samples[i]["sample_id"] for i in rows],
        "horizon": pa.array([HORIZONS[i] for i in horizons], type=pa.int16()),
        "target_class": pa.array(targets[valid], type=pa.int8()),
    }
    for method in VARIANTS:
        a, b = (probability_scores(log_probs[(key, method)], targets)[valid] for key in models)
        for i, metric in enumerate(PROPER_FIELDS):
            out[f"{method}_delta_{metric}"] = (b - a)[:, i]
        for key in models:
            prob = np.exp(log_probs[(key, method)][valid])
            out[f"{key}_{method}_class"] = prob.argmax(-1).astype(np.int8)
            out[f"{key}_{method}_direction"] = direction_probabilities(prob).argmax(-1).astype(np.int8)
    pq.write_table(pa.table(out), path, compression="zstd")


def metric_table(rows, dimensions):
    keys = ("group", "horizon", "model", "method", "targets", *METRICS)
    headings = {"group": "行情", "horizon": "期限", "model": "模型", "method": "概率",
                "targets": "有效目标", "nll": "NLL", "brier": "Brier", "rps": "RPS", "j": "J",
                "accuracy_7": "七档准确率", "direction_accuracy": "方向准确率", "mcc": "MCC",
                "direction_mcc": "方向 MCC", "ece": "ECE"}
    keys = [k for k in keys if k not in ("group", "horizon") or k in dimensions]

    def cell(value):
        if isinstance(value, float):
            return f"{value:.5f}"
        return "—" if value is None else str(value)

    return [
        "| " + " | ".join(headings[k] for k in keys) + " |",
        "| " + " | ".join("---" for _ in keys) + " |",
        *["| " + " | ".join(cell(r[k]) for k in keys) + " |" for r in rows],
    ]


def report(path, selection, model_results, temperatures, rows, pairs):
    splits = selection["splits"]
    lines = [
        "# Kurumi A-share Return Benchmark v1", "",
        "M0 使用原始 Karpo-decision-31B，M1 加载冻结的 epoch 1 LoRA 与 Readout。"
        "两个模型读取同一份 V3 final 缓存，沿用 30 项因子、完整 60 日行情、七档标签和逐期限有效性 mask。", "",
        "| 分区 | 原样本 | 预测起点 | 最晚有效目标 | 交易日 | 有效 1 / 5 / 20 日 |",
        "| --- | ---: | --- | --- | ---: | --- |",
    ]
    for key, name in (("calibration", "校准"), ("test", "测试")):
        s = splits[key]
        counts = " / ".join(str(s["valid_by_horizon"][str(h)]) for h in HORIZONS)
        lines.append(f"| {name} | {s['selected']:,} | {s['first_anchor']} 至 {s['last_anchor']} | "
                     f"{s['last_effective_target']} | {s['sessions']} | {counts} |")
    lines += [
        "", "固定抽样按月与冻结金融状态分层，覆盖所有非空层。"
        "使用逆入选概率加权。训练期类别频率来自 2015–2023 年全量合格训练候选及有效目标。"
        "基座历史预训练与留出行情的潜在重叠未核实。", "",
        "## 测试集总体", "",
        *metric_table([r for r in rows if r["group_type"] == "overall" and r["horizon"] == "all"], set()), "",
        "## 测试集分期限", "",
        *metric_table([r for r in rows if r["group_type"] == "overall" and r["horizon"] != "all"], {"horizon"}), "",
        "## 测试集分行情", "",
        *metric_table([r for r in rows if r["group_type"] == "market_state" and r["horizon"] == "all"], {"group"}), "",
        "分行情 × 分期限完整结果及可靠性分箱见 [指标明细](metrics.json)。", "",
        "## 温度校准与配对", "",
        "| 模型 | 1 日 T | 5 日 T | 20 日 T |",
        "| --- | ---: | ---: | ---: |",
    ]
    for key in MODELS:
        values = " | ".join(f"{temperatures[key][str(h)]['temperature']:.6f}" for h in HORIZONS)
        lines.append(f"| {key.upper()} | {values} |")
    lines += ["", "| 概率 | M1 − M0 ΔJ | 按月配对 95% 区间 |",
              "| --- | ---: | --- |"]
    for row in pairs:
        if row["group_type"] == "overall" and row["horizon"] == "all":
            interval = row["j_month_bootstrap_95"]
            bounds = f"[{interval[0]:+.5f}, {interval[1]:+.5f}]" if interval else "—"
            lines.append(f"| {row['method']} | {row['delta_m1_minus_m0']['j']:+.5f} | {bounds} |")
    lines += [
        "", "温度只用校准集有效标签拟合，以逐期限加权 NLL 最小化。原始概率是 T=1 的 softmax。"
        "方向由下跌三档、精确零档、上涨三档的合计概率取最大值。"
        "ECE 使用 10 个等宽 top-label 置信度分箱。MCC 使用七档标签，另列三档方向 MCC。"
        "总体指标中，每个原样本的权重在其有效期限间等分。J 等于 NLL 加 0.5 倍 Brier 和 0.5 倍 RPS。"
        "RPS 除以六个有序阈值。配对区间按月份重抽样 2,000 次，单月组只报告点估计。"
        " [温度明细](temperatures.json) · [配对明细](paired.json)", "",
        "## GB10 实测", "",
        "| 模型 | 注意力路径 | pack token 上限 | 实际 tokens | tokens/s | 原样本/s |",
        "| --- | --- | ---: | ---: | ---: | ---: |",
    ]
    for key in MODELS:
        result = model_results[key]
        c, p = result["profile"]["chosen"], result["throughput"]
        lines.append(f"| {key.upper()} | {c['attention']} | {c['pack_tokens']} | {p['tokens']:,} | "
                     f"{p['tokens_per_second']:.2f} | {p['originals_per_second']:.4f} |")
    lines += [
        "", "吞吐按原生缓存解码到同步读回 Readout 输出的批次时间统计，模型加载、调优、断点和排队另计。"
        "同一模型在校准和测试使用同一执行配置。 [模型身份和吞吐](models.json)", "",
        "## 可复核制品", "",
        "- [固定选样、mask 和真实收益](samples.parquet) · [选样配额及训练先验](selection.json) · "
        "[原生编码清单](input_manifest.json)",
        "- [M0 逐期限预测](predictions_m0.parquet) · [M1 逐期限预测](predictions_m1.parquet) · "
        "[逐目标测试配对](paired_samples.parquet)",
        "- [指标 CSV](metrics.csv) · [全部制品摘要](result_manifest.json)", "",
    ]
    path.write_text("\n".join(lines), encoding="utf-8", newline="\n")


def run(inputs, ledgers, output):
    selection_path = inputs / "selection.json"
    selection = json.loads(selection_path.read_bytes())
    native = json.loads((inputs / "input_manifest.json").read_bytes())
    files = {"selection.json": native["selection_sha256"], "samples.parquet": selection["files_sha256"]["samples.parquet"],
             "native.sqlite": native["native_cache_sha256"]}
    for name in ("selection.json", "samples.parquet"):
        if file_sha(inputs / name) != files[name]:
            raise ValueError(f"Changed scoring input: {name}")
    source = pq.read_table(inputs / "samples.parquet")
    samples = source.to_pylist()
    if Counter(r["split"] for r in samples) != {"calibration": 2000, "test": 6000}:
        raise ValueError("Official scoring requires both full cohorts")
    targets = np.array([[r[c] if r[c] is not None else -1 for c in CLASSES] for r in samples])
    masks = (targets >= 0) @ (1 << np.arange(len(HORIZONS)))
    if not np.array_equal(masks, [r["horizon_mask"] for r in samples]) or not (masks > 0).all():
        raise ValueError("Invalid evaluation mask")
    weights = np.array([r["weight"] for r in samples], dtype=np.float64)
    is_cal = np.array([r["split"] == "calibration" for r in samples])
    is_test = ~is_cal
    counts = np.array(selection["training_prior"]["counts"], dtype=np.int64)
    prior = counts / counts.sum(axis=1, keepdims=True)
    temps, model_results, batches, log_probs, predictions = {}, {}, {}, {}, {}
    for key in MODELS:
        logits, records, model_results[key], batches[key] = collect(
            ledgers / key, samples, files, key, native["native"]["effective_tokens"]["compact"]
        )
        temps[key] = fit_temperatures(logits[is_cal], targets[is_cal], weights[is_cal])
        temperature = np.asarray([temps[key][str(h)]["temperature"] for h in HORIZONS])
        log_probs[key, "raw"] = log_softmax(logits, axis=-1)
        log_probs[key, "calibrated"] = log_softmax(logits / temperature[None, :, None], axis=-1)
        predictions[key] = (logits, records)
    test_y, test_w = targets[is_test], weights[is_test]
    test_samples = [r for r in samples if r["split"] == "test"]
    states = np.array([r["market_state"] or "unknown" for r in test_samples])
    months = np.array([r["local_trade_date"].isoformat()[:7] for r in test_samples])
    test_probs = {key: lp[is_test] for key, lp in log_probs.items()}
    test_probs["train_frequency", "prior"] = np.broadcast_to(np.log(prior), (*test_y.shape, 7))
    rows = list(metrics_rows(test_probs, test_y, test_w, states))
    pairs = list(paired_rows(test_probs, test_y, test_w, states, months, rows))
    output = output.resolve()
    if output.exists():
        raise FileExistsError(output)
    output.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(prefix=".ashare-results-", dir=output.parent) as temp:
        folder = Path(temp) / "score"
        folder.mkdir()
        for name in ("selection.json", "input_manifest.json", "samples.parquet"):
            (folder / name).write_bytes((inputs / name).read_bytes())
        for key in MODELS:
            logits, records = predictions[key]
            save_predictions(folder / f"predictions_{key}.parquet", samples, logits, log_probs, records, key)
        save_pairs(folder / "paired_samples.parquet", test_samples, test_y, test_probs)
        write_json(folder / "temperatures.json", {"fitting_split": "calibration", "limits": TEMP_LIMITS, "models": temps})
        write_json(folder / "models.json", model_results)
        write_json(folder / "metrics.json", {
            "horizons": HORIZONS, "direction_order": DIRECTIONS, "raw_temperature": 1,
            "mcc_zero_denominator": 0, "ece_bins": 10, "train_frequency_probabilities": prior.tolist(), "test": rows,
        })
        write_json(folder / "paired.json", {"comparison": "m1_minus_m0", "bootstrap_draws": 2000,
                                           "bootstrap_seed": 17, "test": pairs})
        save_csv(folder / "metrics.csv", rows, ("group_type", "group", "horizon", "model", "method",
                                               "originals", "targets", "weight_sum", *METRICS, "macro_class_ece"))
        work = (dict(model=model, **batch) for model, values in batches.items() for batch in values)
        save_csv(folder / "throughput_batches.csv", work, ("model", "id", "stage", "job", "restart", "node",
                                                           "originals", "tokens", "forward_seconds", "seconds"))
        report(folder / "report.md", selection, model_results, temps, rows, pairs)
        write_json(folder / "result_manifest.json", {"schema": selection["schema"], "inputs": files, "source": selection["source"],
                   "files_sha256": {p.name: file_sha(p) for p in sorted(folder.iterdir())}})
        folder.rename(output)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("inputs", "ledgers", "output"):
        parser.add_argument(f"--{name}", type=Path, required=True)
    args = parser.parse_args()
    run(args.inputs, args.ledgers, args.output)
    print(args.output.resolve())


if __name__ == "__main__":
    main()
