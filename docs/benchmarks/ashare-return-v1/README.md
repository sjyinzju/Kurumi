# Kurumi A-share Return Benchmark v1

统一评估原始 Karpo-decision-31B（M0）和冻结的 M1 epoch 1。输入使用 V3 final 的 `v3_final_full60`，沿用 30 项因子、60 日完整行情、1 / 5 / 20 交易日期限、原生七档判断和有效目标 mask。给模型的缓存仅含 V3 原生请求所需的可见输入及监督元数据，前向读取请求 token 和 Readout 位置。

| 分区 | 样本 | 预测日期区间 | 有效标签截止 |
| --- | ---: | --- | --- |
| 校准 | 2,000 | 2024-07-01 至 2024-12-31 | 2024-12-31 |
| 测试 | 6,000 | 2025-01-01 至 2026-06-30 | 2026-07-31 |
| 类别频率基线 | 全量训练期合格候选 | 2015-01-01 至 2023-12-31 | 2023-12-31 |

在原分区和期限 mask 内按月份及预先冻结的行情、流动性、个股低波动与缺失状态分层。使用 80% 人口比例和 20% 非空层等额配额，由固定种子产生系统抽样起点，每层保留入选概率与人数。样本覆盖沪深北交易所。校准和测试分别覆盖全部 124 和 359 个合格交易日。估计使用逆入选概率权重，跨期限聚合时每条原样本在有效期限内均分权重。测试中预先固定 1,000 条优先推理样本，正式评分使用全部 6,000 条。原生数据来源、种子和评测身份见 [版本锁](../../../configs/benchmarks/ashare_return_v1.json)。

## 复现输入

使用 [冻结 V3 发布包](../../cn_efficiency_v3_package.md)及其 tokenizer、vendor 源码和 Windows CPython 3.11 运行时。将 `$pkg` 设为含 `pool/` 的 V3 final 目录，`$inputs` 设为独立制品目录。

```powershell
$env:PYTHONPATH = "$PWD/src;$pkg/vendor/karpo-decision/src;$pkg/runtime/windows-cp311"
$env:CUDA_VISIBLE_DEVICES = '-1'
python -S scripts/prepare_ashare_return_benchmark.py select --package $pkg --output $inputs --lock configs/benchmarks/ashare_return_v1.json
python -S scripts/prepare_ashare_return_benchmark.py encode --package $pkg --output $inputs --lock configs/benchmarks/ashare_return_v1.json
```

两次独立选样的 `calibration.parquet`、`test.parquet`、`samples.parquet` 和 `selection.json` 字节一致。原生缓存中 8,000 个完整原样本合计 23,460,432 tokens，长度最大 3,094，冻结上限 3,199。

## GB10 推理与续跑

将代码与 `native.sqlite`、`input_manifest.json`、`selection.json` 和 `samples.parquet` 搬到 GB10。Linux 原生 Karpo 仓库保持在锁定版本。设置 `$root` 为现有 GB10 运行环境根目录，`$code` 和 `$inputs` 为本轮上传目录，`$output` 为独立预测目录。学生队列允许同一个作业分配两张 GB10。

```bash
sbatch --nodes=2 --ntasks=2 --open-mode=append "$code/scripts/ashare_return_gb10.slurm" "$root" "$code" "$inputs" "$output"
```

如只能使用一张 GB10，改用 `--nodes=1 --ntasks=1`。单节点按 M0 校准和优先测试、M1 校准和优先测试、M0 剩余、M1 剩余的顺序前向。每个 pack 的全部逐原样本 logits 及耗时以一笔 SQLite 事务持久化。Slurm 预警触发安全停止与同一作业 requeue。超时或节点故障后可对已有输出目录再次提交同一命令，已提交的 pack 直接跳过。续跑核对模型、输入、运行环境、推理代码和测得的执行配置。正式程序要求一个 Slurm GPU task 内恰好可见一张 GB10。

每个模型先用固定校准输入比较原生 pack 预算及原生 Triton 全局注意力路径。参照组每次前向只处理一个完整原样本。选择通过 logits、softmax 及峰值显存阈值的最快测得配置，并把所有候选与选择保存到运行清单。只读加载 BF16 骨干和 FP32 Readout。M0 和 M1 的既有 FinBen BigData、FinBen ACL、AlphaFin-Test 和 PI Round 2 运行由历史清单识别。新 runner 的入口仅接受冻结 A 股输入。

## 评分与制品

取回每个模型的 `predictions.sqlite`、`complete.json`、`profile.json` 和 `model_identity.json`。用具备 NumPy、PyArrow、DuckDB 和 SciPy 的 CPU Python，在仓库根目录执行以下命令。

```bash
PYTHONPATH=src python scripts/score_ashare_return_benchmark.py --inputs "$inputs" --ledgers "$ledgers" --output "$results"
```

报告包含原始与校准后 NLL、Brier、RPS、J、七档和三档方向准确率、MCC 及 ECE，以及训练频率基线。原始概率使用 T=1。每个模型用校准集独立拟合三项温度，以有效目标的加权 NLL 为目标。分期限、分行情和按月配对结果由保存的 logits、mask、权重及目标确定。已验收预测、冻结样本清单及摘要由结果清单逐项绑定。
