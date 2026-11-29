# Kurumi M2-step4800 阶段性评测

模型来自第 4,800 次优化器更新，已处理 38,400 条训练原样本。两路评测使用原始 Karpo 基座与完整 step4800 LoRA、Readout。A100 正式训练的终点是 7,500 步，本次评测回执不授权释放实例。

## A 股固定测试集

校准与测试在运行，当前尚无可发布的 A 股结果。

## 外部决策任务

已完整评分 1 / 4 项。

| Benchmark | 指标 | M0 | M1 | M2-step4800 | Δ M2−M1 |
| --- | --- | ---: | ---: | ---: | ---: |
| BigData22 | accuracy | 0.54144 | 0.55978 | 0.46060 | -0.09918 |
| BigData22 | mcc | 0.04021 | 0.07250 | 0.03465 | -0.03785 |
| BigData22 | nll | 0.69255 | 0.68807 | 0.83373 | +0.14565 |

相对 M1，已评分的 1 个方向任务中，准确率有 0 项上升、1 项下降、0 项持平。
 [外部评测口径、完整指标和逐样本输出](external/report.md)

## 复核

[模型清单](model_manifest.json) · [两路执行身份](execution.json) · [结果 SHA-256](result_manifest.json) · [M0/M1 冻结基准](../ashare-return-v1/report.md) · [M2-step2500 已有结果](../m2-step2500/report.md)
