# Kurumi M3 新闻补采与事件融合

正式版本 **cn-m3-040fe59fe93b004f7333c03f**。文本索引覆盖 2015 年 1 月至 2026 年 6 月的 **11,618,610** 个时点，监督母集 10,360,981 条。共享库有 649,780 个证据版本和 11,476,594 个事实槽。正式目录含 GNA SQLite 共 **2.73 GB**。 [正式清单](E:/Kurumi/artifacts/cn-text/round2/releases/cn-text-ecb74813f733f84b62389770/manifest.json)
其中共享事实表 1.14 GB，时点索引 0.70 GB，冻结训练目录 0.89 GB。

## 已核验补采

补采回执封存后开始事件级处理。CnOpenData 财经网站新闻 API 覆盖本轮 577 个自然日，返回 489,509 条，其中 331,708 条包含正文并通过下载阶段的基础时间检查。323,456 条正文通过日期、文章编号与正文质量复核。最早返回正文的日期为 2025-09-02，API 带正文的增量进入测试期。两份本地压缩包的 10 张表有 15,398 条原始记录，其中 15,181 条通过基础检查。北京商报 1,859 条与原版目录匹配。财政部同期档案另核验了 380 篇原文。 [CnOpenData 接口](https://www.cnopendata.com/api-store/financial-website-news) · [财政部关税政策](https://gss.mof.gov.cn/gzdt/zhengcefabu/)

以 AStock、CMIN-CN、FinNLP、JEVM-News 和 FinCorpus 定位原发稿及原始公告。AStock 追溯的早期原发稿增加 11 篇，CMIN-CN 补回 7 篇。CMIN-CN 原标签发现三处时点冲突，其中两条按实际 2021 年公开日入候选。JEVM-News 的增量落在测试期，FinCorpus 缺逐篇公开时间字段，CSNCD 的授权全文尚不可获取。各源的访问与原发复核汇总随正式目录保存。 [AStock](https://github.com/JinanZou/Astock) · [CMIN-CN](https://github.com/BigRoddy/CMIN-Dataset/tree/main/CMIN-CN) · [FinNLP](https://github.com/AI4Finance-Foundation/FinNLP) · [JEVM-News](https://huggingface.co/datasets/TriadParty/jevm-news) · [FinCorpus](https://huggingface.co/datasets/Duxiaoman-DI/FinCorpus) · [CSNCD 论文](https://papers.ssrn.com/sol3/papers.cfm?abstract_id=4629877)

本轮新增 43,483 个新闻证据版本以及 4 个公告证据版本。其中 11,177 个版本实际入模，涉及 1,346,445 条监督样本，其中冻结训练 3,525 条、验证 80 条。新增选入 12,170 项去重事实，11,172 个原库未见事件。 [补采回执](E:/Kurumi/artifacts/cn-text/round2/releases/cn-text-ecb74813f733f84b62389770/acquisition.json) · [新增来源贡献](E:/Kurumi/artifacts/cn-text/round2/releases/cn-text-ecb74813f733f84b62389770/source_contribution.json)

| 证据来源 | 类型 | 范围 | 新版本 | 合格事实槽 | 实际选入版本 |
| --- | --- | --- | --- | --- | --- |
| CnOpenData-EM-API | news | company | 29,572 | 48,856 | 7,714 |
| CnOpenData-EM-API | news | industry | 6,401 | 7,714 | 2,189 |
| CnOpenData-EM-API | news | macro | 3,435 | 6,904 | 209 |
| CnOpenData-JRJ | news | company | 744 | 1,560 | 262 |
| CnOpenData-EM | news | company | 708 | 1,156 | 109 |
| CnOpenData-STCN | news | company | 518 | 1,048 | 51 |
| CnOpenData-EM-API | news | other | 419 | 502 | 197 |
| CnOpenData-EM-API | news | market | 225 | 277 | 53 |
| CnOpenData-ECONREF | news | company | 178 | 411 | 5 |
| CnOpenData-CNSTOCK | news | company | 157 | 251 | 6 |
| CnOpenData-TENCENT | news | company | 146 | 366 | 48 |
| CnOpenData-BBT | news | company | 100 | 269 | 29 |
| CnOpenData-STCN | news | industry | 99 | 133 | 28 |
| CnOpenData-EM | news | industry | 85 | 102 | 47 |
| CnOpenData-JRJ | news | industry | 76 | 90 | 51 |
| CnOpenData-IFENG | news | company | 72 | 220 | 18 |
| CnOpenData-GW | news | company | 65 | 100 | 8 |
| CnOpenData-ECONREF | news | industry | 50 | 65 | 14 |
| CnOpenData-EM | news | market | 37 | 60 | 8 |
| MOF-trade | news | macro | 34 | 39 | 2 |
| CnOpenData-STCN | news | macro | 28 | 33 | 7 |
| CnOpenData-GW | news | industry | 23 | 33 | 5 |
| CnOpenData-EM | news | macro | 22 | 84 | 5 |
| CnOpenData-STCN | news | market | 20 | 22 | 8 |
| CnOpenData-JRJ | news | market | 19 | 27 | 3 |
| CnOpenData-ZQRB | news | company | 19 | 53 | 4 |
| CnOpenData-ECONREF | news | macro | 18 | 20 | 5 |
| CnOpenData-BBT | news | industry | 16 | 18 | 14 |
| CnOpenData-JRJ | news | macro | 16 | 20 | 5 |
| CnOpenData-TENCENT | news | industry | 16 | 21 | 8 |
| CnOpenData-CNSTOCK | news | industry | 15 | 16 | 2 |
| MOF-trade | news | other | 13 | 30 | 13 |
| CnOpenData-BBT | news | macro | 12 | 14 | 7 |
| CnOpenData-CNSTOCK | news | macro | 10 | 12 | 3 |
| CnOpenData-IFENG | news | industry | 10 | 11 | 6 |
| CnOpenData-GW | news | macro | 9 | 16 | 0 |
| CATL-news | news | company | 8 | 12 | 0 |
| CLS-original | news | company | 6 | 9 | 0 |
| CnOpenData-GW | news | market | 6 | 6 | 2 |
| CnOpenData-IFENG | news | macro | 6 | 6 | 1 |
| CnOpenData-STCN | news | other | 6 | 8 | 3 |
| CS-original | news | company | 5 | 7 | 3 |
| CnOpenData-TENCENT | news | macro | 5 | 8 | 0 |
| CnOpenData-ZQRB | news | industry | 5 | 7 | 1 |
| MOF-trade | news | industry | 5 | 6 | 3 |
| CnOpenData-ECONREF | news | other | 4 | 7 | 4 |
| CnOpenData-IFENG | news | market | 4 | 4 | 0 |
| CNINFO | announcement | company | 3 | 5 | 0 |
| ZTE-news | news | company | 3 | 6 | 1 |
| CS-paper | news | company | 2 | 3 | 1 |
| CnOpenData-BBT | news | other | 2 | 2 | 2 |
| CnOpenData-EM | news | other | 2 | 2 | 2 |
| CnOpenData-JRJ | news | other | 2 | 2 | 2 |
| CnOpenData-TENCENT | news | market | 2 | 3 | 1 |
| SZSE-disclosure | announcement | company | 1 | 2 | 0 |
| ASX-Prospect | news | company | 1 | 2 | 1 |
| BMW-news | news | company | 1 | 2 | 0 |
| BeijingNews | news | company | 1 | 2 | 1 |
| CQN-original | news | company | 1 | 2 | 1 |
| CSCEC-news | news | company | 1 | 2 | 0 |
| CTG-procurement | news | company | 1 | 2 | 0 |
| CnOpenData-CNSTOCK | news | market | 1 | 2 | 1 |
| CnOpenData-IFENG | news | other | 1 | 1 | 1 |
| CnOpenData-ZQRB | news | macro | 1 | 1 | 0 |
| CnOpenData-ZQRB | news | market | 1 | 1 | 0 |
| Fuyao-news | news | company | 1 | 2 | 0 |
| Goertek-news | news | company | 1 | 2 | 0 |
| HyperStrong-news | news | company | 1 | 2 | 0 |
| Jiemian-original | news | company | 1 | 1 | 1 |
| LONGi-news | news | company | 1 | 2 | 0 |
| NMPA-news | news | company | 1 | 1 | 0 |
| SAIC-news | news | company | 1 | 2 | 0 |
| STCN-original | news | company | 1 | 2 | 0 |
| Sany-news | news | company | 1 | 2 | 0 |
| Sina-Finance-Institute-original | news | company | 1 | 1 | 1 |
| Sina-Langtou-original | news | company | 1 | 1 | 0 |
| Sina-original | news | company | 1 | 1 | 1 |
| Xinhua-original | news | company | 1 | 2 | 0 |

## 实际入模覆盖

| 样本 | 分母 | 公司 | 行业 | 市场 | 宏观 | 其他 | 公告 |
| --- | --- | --- | --- | --- | --- | --- | --- |
| 监督母集 | 10,360,981 | 12.07% → 12.36% | 30.86% → 42.85% | 51.72% → 84.60% | 92.95% → 99.98% | 0.26% → 3.63% | 98.44% → 98.44% |
| 训练 | 7,209,690 | 12.48% → 12.52% | 22.92% → 29.94% | 52.76% → 81.38% | 93.36% → 99.98% | 0.24% → 2.52% | 98.11% → 98.11% |
| 验证 | 608,311 | 11.99% → 12.00% | 51.57% → 64.26% | 65.79% → 93.92% | 87.78% → 99.97% | 0.25% → 1.41% | 98.78% → 98.78% |
| 校准 | 651,003 | 13.25% → 13.27% | 45.79% → 65.63% | 41.89% → 91.10% | 94.85% → 99.97% | 0.12% → 1.43% | 99.14% → 99.14% |
| 测试 | 1,891,977 | 10.15% → 11.56% | 49.30% → 77.30% | 46.59% → 91.63% | 92.41% → 99.98% | 0.41% → 9.33% | 99.37% → 99.37% |
| 冻结训练 | 60,000 | 12.63% → 12.69% | 22.16% → 28.75% | 54.74% → 81.61% | 93.61% → 99.97% | 0.23% → 2.42% | 95.86% → 95.86% |
| 冻结验证 | 3,000 | 11.40% → 11.40% | 51.57% → 63.60% | 66.07% → 93.87% | 88.83% → 99.90% | 0.37% → 1.37% | 99.00% → 99.00% |

| 样本 | 分母 | 任一新闻 | 原 7 日公司新闻 | 任一新闻或公告 | 新闻侧只有宏观 | 至少两类新闻 |
| --- | --- | --- | --- | --- | --- | --- |
| 监督母集 | 10,360,981 | 100.00% → 100.00% | 5.30% → 5.48% | 100.00% → 100.00% | 29.01% → 9.70% | 67.46% → 90.30% |
| 训练 | 7,209,690 | 100.00% → 100.00% | 5.38% → 5.39% | 100.00% → 100.00% | 32.25% → 12.92% | 64.30% → 87.08% |
| 验证 | 608,311 | 100.00% → 100.00% | 5.81% → 5.81% | 100.00% → 100.00% | 12.81% → 2.37% | 82.80% → 97.63% |
| 校准 | 651,003 | 100.00% → 100.00% | 6.49% → 6.49% | 100.00% → 100.00% | 26.65% → 2.26% | 69.82% → 97.74% |
| 测试 | 1,891,977 | 100.00% → 100.00% | 4.44% → 5.38% | 100.00% → 100.00% | 22.64% → 2.35% | 73.80% → 97.65% |
| 冻结训练 | 60,000 | 100.00% → 100.00% | 5.80% → 5.82% | 100.00% → 100.00% | 31.29% → 12.94% | 65.41% → 87.06% |
| 冻结验证 | 3,000 | 100.00% → 100.00% | 5.63% → 5.63% | 100.00% → 100.00% | 13.33% → 2.17% | 82.80% → 97.83% |

冻结训练行业的严格历史归属为 32,035 / 60,000，依当前规则行业新闻的上限为 53.39%。公司和其他新闻的缺口主要集中在训练期。市场和宏观超过 80%，公司、行业及其他仍低于目标。 [按监督分区、年份、历史行业和证券](E:/Kurumi/artifacts/cn-text/round2/releases/cn-text-ecb74813f733f84b62389770/supervised_slices.parquet) · [逐月覆盖](E:/Kurumi/artifacts/cn-text/round2/releases/cn-text-ecb74813f733f84b62389770/coverage.json)

各单元为事实引用份额 / 逐条事实原生 token 份额。联合事件共享的标题和上下文开销计入下面的完整原生序列。

| 样本 | 事实引用 | 公司 | 行业 | 市场 | 宏观 | 其他 | 公告 |
| --- | --- | --- | --- | --- | --- | --- | --- |
| 监督母集 | 140,772,174 | 2.22% / 1.84% | 5.29% / 4.46% | 8.19% / 8.16% | 17.23% / 12.16% | 0.27% / 0.26% | 66.79% / 73.11% |
| 训练 | 98,249,891 | 2.25% / 1.91% | 3.69% / 3.15% | 8.12% / 8.32% | 17.83% / 12.54% | 0.19% / 0.20% | 67.91% / 73.88% |
| 验证 | 8,380,070 | 2.25% / 1.88% | 8.83% / 7.64% | 9.57% / 8.76% | 18.30% / 12.46% | 0.11% / 0.13% | 60.95% / 69.12% |
| 校准 | 9,017,340 | 2.49% / 1.93% | 8.06% / 6.56% | 7.63% / 8.14% | 14.96% / 10.49% | 0.10% / 0.12% | 66.76% / 72.77% |
| 测试 | 25,124,873 | 1.98% / 1.55% | 9.40% / 7.63% | 8.20% / 7.39% | 15.33% / 11.27% | 0.71% / 0.59% | 64.38% / 71.58% |
| 冻结训练 | 812,158 | 2.37% / 2.02% | 3.54% / 3.04% | 8.51% / 8.78% | 18.67% / 13.25% | 0.18% / 0.20% | 66.74% / 72.72% |
| 冻结验证 | 42,005 | 2.05% / 1.86% | 8.80% / 7.80% | 9.42% / 8.80% | 18.25% / 12.71% | 0.10% / 0.14% | 61.38% / 68.69% |

## 事件细节与固定事实

| 样本 | 独立新闻事件 | 新闻事件均值 | 全部事实均值 | 新闻事件数量分位 | 事实数量分位 | 新闻事件引用 | 高频引用占比 |
| --- | --- | --- | --- | --- | --- | --- | --- |
| 冻结训练 | 18,924 → 19,311 | 3.89 → 4.12 | 13.07 → 13.54 | 1 / 4 / 7 / 8 / 10 / 14 | 2 / 14 / 17 / 18 / 21 / 29 | 247,432 | 63.12% → 63.74% |
| 冻结验证 | 1,444 → 1,467 | 4.69 → 4.93 | 13.68 → 14.00 | 1 / 5 / 8 / 9 / 11 / 12 | 6 / 14 / 17 / 19 / 21 / 28 | 14,792 | 47.05% → 45.44% |

数量分位为最小值、P50、P90、P95、P99 和最大值。高频指至少进入 100 条同分区样本。冻结训练有 19,311 个实际入模新闻事件，共享事实库有 332,575 个新闻事件键。 [事件类型、来源与重复分布](E:/Kurumi/artifacts/cn-text/round2/releases/cn-text-ecb74813f733f84b62389770/event_metrics.json)

| 冻结训练 | 有候选样本 | 实际入模样本 | 候选事实机会 | 选入事实引用 | 事实年龄（日） | 事件年龄（日） |
| --- | --- | --- | --- | --- | --- | --- |
| 公司 | 7,983 | 7,611 | 32,010 | 19,225 | 7 / 21 / 26 / 41 | 7 / 21 / 25 / 40 |
| 行业 | 17,606 | 17,249 | 78,668 | 28,745 | 5 / 10 / 11 / 15 | 5 / 10 / 11 / 16 |
| 市场 | 51,485 | 48,964 | 532,616 | 69,113 | 7 / 16 / 18 / 20 | 7 / 17 / 18 / 20 |
| 宏观 | 60,000 | 59,980 | 1,810,260 | 151,597 | 6 / 19 / 23 / 29 | 6 / 18 / 22 / 29 |
| 其他 | 2,050 | 1,454 | 5,016 | 1,482 | 4 / 8 / 9 / 11 | 4 / 8 / 9 / 11 |

年龄以 P50、P90、P95、P99 表示。候选含合格的时点版本，选文按篇内有效事实、样本相关性和输入预算核对。

冻结训练的事实引用由 784,421 增至 812,158。354 条样本实际合并多份同事件证据，其中受控对照确认 5 条发生跨新闻与公告融合。本版从同日发布的强匹配来源建立事件段，修订件按自身时点显示。对两版都入模的 318,146 个事件引用，金额、相对规模、时间、条件、原因、修订和预测七类细节共由 565,710 增至 573,187。全部事件引用含新增覆盖，平均细节类型由 1.767 变为 1.742。 [事件细节审计](E:/Kurumi/artifacts/cn-text/round2/releases/cn-text-ecb74813f733f84b62389770/event_fusion_audit.json)

198 条固定样本的新增文本原生 token 为 225,351 → 221,538。独立事实由 2,980 增至 3,045，每千原生 token 的事实由 13.22 增至 13.74。按原版相同事实回放，原生文本压缩 3.84%。固定 308 项按相同自动口径，两版分别核验 222 和 222 项。在两版实际模型输入复核同样的 6 个人工等价回执后，核实下限同为 228/308。此前报告的 250 项还使用了当时可用的原件回溯。固定关键事实复核未见提升。 [固定事实与原生压缩审计](E:/Kurumi/artifacts/cn-text/round2/releases/cn-text-ecb74813f733f84b62389770/quality.json)

| 固定样本输入 | 原生 token | 独立事实 | 事实/千 token | 事件/千 token | 结构化之外候选 |
| --- | --- | --- | --- | --- | --- |
| 新闻 | 86,072 → 95,824 | 1,112 → 1,212 | 12.92 → 12.65 | 8.67 → 8.87 | 787 → 886 |
| 公告 | 139,279 → 125,714 | 1,868 → 1,833 | 13.41 → 14.58 | 3.40 → 3.75 | 919 → 909 |

固定样本的联合密度和公告单路密度上升。新闻单路实际选入的独立事实增加，每千 token 的事实略少。

冻结训练按同经济内容键核对重复引用，并按事实资格核对无效引用。新闻重复 0 → 0，无效 0 → 0。 公告重复 0 → 0，无效 0 → 0。

- 亿利洁能旧版分开呈现媒体报道和次日补充公告。新版将同日媒体与原公告放进同一事件段，载明已买入 14,690,364 股、均价 5.42 元、买入后持股 60.03%，并注明 6–7 亿元计划总额含已增持股份。次日补充公告沿用自己的公开时点。 [同期报道](https://epaper.cs.com.cn/zgzqb/html/2016-02/02/nw.D110000zgzqb_20160202_9-A07.htm) · [原公告](https://static.cninfo.com.cn/finalpage/2016-02-02/1201959270.PDF) · [补充公告](https://static.cninfo.com.cn/finalpage/2016-02-03/1201962069.PDF)
- 融捷股份旧版分列媒体摘要和一季报表格。新版以同一事件段保留本期及同比字段，还纳入上游材料涨价和锂盐项目 3 月达到设计产能的公告依据。报告原表的精确金额和单位随表保留。 [同期报道](https://paper.cnstock.com/html/2022-04/26/content_1599261.htm) · [一季报](https://static.cninfo.com.cn/finalpage/2022-04-26/1213102912.PDF)
- 普门科技一季报的旧版表头分列币种和单位，新版合为人民币元，并压缩数字排版。两版均能按原表列序读出当期营业收入 164,431,677.50 元、上年同期 122,215,772.88 元、同比增长 34.54%。 [一季报](https://static.cninfo.com.cn/finalpage/2021-04-17/1209711166.PDF)

## 原生训练入口与时点

逐条核验 **11,618,610** 行的发行人、证券、历史行业、事件版本、有效窗口和预测截点。63,000 条冻结视图的结构化 token、1/5/20 日目标、掩码、采样权重及分支和 Readout 均经过原生对照。训练 GNA 为 235,294,549 token、30,562 包。逐样本原生长度比对中，63,000 条联合输入均处于原版长度以内。按 M2 原计划的相同吞吐估算，GNA 单遍约 23.27 小时。每组主验证均采用联合输入。冻结训练新闻和公告单路平均分别增加 381.1 和 675.5 token。原生核验与打包在 CPU 运行，本轮 GPU 训练次数为 0。 [覆盖与时点证明](E:/Kurumi/artifacts/cn-text/round2/releases/cn-text-ecb74813f733f84b62389770/coverage.json) · [实际原生审计](E:/Kurumi/artifacts/cn-text/round2/releases/cn-text-ecb74813f733f84b62389770/training/native_audit.json)

| 研究组 | 样本 | 全长 / 文本均值 | 完整长度 P50/P90/P95/P99/最大 | 原生 token | 8192 包 | 利用率 | 比前版 | 估计小时/遍 |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| 训练 G0 | 60,000 | 2865.0 / 0.0 | 2,863 / 2,993 / 3,013 / 3,044 / 3,110 | 171,897,552 | 30,000 | 69.95% | +0.00% | 17.00 |
| 训练 GN | 60,000 | 3246.1 / 381.1 | 3,228 / 3,539 / 3,641 / 3,804 / 4,056 | 194,766,202 | 30,000 | 79.25% | +0.64% | 19.26 |
| 训练 GA | 60,000 | 3540.4 / 675.5 | 3,587 / 3,805 / 3,852 / 3,920 / 4,044 | 212,425,962 | 30,000 | 86.44% | -1.27% | 21.01 |
| 训练 GNA | 60,000 | 3921.6 / 1056.6 | 3,925 / 4,131 / 4,176 / 4,244 / 4,358 | 235,294,549 | 30,562 | 93.98% | -0.63% | 23.27 |
| 验证 G0 | 3,000 | 4048.4 / 1112.2 | 4,057 / 4,187 / 4,213 / 4,255 / 4,301 | 12,145,245 | 1,627 | 91.12% | -0.48% | — |
| 验证 GN | 3,000 | 4048.4 / 1112.2 | 4,057 / 4,187 / 4,213 / 4,255 / 4,301 | 12,145,245 | 1,627 | 91.12% | -0.48% | — |
| 验证 GA | 3,000 | 4048.4 / 1112.2 | 4,057 / 4,187 / 4,213 / 4,255 / 4,301 | 12,145,245 | 1,627 | 91.12% | -0.48% | — |
| 验证 GNA | 3,000 | 4048.4 / 1112.2 | 4,057 / 4,187 / 4,213 / 4,255 / 4,301 | 12,145,245 | 1,627 | 91.12% | -0.48% | — |

## 存储与清理

正式目录仅保留当前发行版。C 盘本工作树清理 14 个 Python 缓存文件，文件内容共 437,507 字节。共享证据和受许可的正文材料按来源使用范围留在本机。 [当前数据契约](kurumi_text_dataset_contract.md)

原位替换通过读回后移除上一版和本轮工作副本。E 盘可用空间较发布前净增 **5.44 GB**，其中移除本轮工作副本时实测增加 2.76 GB。
