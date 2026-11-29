"""Report completed interim evaluations using the already-published M0 and M1 outputs."""

from __future__ import annotations

import argparse
import csv
import json
from pathlib import Path

from score_ashare_return_benchmark import metric_table, save_csv, write_json

from kurumi.cn_efficiency_data_v2 import file_sha
from kurumi.m2_step2500 import MODEL_KEY, TRAINED_ORIGINALS, UPDATE

DATASETS = {
    "finben_bigdata": ("BigData22", 1472),
    "finben_acl": ("ACL18", 3720),
    "alphafin_test": ("AlphaFin-Test", 1000),
    "pi_round2_full": ("PI Trading Arena", 90),
}


def read(path):
    return json.loads(path.read_bytes())


def external(history, history_hashes, output, *, model_key=MODEL_KEY, model_label="M2-step2500"):
    locked = read(history_hashes)
    metrics, direction_counts, pi_policy = [], [], {}
    for key, (benchmark, count) in DATASETS.items():
        path = output / key / "metrics.json"
        if not path.exists():
            continue
        m2 = read(path)
        if m2["success"] != count or m2["expected"] != count or m2["failed"]:
            raise ValueError(f"Incomplete M2 result at {key}")
        compared = ("final_usd", "return_pct", "max_drawdown_pct", "switches", "steps_in_cash") if (
            key == "pi_round2_full"
        ) else ("accuracy", "mcc", "nll", "brier")
        roles = {model_key: m2}
        for model in ("m0", "m1"):
            old = history / model / key / "metrics.json"
            if file_sha(old) != locked[f"karpo-{model}"]["datasets"][key]:
                raise ValueError(f"Published {model} score changed at {key}")
            entry = read(old)
            if entry["expected"] != count or entry["success"] != count or entry["scoring"] != m2["scoring"]:
                raise ValueError(f"Historical scorer or coverage differs at {key}")
            roles[model] = entry
        if key == "pi_round2_full" and any(row["questions"] != 2070 for row in roles.values()):
            raise ValueError("PI requires every original question for all three models")
        if key == "pi_round2_full":
            with (output / key / "official_actions.csv").open(encoding="utf-8", newline="") as stream:
                actions = list(csv.DictReader(stream))
            cash = sum(row["target_position"] == "cash" for row in actions)
            if len(actions) != count or cash != m2["steps_in_cash"]:
                raise ValueError("PI official action log does not match the policy result")
            probability = [float(row["choice_probability"]) for row in actions]
            pi_policy = {
                "scenarios": count, "cash": cash, "positions_changed": m2["switches"],
                "max_choice_probability": max(probability), "below_choice_threshold": sum(p < 0.5 for p in probability),
                "below_regime_threshold": sum(float(row["regime_score"]) < 0.5 for row in actions),
            }
        if key != "pi_round2_full":
            actual = m2["tp"] + m2["fn"]
            up = {name: row["tp"] + row["fp"] for name, row in roles.items()}
            if any(row["tp"] + row["fn"] != actual for row in roles.values()):
                raise ValueError(f"External direction labels differ at {key}")
            direction_counts.append({"benchmark": benchmark, "originals": count, "actual_up": actual, **up})
        for metric in compared:
            values = {name: row[metric] for name, row in roles.items()}
            metrics.append({"benchmark_id": key, "benchmark": benchmark, "originals": count, "metric": metric,
                            **values, "m2_minus_m1": m2[metric] - roles["m1"][metric]})
    completed = [key for key in DATASETS if any(row["benchmark_id"] == key for row in metrics)]
    write_json(output / "comparison.json", {"scope": model_label.lower(), "completed_benchmarks": completed,
                                           "metrics": metrics, "predicted_up_counts": direction_counts,
                                           "pi_policy": pi_policy})
    save_csv(output / "comparison.csv", metrics, ("benchmark_id", "benchmark", "originals",
                                                  "metric", "m0", "m1", model_key, "m2_minus_m1"))
    lines = [
        f"# {model_label} · 外部评测", "",
        f"已完整评分 {len(completed)} / 4 项。在各数据达到完整覆盖后立即写入指标。"
        "M0 与 M1 的数字来自原发布结果。三模型使用相同的样本、原生决策接口和评价口径。", "",
        f"| Benchmark | 样本 | 指标 | M0 | M1 | {model_label} | Δ M2−M1 |",
        "| --- | ---: | --- | ---: | ---: | ---: | ---: |",
    ]
    for row in metrics:
        lines.append(
            f"| {row['benchmark']} | {row['originals']} | {row['metric']} | {row['m0']:.5f} | {row['m1']:.5f} | "
            f"{row[model_key]:.5f} | {row['m2_minus_m1']:+.5f} |"
        )
    if direction_counts:
        lines += ["", "| Benchmark | 实际上涨 | M0 预测上涨 | M1 预测上涨 | M2 预测上涨 |",
                  "| --- | ---: | ---: | ---: | ---: |"]
        for row in direction_counts:
            n = row["originals"]
            lines.append(f"| {row['benchmark']} | {row['actual_up']}/{n} | {row['m0']}/{n} | "
                         f"{row['m1']}/{n} | {row[model_key]}/{n} |")
    if pi_policy:
        lines.extend(["", f"M2 在 {pi_policy['cash']} / {pi_policy['scenarios']} 个 PI 情境为空仓，"
                      f"选择概率最高 {pi_policy['max_choice_probability']:.5f}，"
                      f"{pi_policy['below_choice_threshold']} 个情境低于 0.5 选择门槛。"
                      " [官方策略逐情境仓位与概率](pi_round2_full/official_actions.csv)"])
    lines.extend(["", "PI 使用官方 Round 2/full 固定策略和相同行情回放 90 个情境及 2,070 道决策。"
                  "外部题目按基座原生温度输出。 [指标与完成状态](comparison.json)", ""])
    (output / "report.md").write_text("\n".join(lines), encoding="utf-8", newline="\n")
    return completed


