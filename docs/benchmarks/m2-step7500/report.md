# Kurumi 五模型评测对照

M2 正式训练完成 7,500 次更新，覆盖全部 60,000 条训练原样本。正式最佳模型按固定 3,000 条验证选定第 4,800 步。M2-step7500 独立加载训练归档中 `validation/update-007500` 的完整 LoRA 和 Readout，并沿用原始 Karpo 基座。 [权重和训练回执](gb10-received.json) · [固定 Hugging Face 归档](https://huggingface.co/sjyinzju/Kurumi-Research/tree/51c1a54593705af6515d25b98039db54cfde0c0e)

M2-step7500 已完成 4 / 4 项外部评测，A 股已发布 2,000 / 2,000 条校准和 0 / 6,000 条测试。表中空白位置等待相应评测落盘。

## A 股收益预测

总体为 6,000 条固定测试原样本及 17,971 个有效期限。概率质量以加权 NLL、Brier、RPS、J 和 ECE 衡量，越低越好。raw 使用单位温度，calibrated 的三个期限各自拟合温度。频率基线来自训练期。 [分期限与分行情 CSV](ashare-comparison.csv) · [可靠性分箱与全部指标](ashare-comparison.json)

| 模型 | 概率 | NLL | Brier | RPS | J | 七档准确率 | 方向准确率 | 七档 MCC | 方向 MCC | ECE |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| M0 | raw | 2.85849 | 1.04522 | 0.27822 | 3.52021 | 17.87% | 47.54% | 0.00012 | -0.01999 | 0.33096 |
| M0 | calibrated | 1.92756 | 0.85206 | 0.17457 | 2.44087 | 17.87% | 48.29% | 0.00012 | -0.02142 | 0.01127 |
| M1 | raw | 2.59495 | 1.00229 | 0.25772 | 3.22496 | 18.49% | 47.57% | -0.00135 | -0.01963 | 0.28477 |
| M1 | calibrated | 1.92134 | 0.85043 | 0.17493 | 2.43402 | 18.49% | 48.34% | -0.00135 | -0.01966 | 0.01370 |
| M2-step2500 | raw | 1.71446 | 0.80429 | 0.16861 | 2.20091 | 22.84% | 49.62% | 0.01488 | -0.00579 | 0.00587 |
| M2-step2500 | calibrated | 1.71210 | 0.80374 | 0.16854 | 2.19824 | 22.84% | 49.91% | 0.01488 | 0.00014 | 0.00434 |
| M2-step4800 | raw | 1.73244 | 0.80844 | 0.17141 | 2.22236 | 23.00% | 48.13% | 0.02031 | -0.02826 | 0.01959 |
| M2-step4800 | calibrated | 1.72664 | 0.80670 | 0.17067 | 2.21532 | 23.00% | 48.19% | 0.02031 | -0.02734 | 0.01333 |
| 训练期频率 | prior | 1.72571 | 0.80715 | 0.16927 | 2.21392 | 21.59% | 48.76% | 0.00369 | 0.00000 | 0.01328 |

| 模型 | 1 日温度 | 5 日温度 | 20 日温度 |
| --- | ---: | ---: | ---: |
| M0 | 16.598381 | 6.236438 | 17.509338 |
| M1 | 12.605059 | 3.798086 | 15.368634 |
| M2-step2500 | 1.139785 | 1.141513 | 1.403172 |
| M2-step4800 | 0.891722 | 1.018522 | 1.381575 |
| M2-step7500 | 1.086268 | 1.192628 | 1.718452 |

## 外部决策任务

BigData22、ACL18 和 AlphaFin 使用相同的原生方向评价。PI 两种策略共享同一批 90 个情境、2,070 道原始决策及行情。两种 PI 策略均保留风险门槛，官方 `pick>=0.5` 另外使用 0.5 选择概率门槛。 [全部指标和计数](external-comparison.csv) · [机器可读结果](external-comparison.json)

| Benchmark | 指标 | M0 | M1 | M2-step2500 | M2-step4800 | M2-step7500 |
| --- | --- | ---: | ---: | ---: | ---: | ---: |
| BigData22 | accuracy | 54.14% | 55.98% | 44.77% | 46.06% | 44.43% |
| BigData22 | mcc | 0.04021 | 0.07250 | 0.00000 | 0.03465 | -0.06039 |
| BigData22 | nll | 0.69255 | 0.68807 | 0.71369 | 0.83373 | 0.83109 |
| BigData22 | brier | 0.24943 | 0.24732 | 0.26018 | 0.30381 | 0.30561 |
| ACL18 | accuracy | 48.87% | 48.92% | 48.71% | 53.47% | 52.98% |
| ACL18 | mcc | -0.02564 | -0.02796 | 0.00000 | 0.07969 | 0.05922 |
| ACL18 | nll | 0.74083 | 0.72294 | 0.70539 | 0.72098 | 0.72107 |
| ACL18 | brier | 0.27005 | 0.26364 | 0.25606 | 0.26136 | 0.26087 |
| AlphaFin-Test | accuracy | 48.30% | 47.70% | 51.60% | 60.10% | 59.70% |
| AlphaFin-Test | mcc | -0.02131 | -0.03503 | 0.00000 | 0.20186 | 0.19145 |
| AlphaFin-Test | nll | 1.11055 | 1.03802 | 0.69703 | 0.67684 | 0.67336 |
| AlphaFin-Test | brier | 0.36686 | 0.35521 | 0.25163 | 0.23989 | 0.23723 |
| PI Trading Arena `pick>=0.5` | final_usd | 816.38000 | 836.02000 | 1000.00000 | 978.24000 | 1024.71000 |
| PI Trading Arena `pick>=0.5` | return_pct | -18.36000 | -16.40000 | 0.00000 | -2.18000 | 2.47000 |
| PI Trading Arena `pick>=0.5` | max_drawdown_pct | -20.88000 | -20.48000 | 0.00000 | -2.57000 | -4.05000 |
| PI Trading Arena `pick` | final_usd | 826.87000 | 871.37000 | 1068.55000 | 1084.49000 | 983.08000 |
| PI Trading Arena `pick` | return_pct | -17.31000 | -12.86000 | 6.86000 | 8.45000 | -1.69000 |
| PI Trading Arena `pick` | max_drawdown_pct | -21.20000 | -18.05000 | -8.97000 | -6.22000 | -9.03000 |

[PI 官方持仓](external/pi_round2_full/official_actions.csv) · [PI pick 持仓](external/pi_round2_full/pick_actions.csv) · [两条净值与策略核验](external/pi_round2_full/policies.json)

## 源结果与执行记录

- [M0/M1 原始 A 股评测](https://github.com/sjyinzju/Kurumi/blob/da7cd04c090768bd08dafab0a11070711402721d/docs/benchmarks/ashare-return-v1/report.md)
- [M2-step2500 原始全量评测](https://github.com/sjyinzju/Kurumi/blob/68ef1b913d56a3f4b52c4b96fc9c31ca959a94f4/docs/benchmarks/m2-step2500/report.md)
- [M2-step4800 原始全量评测](https://github.com/sjyinzju/Kurumi/blob/c34d1b09e9cf9f44e7413f5b23920f46f8b6150d/docs/benchmarks/m2-step4800/report.md)
- [M2-step7500 制品、覆盖及校验清单](result_manifest.json) · [执行包与作业身份](execution.json)

四项外评完成后，Slurm 原作业进入单卡 A 股续跑，并核对已保存的 2,894 条预测。 [批次连续性回执](single-card-continuation.json)

`pgx03` 被另一项作业占满 CPU 后，单卡续跑改用 `pgx04`。两卡固定原生探针的概率逐值相同，延续相同的原生 4,096-token 打包设置。 [节点与模型实测回执](ashare-node-equivalence.json)
