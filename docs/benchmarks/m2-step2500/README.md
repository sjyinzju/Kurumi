# Kurumi M2-step2500 阶段性评测

快照为正式训练 `m2-a1004-20261128T073527Z` 的 `update-002500`。每次全局更新使用 8 条原样本，快照对应 20,000 条训练原样本。迁移源为 A100 验证完成后发布的独立目录。把该快照的完整 LoRA 和 FP32 Readout 加载到原始 `MachinePulseAI/karpo-decision-31B`，在两张 GB10 上只做前向。接收清单和探针均绑定 step 2500；该入口只用于这一次阶段性评测。来源、基座及权重摘要见 [模型清单](model_manifest.json)。

## 固定 A 股评测

直接复用 [M0/M1 A 股 benchmark v1](../ashare-return-v1/report.md) 的样本清单、原生 SQLite、V3 final 完整 60 日行情、30 因子、七档目标和有效期限 mask。只用 2,000 条校准样本的 M2 logits 拟合 1 / 5 / 20 日温度。全量测试使用 6,000 条固定样本，报告原始及校准分组指标和按月配对差值。历史频率来自训练期候选，原 M0/M1 logits 和温度由已发布制品重读。 [测试集结果](ashare/report.md)

## 外部评测

BigData22 1,472 条，ACL18 3,720 条，AlphaFin-Test 1,000 条，PI Trading Arena Round 2/full 90 个情境及 2,070 道判断。来源锁、原生解码温度、标签和 PI 策略使用 M0/M1 归档中的同版本文件。每项完成后独立保存指标、完整原生响应和评分制品。 [外部评测协议](../../benchmark_contract_v1.md) · [三阶段对照](external/report.md)

## 固定验证集

CPU 从正式训练已保存的起始 M1 和 step 2500 验证概率重算固定 3,000 条样本，与 2015–2023 年训练期历史频率基线比较。分别记录期限损失、多分类与方向准确率、MCC、预测概率及离散决策分布。 [固定验证分析](validation/report.md)

## 复现入口

在 GB10 使用已有 Karpo 环境和独立评测目录，放入原始接收清单与 `model/` 下的冻结文件。外部 runtime 使用相同的不可变数据根及 M0 运行目录。如有超时，任务在持久化边界暂停，随后继续写入原预测账本。仅有一个分支未完成时，后继作业只申请一张 GB10。

```bash
sbatch --nodes=2 --ntasks=2 scripts/m2_step2500_gb10.slurm "$root" "$code" "$ashare_inputs" "$run" both
```

评分脚本分别接受验证视图及训练快照、A 股预测账本与历史制品、外部各项完成文件。正式训练与其接力任务使用各自的目录和流程。

```bash
PYTHONPATH=src python scripts/analyze_m2_step2500_validation.py --view "$validation_view" --snapshot "$snapshot" --prior-selection "$v1/selection.json" --output "$results/validation"
PYTHONPATH=src python scripts/score_m2_step2500_ashare.py --history "$v1" --ledger "$ledger" --output "$results/ashare"
PYTHONPATH=src python scripts/report_m2_step2500.py external --history "$external_history" --history-hashes "$v1/external_history.json" --output "$results/external"
PYTHONPATH=src python scripts/report_m2_step2500.py overall --output "$results"
```