def overall(output):
    ashare = output / "ashare"
    validation = output / "validation"
    external_result = read(output / "external/comparison.json")
    if external_result["completed_benchmarks"] != list(DATASETS):
        raise ValueError("The overall report requires full external and A-share coverage")
    rows = [r for r in read(ashare / "metrics.json")["test"] if r["group_type"] == "overall" and r["horizon"] == "all"]
    validation_data = read(validation / "metrics.json")
    vr = {r["model"]: r for r in validation_data["metrics"] if r["horizon"] == "all"}
    validation_distribution = validation_data["distributions"][MODEL_KEY]
    up_shares = " / ".join(f"{r['predicted_direction_share'][2]:.0%}" for r in validation_distribution)
    down_actual = " / ".join(f"{r['target_direction_share'][0]:.0%}" for r in validation_distribution)
    paired = read(ashare / "paired.json")["models"]
    delta = {k: next(r for r in v if r["group_type"] == "overall" and r["horizon"] == "all"
                    and r["method"] == "calibrated") for k, v in paired.items()}
    metric_delta = {k: v[f"delta_{MODEL_KEY}_minus_{k}"] for k, v in delta.items()}
    eval_runtime = read(ashare / "model.json")
    ext_runtime = read(output / "external/run_manifest.json")
    if not (eval_runtime["model"]["model"]["interim"]["update"] == UPDATE
            and ext_runtime["identity"]["model"]["verified_receive"]["update"] == UPDATE):
        raise ValueError("The lanes evaluated different checkpoints")
    lines = [
        "# Kurumi M2-step2500 阶段性评测", "",
        f"本次冻结快照来自第 {UPDATE:,} 次正式优化器更新，已见 {TRAINED_ORIGINALS:,} 条训练原样本。"
        "独立 GB10 作业使用相同的原始 Karpo 基座和该快照的完整 LoRA 与 Readout。"
        "A100 上的正式训练继续运行。", "",
        "## A 股固定测试集", "",
        *metric_table(rows, set()), "",
    ]
    prior = metric_delta["train_frequency"]
    lo, hi = delta["train_frequency"]["j_month_bootstrap_95"]
    prior_text = ("低于" if prior["j"] < 0 else "高于") if prior["j"] else "等于"
    lines += [
        f"M2 校准后的总体 J {prior_text}历史类别频率基线，ΔJ 为 {prior['j']:+.5f}，"
        f"按月配对 95% 区间为 [{lo:+.5f}, {hi:+.5f}]。"
        f"相对校准后 M1，ΔJ 为 {metric_delta['m1']['j']:+.5f}。", "",
        f"相对 M1，校准后方向准确率变化 {100*metric_delta['m1']['direction_accuracy']:+.2f} 个百分点，"
        f"方向 MCC 变化 {metric_delta['m1']['direction_mcc']:+.5f}。"
        f"相对频率基线，方向准确率变化 {100*prior['direction_accuracy']:+.2f} 个百分点，"
        f"方向 MCC 变化 {prior['direction_mcc']:+.5f}。"
        "方向预测由下跌三档、零档和上涨三档的合计概率取最大值。"
        " [分期限、行情及配对结果](ashare/report.md)", "",
        "## 固定验证集", "",
        f"CPU 重算 3,000 条验证样本。M2 的总体 J 为 {vr[MODEL_KEY]['j']:.5f}，"
        f"M1 初始化为 {vr['m1']['j']:.5f}，历史频率为 {vr['train_frequency']['j']:.5f}。"
        "方向 MCC 上升，方向准确率下降。"
        f"M2 在 1 / 5 / 20 日把 {up_shares} 的有效样本判为上涨，实际下跌份额为 {down_actual}。"
        " [分期限损失、MCC 与概率分布](validation/report.md)", "",
        "## 外部决策任务", "",
        "| Benchmark | 指标 | M0 | M1 | M2-step2500 | Δ M2−M1 |",
        "| --- | --- | ---: | ---: | ---: | ---: |",
    ]
    for row in external_result["metrics"]:
        if row["metric"] in ("accuracy", "mcc", "nll", "final_usd", "max_drawdown_pct"):
            lines.append(f"| {row['benchmark']} | {row['metric']} | {row['m0']:.5f} | {row['m1']:.5f} | "
                         f"{row[MODEL_KEY]:.5f} | {row['m2_minus_m1']:+.5f} |")
    direction = [r for r in external_result["metrics"] if r["metric"] == "accuracy"]
    up = sum(r["m2_minus_m1"] > 0 for r in direction)
    down = sum(r["m2_minus_m1"] < 0 for r in direction)
    pi = next(r for r in external_result["metrics"] if r["metric"] == "final_usd")
    pi_policy = external_result["pi_policy"]
    uniform = [r for r in external_result["predicted_up_counts"] if r[MODEL_KEY] in (0, r["originals"])]
    concentration = "".join(f"M2 在 {r['benchmark']} 全部判为{'上涨' if r[MODEL_KEY] else '下跌'}。" for r in uniform)
    lines += [
        "", f"相对 M1，三个外部方向任务的准确率有 {up} 项上升、{down} 项下降。"
        + concentration
        + f"PI 在同一策略下期末净值变化 {pi['m2_minus_m1']:+.2f} 美元。"
        f"M2 的期末净值为 {pi[MODEL_KEY]:,.2f} 美元，{pi_policy['cash']} / {pi_policy['scenarios']} 步为空仓。"
        "这些结果描述专项训练后在该组外部任务上的表现。"
        " [完整外部指标与逐样本结果](external/report.md)", "",
        "## 复核", "",
        "温度由各自模型的校准集独立拟合。概率质量指标按原始样本和有效期限权重汇总。"
        "公开结果记录了逐样本输出、指标、模型摘要及执行清单。"
        " [制品摘要](result_manifest.json)", "",
    ]
    (output / "report.md").write_text("\n".join(lines), encoding="utf-8", newline="\n")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("stage", choices=("external", "overall"))
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--history", type=Path)
    parser.add_argument("--history-hashes", type=Path)
    args = parser.parse_args()
    if args.stage == "external":
        if args.history is None or args.history_hashes is None:
            parser.error("External scores require immutable M0/M1 scores and their published manifest")
        print(external(args.history, args.history_hashes, args.output))
    else:
        overall(args.output)
