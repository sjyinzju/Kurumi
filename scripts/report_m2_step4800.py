"""Update the benchmark report as independent M2-step4800 results are verified."""

import argparse
import json
from pathlib import Path

from kurumi.m2_step4800 import MODEL_KEY, TRAINED_ORIGINALS, UPDATE
from report_m2_step2500 import DATASETS, external
from score_ashare_return_benchmark import metric_table


def read(path):
    return json.loads(path.read_bytes())


def is_overall(row):
    return row["group_type"] == "overall" and row["horizon"] == "all"


def ashare_report(output, lines):
    full = output / "ashare/metrics.json"
    priority = output / "ashare/priority.json"
    cal = output / "ashare/calibration_temperatures.json"
    if not full.is_file() and not priority.is_file():
        if cal.is_file():
            temperatures = read(cal)["temperatures"]
            fit = " / ".join(f"{temperatures[str(h)]['temperature']:.5f}" for h in (1, 5, 20))
            lines.extend([f"2,000 条校准样本已完成。1 / 5 / 20 日温度为 {fit}。"
                          " [温度与校准集身份](ashare/calibration_temperatures.json)", ""])
        else:
            lines.extend(["校准与测试在运行，当前尚无可发布的 A 股结果。", ""])
        return

    coverage = read(full if full.is_file() else priority)
    rows = [row for row in coverage["test"] if is_overall(row)]
    models = {(row["model"], row["method"]): row for row in rows}
    raw = models[MODEL_KEY, "raw"]
    fitted = models[MODEL_KEY, "calibrated"]
    m1 = models["m1", "calibrated"]
    prior = models["train_frequency", "prior"]
    lines.extend([f"已评分 {fitted['originals']:,} 条测试样本与 {fitted['targets']:,} 个有效期限。", ""])
    if not full.is_file():
        lines.extend(["本表使用预先冻结的 1,000 条优先测试样本计算。6,000 条测试的汇总仍在等待剩余推理。", ""])
    lines.extend(metric_table(rows, set()))
    lines.extend(["", f"M2 校准后 J 相对训练期频率基线为 {fitted['j'] - prior['j']:+.5f}，"
                  f"相对校准后 M1 为 {fitted['j'] - m1['j']:+.5f}。J 越低越好。",
                  f"相对校准后 M1，方向准确率变化 {100*(fitted['direction_accuracy'] - m1['direction_accuracy']):+.2f} 个百分点，"
                  f"方向 MCC 变化 {fitted['direction_mcc'] - m1['direction_mcc']:+.5f}。"
                  f"相对历史频率，方向准确率变化 {100*(fitted['direction_accuracy'] - prior['direction_accuracy']):+.2f} 个百分点，"
                  f"方向 MCC 变化 {fitted['direction_mcc'] - prior['direction_mcc']:+.5f}。",
                  f"温度校准使 M2 的 NLL / Brier / RPS 分别变化 {fitted['nll'] - raw['nll']:+.5f} / "
                  f"{fitted['brier'] - raw['brier']:+.5f} / {fitted['rps'] - raw['rps']:+.5f}。"
                  f"相对校准后 M1，三项分别变化 {fitted['nll'] - m1['nll']:+.5f} / "
                  f"{fitted['brier'] - m1['brier']:+.5f} / {fitted['rps'] - m1['rps']:+.5f}。", ""])
    if full.is_file():
        paired = read(output / "ashare/paired.json")["models"]["train_frequency"]
        row = next(row for row in paired if is_overall(row) and row["method"] == "calibrated")
        lo, hi = row["j_month_bootstrap_95"]
        lines.extend([f"相对历史频率的 ΔJ 按月配对 95% 区间为 [{lo:+.5f}, {hi:+.5f}]。"
                      " [分期限和分行情指标、吞吐及样本配对](ashare/report.md)", ""])
        merge = output / "ashare/supplemental_merge.json"
        if merge.is_file():
            side = read(merge)
            lines.extend([f"第二张 GB10 补跑 {side['added_originals']:,} 条预先切分的测试样本。"
                          "吞吐按各卡的有效 token 与批次耗时累计计算。 [原生批次合并回执](ashare/supplemental_merge.json)", ""])
    if priority.is_file():
        link = "[冻结的 1,000 条优先测试结果](ashare/priority.json)"
        if (output / "ashare/priority_predictions.jsonl.gz").is_file():
            link += " · [三模型同样本逐条预测](ashare/priority_predictions.jsonl.gz)"
        lines.extend([link, ""])


