"""Score the original frozen 3,000-row validation cohort without running a model."""

from __future__ import annotations

import argparse
import hashlib
import json
from collections import Counter
from pathlib import Path

import numpy as np
import pyarrow as pa
import pyarrow.parquet as pq
from score_ashare_return_benchmark import (
    CLASS_DIRECTION,
    direction_probabilities,
    metric_table,
    metrics,
    write_json,
)

from kurumi.cn_efficiency_data_v2 import CLASSES, file_sha
from kurumi.cn_efficiency_metrics import paired_originals, probability_scores
from kurumi.m2_step2500 import CHECKPOINT, MANIFEST_SHA256, MODEL_KEY
from kurumi.numeric_math import HORIZONS

VALIDATION_SHA256 = "ca6520e5b4d3f599001e227390a5acfd759f4a189f0993bd16f8a257b503da5e"
SELECTION_SHA256 = "2fca991ee982ebdb252d59d72dca181a0c6b0bb9fd14403cd9e6604f9edc2e52"
FREQUENCY = "train_frequency"


def load_predictions(path, checkpoint, samples, targets, weights):
    with path.open(encoding="utf-8") as stream:
        rows = list(map(json.loads, stream))
    records = {row["sample_id"]: row for row in rows}
    if len(rows) != len(records) or records.keys() != {r["sample_id"] for r in samples}:
        raise ValueError(f"Predictions do not match the fixed validation IDs: {path}")
    rows = [records[r["sample_id"]] for r in samples]
    for record, anchor, expected, weight in zip(rows, samples, targets, weights, strict=True):
        active = expected >= 0
        predicted_labels = [label for label, ok in zip(record["labels"], active, strict=True) if ok]
        if (record["checkpoint"] != checkpoint or record["date"] != anchor["local_trade_date"].isoformat()
                or record["mask"] != active.tolist() or predicted_labels != expected[active].tolist()
                or record["weight"] != weight):
            raise ValueError(f"Validation target or snapshot mismatch at {anchor['sample_id']}")
    probabilities = np.asarray([row["probabilities"] for row in rows], dtype=np.float64)
    if (probabilities.shape != (*targets.shape, 7) or not np.isfinite(probabilities).all()
            or (probabilities <= 0).any() or not np.allclose(probabilities.sum(axis=-1), 1, rtol=0, atol=3e-7)):
        raise ValueError(f"Invalid stored seven-way distributions: {path}")
    return probabilities


def distribution(probability, targets, weights, horizon):
    valid = targets[:, horizon] >= 0
    y, p, w = targets[valid, horizon], probability[valid, horizon], weights[valid]
    direction = direction_probabilities(p)

    def shares(labels, size):
        return (np.bincount(labels, weights=w, minlength=size) / w.sum()).tolist()

    return {
        "horizon": HORIZONS[horizon], "effective_targets": int(valid.sum()),
        "target_class_share": shares(y, 7), "mean_class_probability": np.average(p, axis=0, weights=w).tolist(),
        "predicted_class_share": shares(p.argmax(-1), 7), "target_direction_share": shares(CLASS_DIRECTION[y], 3),
        "mean_direction_probability": np.average(direction, axis=0, weights=w).tolist(),
        "predicted_direction_share": shares(direction.argmax(-1), 3),
        "mean_top_probability": float(np.average(p.max(-1), weights=w)),
        "mean_entropy_nats": float(np.average(-(p * np.log(p)).sum(-1), weights=w)),
    }


def verify_reported(summary, measured):
    tolerances = dict(rtol=0, atol=5e-7)

    def compare(record, result):
        for a, b in (("ce", "nll"), ("brier", "brier"), ("rps", "rps"), ("accuracy", "accuracy_7")):
            if not np.isclose(record[a], result[b], **tolerances):
                raise ValueError(f"Stored validation {a} differs from the recomputed metric")

    if (summary["originals"] != measured[0]["originals"]
            or not np.isclose(summary["original_weighted_score"], measured[0]["j"], **tolerances)):
        raise ValueError("Recomputed validation J disagrees with the training receipt")
    compare(summary["original_weighted_metrics"], measured[0])
    for row, observed in zip(summary["by_horizon"], measured[1:], strict=True):
        if row["horizon"] != int(observed["horizon"]) or row["samples"] != observed["targets"]:
            raise ValueError("Stored validation horizon does not match the frozen masks")
        compare(row, observed)


