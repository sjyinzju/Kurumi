# 模块与负责人

下表以仓库根目录为起点。模块标识沿用目录末级名称，例如 `experts/market` 使用 `market`。接手模块时更新本表，跨模块修改先与相关负责人沟通。

| 模块 | 目录 | 负责人 | 当前状态与工作范围 |
| --- | --- | --- | --- |
| Gemma 骨干无监督训练 | [backbone](../src/kurumi/backbone/) | @施俊宇 | 已发布 [G1](../releases/G1.yaml)，从 G0 完成精选 100M 单轮全骨干金融继续预训练 |
| 共享金融 LoRA 监督训练 | [shared](../src/kurumi/shared/) | @王润齐 | 计划从 G1 开始，选用高质量金融理解题目开展监督训练 |
| 按需预路由层 | [router](../src/kurumi/router/) | @施俊宇 | 规划中。结合任务性质、实际输入和数据可用性选择负责专家和辅助专家 |
| Benchmark 寻找、建立和测试 | [benchmarks](../benchmarks/) · [evaluation](../src/kurumi/evaluation/) | @零爽 | 规划中。筛选、改造公开金融评测集，建立封存窗口和统一测试 |
| 金融时序模型融入 | [timeseries](../src/kurumi/timeseries/) | 待定 | 独立研究，接入形式待验证 |
| 收益分布预测专家 | [returns](../src/kurumi/experts/returns/) | @周奕桐 | 已分工，方案待定 |
| 风险专家 | [risk](../src/kurumi/experts/risk/) | @李思翰 | 已分工，方案待定 |
| 市场、行业、宏观、事件、文本及新闻分析专家 | [market](../src/kurumi/experts/market/) | @谢泽轩 | 规划中。整理高质量金融新闻和事件数据，监督训练并独立评测关键事件识别、倾向分析和潜在市场影响判断 |
| 财务与因子理解专家 | [fundamentals](../src/kurumi/experts/fundamentals/) | @陈恩著、@王润齐 | 已分工，方案待定 |
| [数据契约](data-contract.md) | [data](../src/kurumi/data/) | @施俊宇 | 已建立公共质量与协作规范，公共处理代码按实际复用需求建设 |
| 公共模型架构 | [core](../src/kurumi/core/) | 待定 | 待设计。统一管理模型结构、加载、装配、配置和检查点 |
| 公共训练框架 | [training](../src/kurumi/training/) | 待定 | 待设计。共享训练设施与阶段集成 |
| 专家融合 | [fusion](../src/kurumi/fusion/) | 待定 | 待研究。专业状态交互、渐进式融合和最终融合 |
| Readout 与校准 | [readout](../src/kurumi/readout/) | 待定 | G0 已有读出权重。后续研究决策读出、任务头和校准 |

## 协作边界

- [数据仓库](https://huggingface.co/datasets/Xlab-Kurumi/Kurumi-Data)沿用 `src/kurumi/` 下的模块相对路径，例如 `shared/` 和 `experts/market/`。各负责人维护本模块数据和说明。
- 各专家在自己的目录内独立开发、训练和评测。当前由 `market` 统一处理新闻等市场信息。专家可按实验需要增减或重组。
- `benchmarks/` 管理公开与内部评测任务、版本和适配。`evaluation` 复用指标和评测逻辑。在同一封存窗口比较骨干、单一专家和融合路由模型，按任务报告预测准确率、概率校准指标（ECE、Brier 分数）及策略风险收益指标。
- 模块内保留专用配置和测试。跨模块配置放在 [configs](../configs/)，公共工具放在 [scripts](../scripts/)，公共与集成测试放在 [tests](../tests/)。正式模型清单放在 [releases](../releases/)。