def external_report(output, lines):
    path = output / "external/comparison.json"
    result = read(path) if path.is_file() else {"completed_benchmarks": []}
    complete = result["completed_benchmarks"]
    lines.extend([f"已完整评分 {len(complete)} / 4 项。", ""])
    if not complete:
        return
    lines.extend(["| Benchmark | 指标 | M0 | M1 | M2-step4800 | Δ M2−M1 |",
                  "| --- | --- | ---: | ---: | ---: | ---: |"])
    for row in result["metrics"]:
        if row["metric"] in ("accuracy", "mcc", "nll", "final_usd", "max_drawdown_pct"):
            lines.append(f"| {row['benchmark']} | {row['metric']} | {row['m0']:.5f} | {row['m1']:.5f} | "
                         f"{row[MODEL_KEY]:.5f} | {row['m2_minus_m1']:+.5f} |")
    direction = [row for row in result["metrics"] if row["metric"] == "accuracy"]
    if direction:
        improved = sum(row["m2_minus_m1"] > 0 for row in direction)
        regressed = sum(row["m2_minus_m1"] < 0 for row in direction)
        lines.extend(["", f"相对 M1，已评分的 {len(direction)} 个方向任务中，准确率有 {improved} 项上升、"
                      f"{regressed} 项下降、{len(direction) - improved - regressed} 项持平。"])
    for row in result["predicted_up_counts"]:
        if row[MODEL_KEY] in (0, row["originals"]):
            lines.append(f"M2 在 {row['benchmark']} 的 {row['originals']:,} 个样本全部判为"
                         f"{'上涨' if row[MODEL_KEY] else '下跌'}。")
    if result["pi_policy"]:
        policy = result["pi_policy"]
        lines.append(f"PI 中 {policy['cash']} / {policy['scenarios']} 个情境为空仓，"
                     f"{policy['below_choice_threshold']} 个情境的选择概率低于 0.5。")
    lines.extend([" [外部评测口径、完整指标和逐样本输出](external/report.md)", ""])


def run(output, history, history_hashes):
    execution = read(output / "execution.json")
    if execution["update"] != UPDATE or execution["release_authorized"] is not False:
        raise ValueError("Expected the verified step 4800 evaluation-only execution")
    folder = output / "external"
    if any((folder / name / "metrics.json").is_file() for name in DATASETS):
        external(history, history_hashes, folder, model_key=MODEL_KEY, model_label="M2-step4800")
    lines = ["# Kurumi M2-step4800 阶段性评测", "",
             f"模型来自第 {UPDATE:,} 次优化器更新，已处理 {TRAINED_ORIGINALS:,} 条训练原样本。"
             "两路评测使用原始 Karpo 基座与完整 step4800 LoRA、Readout。"
             "A100 正式训练的终点是 7,500 步，本次评测回执不授权释放实例。", "",
             "## A 股固定测试集", ""]
    ashare_report(output, lines)
    lines.extend(["## 外部决策任务", ""])
    external_report(output, lines)
    lines.extend(["## 复核", "", "[模型清单](model_manifest.json) · [两路执行身份](execution.json) · "
                  "[结果 SHA-256](result_manifest.json) · [M0/M1 冻结基准](../ashare-return-v1/report.md) · "
                  "[M2-step2500 已有结果](../m2-step2500/report.md)", ""])
    (output / "report.md").write_text("\n".join(lines), encoding="utf-8", newline="\n")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("output", "history", "history-hashes"):
        parser.add_argument(f"--{name}", type=Path, required=True)
    args = parser.parse_args()
    run(args.output, args.history, args.history_hashes)