def run(view, snapshot, prior_selection, output):
    if file_sha(view) != VALIDATION_SHA256 or file_sha(prior_selection) != SELECTION_SHA256:
        raise ValueError("Expected the fixed V3 3,000-row view and the benchmark v1 historical frequency counts")
    manifest = snapshot / "model/manifest.json"
    if file_sha(manifest) != MANIFEST_SHA256:
        raise ValueError("Wrong training stage manifest")
    frozen = json.loads(manifest.read_bytes())
    identity = hashlib.sha256(
        json.dumps(frozen["identity"], sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()
    samples = pq.read_table(view).to_pylist()
    y = np.array([[r[label] if r["horizon_mask"] & (1 << i) else -1 for i, label in enumerate(CLASSES)]
                  for r in samples])
    weights = np.array([r["weight"] for r in samples])
    if len(samples) != 3000 or (y >= 0).sum(axis=0).tolist() != [2998, 2898, 2515]:
        raise ValueError("Wrong fixed validation denominator")
    counts = np.array(json.loads(prior_selection.read_bytes())["training_prior"]["counts"])
    prior = counts / counts.sum(axis=-1, keepdims=True)
    all_probabilities = {FREQUENCY: np.broadcast_to(prior, (*y.shape, 7))}
    reported, sources, combined, distributions = {}, {}, [], {}
    for key, prefix, stage in (("m1", "m1", "m1-baseline"), (MODEL_KEY, "m2", CHECKPOINT)):
        pred = snapshot / f"validation/{prefix}-predictions.jsonl"
        report = snapshot / f"validation/{prefix}-metrics.json"
        reported[key] = json.loads(report.read_bytes())
        if reported[key]["checkpoint"] != stage or (
            key == MODEL_KEY and reported[key]["identity_sha256"] != identity
        ):
            raise ValueError("Unexpected saved training validation result")
        sources[key] = {"prediction_sha256": file_sha(pred), "metrics_sha256": file_sha(report)}
        all_probabilities[key] = load_predictions(pred, stage, samples, y, weights)
    objective = {}
    for key, probability in all_probabilities.items():
        logp = np.log(probability)
        objective[key] = probability_scores(logp, y)[..., -1]
        rows = [dict(model=key, method="prior" if key == FREQUENCY else "raw",
                     horizon="all" if i is None else str(HORIZONS[i]), **metrics(logp, y, weights, horizon=i))
                for i in (None, *range(len(HORIZONS)))]
        combined += rows
        distributions[key] = [distribution(probability, y, weights, i) for i in range(len(HORIZONS))]
        if key in reported:
            verify_reported(reported[key], rows)
    months = np.array([r["local_trade_date"].isoformat()[:7] for r in samples])
    pairs = {}
    for baseline in ("m1", FREQUENCY):
        pair = paired_originals(objective[MODEL_KEY], objective[baseline], y >= 0, months, weights)
        pairs[baseline] = {key: value for key, value in pair.items() if key != "passes_cpu_noninferiority"}

    output.mkdir(parents=True, exist_ok=True)
    write_json(output / "metrics.json", {
        "validation_view_sha256": file_sha(view), "historical_frequency_selection_sha256": file_sha(prior_selection),
        "model_manifest_sha256": MANIFEST_SHA256, "sources": sources,
        "months": dict(sorted(Counter(months.tolist()).items())), "train_frequency_counts": counts.tolist(),
        "direction_order": ["down", "flat", "up"], "metrics": combined, "distributions": distributions,
        "m2_minus_baseline_j": pairs,
    })
    packed = {"sample_id": [r["sample_id"] for r in samples], "local_trade_date": [r["local_trade_date"] for r in samples],
              "weight": weights, "labels": y.tolist(), "mask": (y >= 0).tolist()}
    packed.update({f"{model}_probabilities": prob.tolist() for model, prob in all_probabilities.items()})
    pq.write_table(pa.table(packed), output / "predictions.parquet", compression="zstd")
    prior_all, m1, m2 = [next(r for r in combined if r["model"] == key and r["horizon"] == "all")
                         for key in (FREQUENCY, "m1", MODEL_KEY)]
    delta_one = pairs[FREQUENCY]["objective_delta_by_horizon"]["1"]
    lo, hi = pairs[FREQUENCY]["original_weighted_month_bootstrap_95"]
    lines = [
        "# M2-step2500 固定验证集", "",
        "使用 M2 训练前就冻结的 2024 年上半年 3,000 条验证样本。历史频率来自 2015–2023 年 V3 训练候选。"
        "M1 和 step 2500 概率读取自正式运行的两次既有验证，逐条核对 ID、权重、标签和 mask 后重算。", "",
        *metric_table(combined, {"horizon"}), "",
        f"相对 M1 初始化，step 2500 的总体 J 从 {m1['j']:.5f} 降至 {m2['j']:.5f}，"
        f"七档准确率从 {m1['accuracy_7']:.2%} 升至 {m2['accuracy_7']:.2%}，"
        f"平均方向准确率从 {m1['direction_accuracy']:.2%} 降至 {m2['direction_accuracy']:.2%}。"
        f"方向 MCC 从 {m1['direction_mcc']:.4f} 升至 {m2['direction_mcc']:.4f}，"
        "显示方向分类与实际方向的关联增强。", "",
        f"相对历史频率，总体 J 高 {m2['j'] - prior_all['j']:.5f}，1 日 J 低 {abs(delta_one):.5f}。"
        f"总体 ΔJ 的 95% 按月重抽样区间为 [{lo:+.5f}, {hi:+.5f}]，覆盖零。"
        f"基线方向准确率为 {prior_all['direction_accuracy']:.2%}，三期限方向均预测下跌。"
        "这些结果来自用于训练过程评估的验证集。", "",
        "| 模型 | 期限 | 平均最大概率 | 平均熵 | 下跌 / 零 / 上涨预测份额 |",
        "| --- | ---: | ---: | ---: | --- |",
    ]
    for key, results in distributions.items():
        for row in results:
            share = " / ".join(f"{v:.2%}" for v in row["predicted_direction_share"])
            lines.append(f"| {key} | {row['horizon']} | {row['mean_top_probability']:.5f} | "
                         f"{row['mean_entropy_nats']:.5f} | {share} |")
    lines.extend(["", "各七档平均概率、实际分布、预测类别份额和配对 J 明细见 [指标](metrics.json)。"
                  " [逐样本概率](predictions.parquet)", ""])
    (output / "report.md").write_text("\n".join(lines), encoding="utf-8", newline="\n")
    print(f"Validation output {output} with {len(samples)} matched originals", flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("view", "snapshot", "prior-selection", "output"):
        parser.add_argument(f"--{name}", required=True, type=Path)
    args = parser.parse_args()
    run(args.view, args.snapshot, args.prior_selection, args.output)
