# Kurumi 综合性金融决策 Benchmark（七大子榜版）

本目录与 [src/kurumi/evaluation](../src/kurumi/evaluation/) 共同实现 Kurumi 的 **「训测同源、物理隔离、按能力设七大子榜、统一汇成综合总榜」** 评测体系，仅依赖 Python 3.11+ 标准库即可运行制卷、防泄密体检、基线评测与封存评分。

> 遵循 [CONTRIBUTING.md](../CONTRIBUTING.md) 与 [docs/data-contract.md](../docs/data-contract.md)：
> GitHub 仓库仅保留评测代码、构建脚本与校验清单（如 `manifest.static_v1.json`）；原始缓存、训练集、以及封存考卷答案（`sealed/*_truth/`）统一在隔离环境或数据仓库管理，绝不提交到 GitHub。

---

## 一、 七大能力子榜与模块对照

| 子榜标识 | 能力维度 | 对口模块 | 核心指标 |
| :--- | :--- | :--- | :--- |
| `basic_finance` | ① 基础金融判断 | `backbone` + `shared` | `Accuracy`、`Macro-F1`、`Flip Consistency`、`Adaptive ECE` |
| `factor` | ② 因子与财报勾稽 | `experts/fundamentals` (`E1`) | `Accuracy`、`Macro-F1`、`Adaptive ECE`、`Brier` |
| `market` | ③ 宏观与市场状态 | `experts/market` (`E2` 宏观面) | `Accuracy`、`Macro-F1`、`Adaptive ECE`、`Brier` |
| `text` | ④ 新闻与公告文本 | `experts/market` (`E2` 文本面) | `Accuracy`、`Macro-F1`、`RPS`、`Adaptive ECE` |
| `return` | ⑤ 收益分布与排序 | `experts/returns` (`E3`) | 有序 `RPS`、`Brier`、截面 `RankIC/ICIR`、多空扣费 `Sharpe` |
| `risk` | ⑥ 风险与波动预警 | `experts/risk` (`E4`) | 有序 `RPS`、`Adaptive ECE`、Moreira-Muir 波动控仓 `MaxDD` 削减与 `Sharpe` 增益 |
| `asset_selection` | ⑦ 综合资产选择 | `router` + `fusion` + `shared` | `Top-K Precision`、`Pairwise Acc`、路由主/辅 `Precision/Recall/F1`、组合扣费 `Sharpe/MaxDD/CVaR` |

---

## 二、 目录职责与防泄密边界

* **`src/kurumi/evaluation/`**：可复用核心库
  * `contract.py`：7 子榜 Schema 校验、时间与披露日防穿越锁（`train <= 2025-02-28`，`calib = 2025-04..09`，`test >= 2025-11`）、`HL-Gauss` 软分桶、防选项捷径的 `make_accounting_choices`、单向 blake2b 哈希 13-gram/短文本防污染索引（`ContaminationGuard`）与盲测/真值剥离工具。
  * `metrics.py`：统一评分器（分榜温度校准、`Adaptive ECE/Brier/RPS/NLL/Sharpness`、`Flip Consistency`、`PriDe` 去偏、平局不变的多市场截面多空回测、Moreira-Muir 因果波动率控仓回测、路由精确率/召回率/F1，以及 Markdown 七子榜归因大表渲染）。
  * `scorer.py`：评测负责人端封存答案拼接评分器（含 `NaN/Inf` 校验、选项置换反映射、覆盖率与 SHA-256 校验）。
* **`benchmarks/`**：制卷与评测 CLI 入口
  * `build_static_boards.py`：静态公开四榜（①②③④）一键拉取、按公司年报/表格 UID/议息年份/实体簇确定性 80/5/15 切分、两阶段（`calib vs test` + `train vs sealed`）防污染隔离与封存。
  * `build_temporal_boards.py`：时序实战三榜（⑤⑥⑦）统一 `build_dataset(start_date, end_date)` 管线（`train` 用 `HL-Gauss` 软分布，`calib/test` 用真实兑现硬分位；严格按各市场交易所日历查 `t+h` 防停牌顺延）。
  * `check_contamination.py`：队友开训前必跑的 13-gram/短文本防污染与时间锁自检 CLI。
  * `baseline_g0.py`：严格仅用 `train <= 2025-02-28` 数值特征训练的 `G0` 浅层数值硬基线（优先 LightGBM，缺省自动回退纯标准库 L2 Softmax）。
  * `score_submission.py`：封存评分与多模型对比表命令行入口。
  * `manifest.static_v1.json`：首批公开静态四榜 v1 封存统计与 SHA-256 校验清单（仅含元数据与哈希，不含原文与答案）。

---

## 三、 快速上手命令

### 1. 运行测试与代码检查
```sh
python -m ruff check src/kurumi/evaluation benchmarks tests/test_benchmark_evaluation.py
python -m pytest tests/test_benchmark_evaluation.py -v
```

### 2. 构建并封存静态四榜（本地目录 `benchmarks/data/` 已被 `.gitignore` 忽略）
```sh
# 拉取免鉴权公开源缓存（默认每源 2000 条；--max-per-source 0 拉取全量）
python benchmarks/build_static_boards.py --fetch-only --out-dir benchmarks/data --max-per-source 2000

# 离线按实体簇 80/5/15 切分、两阶段防污染隔离并封存
python benchmarks/build_static_boards.py --from-cache --out-dir benchmarks/data --max-per-source 2000 --flip-probes 100
```

### 3. 队友开训前防泄密自检（CPT / Shared LoRA / E1~E4 必跑）
```sh
python benchmarks/check_contamination.py \
  --train benchmarks/data/dist/train/factor.jsonl \
  --index benchmarks/data/sealed/contamination_index.json
```

### 4. 接入行情/特征面板生成时序三榜（⑤⑥⑦）并跑 `G0` 基线
面板 CSV / JSONL 必填列：`date`、`asset_id`、`market`（`CN`/`US`）、`close`/`tri`；可选列：`open`、`high`、`low`、`volume`、`benchmark_return`、`factor_card`、`news_summary`、`macro_regime`。

```sh
python benchmarks/build_temporal_boards.py --panel path/to/market_panel.csv --out-dir benchmarks/data --horizon-days 5
python benchmarks/baseline_g0.py --data-dir benchmarks/data --out-dir benchmarks/data/predictions/g0
```

### 5. 模型盲测提交格式与封存评分
模型读取 `benchmarks/data/sealed/{calib,test,test_flip}_inputs/*.jsonl`，输出 JSONL：
```json
{"sample_id": "finqa_1a2b3c4d5e6f", "qid": "ans", "logits": [-0.4, 2.1, -0.8, -1.2], "routing_pred": {"primary": "E1_factor", "auxiliary": []}}
```

由评测负责人端运行评分与多模型 Markdown 归因汇总：
```sh
python benchmarks/score_submission.py \
  --sealed-dir benchmarks/data/sealed \
  --calib-preds preds/m0_calib.jsonl \
  --test-preds preds/m0_test.jsonl \
  --flip-preds preds/m0_flip.jsonl \
  --model-name M0_Gemma4_31B \
  --out-json benchmarks/data/reports/m0.json

python benchmarks/score_submission.py --compare \
  benchmarks/data/reports/g0.json \
  benchmarks/data/reports/m0.json \
  benchmarks/data/reports/m1.json \
  benchmarks/data/reports/m3.json
```
