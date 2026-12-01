# Kurumi M3 批量新闻补采与事件融合

正式版本 **cn-m3-f9a684d923f123d5c7aba8b9**。索引覆盖 2015 年 1 月至 2026 年 6 月的 **11,618,610** 个时点，其中 10,360,981 个监督样本。共享库包含 **654,593** 个证据版本及 **11,481,436** 个事实槽。完整包 **2.73 GB**，其中共享文本 1.14 GB、时点索引 0.70 GB、冻结训练目录 0.89 GB。 [正式清单](E:/Kurumi/artifacts/cn-text/round2/releases/cn-text-ecb74813f733f84b62389770/manifest.json)

## 批量来源与核验

- 国家统计局核验了 227 篇带原始公开时分的报告，入库 **4,660** 条具体行业事实。按正式表格抽取产量、营收、利润、房地产及出厂价格。直连期间有 38 篇工业报告、107 篇价格报告要求额外网页验证，其候选未计入已核验材料。 [国家统计局发布目录](https://www.stats.gov.cn/sj/zxfb/)
- 证监会历史分类共读取 29 期原始附件，25 期通过公开日和文件日期核验。通过当时证券代码及发行人印证，冻结训练可复核的行业归属由 32,035 增至 49,011 条，即 53.39% → 81.69%。实际选入行业新闻的覆盖见下表。 [证监会分类发布目录](https://www.csrc.gov.cn/csrc/c100103/common_list.shtml)
- 中国新闻网和公司原发档核验了 19 篇公司新闻、23 个事实槽。美国 Federal Register、欧盟官方公报、商务部、印度尼西亚及巴拿马公共档案新增 134 个外部事件证据版本及 159 个事实槽。两条巴拿马公告在原刊页面核验日期和事实，本机直连返回 403，回执缺少本地 PDF 原件散列。 [商务部公告](https://www.mofcom.gov.cn/zfxxgk/fdzdgknr/ztfl/blgg/art/2023/art_9068a63888cf412aa7b0c6a88c2b12b0.html) · [Federal Register API](https://www.federalregister.gov/reader-aids/developer-resources/rest-api) · [欧盟公开数据接口](https://op.europa.eu/en/web/eu-vocabularies/cellar)
- XL-Sum 简体中文档实际读取 46,702 篇。包内缺发布日期，三条独立回源抽查未填补冻结公司样本空缺。CSMAR 使用现有授权查询返回 -2501，ChinaScope 的历史新闻是订阅数据，CSNCD 公开材料未发现可直接下载的全量原始正文。 [XL-Sum](https://huggingface.co/datasets/csebuetnlp/xlsum) · [ChinaScope 接入说明](https://aws.amazon.com/marketplace/pp/prodview-pvbx46lgomqc6) · [CSNCD 论文](https://papers.ssrn.com/sol3/papers.cfm?abstract_id=4629877)

新增证据中 **1,810** 个版本实际选入，涉及 154,279 条监督样本和 1,308 条冻结训练样本。选中 1,811 项新来源去重事实，其中 1,810 个事件键此前未在共享库出现。 [补采回执](E:/Kurumi/artifacts/cn-text/round2/releases/cn-text-ecb74813f733f84b62389770/acquisition.json) · [新增来源实际贡献](E:/Kurumi/artifacts/cn-text/round2/releases/cn-text-ecb74813f733f84b62389770/source_contribution.json)

## 实际入模覆盖

覆盖以联合输入实际保留的证据计数。表内有变化的格子按旧版与新版显示。

| 分区 | 样本 | 公司 | 行业 | 市场 | 宏观 | 其他 | 公告 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 冻结训练 | 60,000 | 12.68% → 12.73% | 28.75% → 30.89% | 81.61% | 99.97% | 2.42% → 2.54% | 95.86% |
| 冻结验证 | 3,000 | 11.40% → 11.47% | 63.60% | 93.87% | 99.90% | 1.37% | 99.00% |
| 监督训练 | 7,209,690 | 12.52% → 12.55% | 29.94% → 32.05% | 81.38% | 99.98% | 2.52% → 2.60% | 98.11% |
| 监督验证 | 608,311 | 12.00% → 12.08% | 64.26% → 64.34% | 93.92% | 99.97% | 1.41% → 1.42% | 98.78% |
| 监督校准 | 651,003 | 13.27% → 13.35% | 65.63% → 65.65% | 91.10% | 99.97% | 1.43% | 99.14% |
| 监督测试 | 1,891,977 | 11.56% → 11.93% | 77.30% → 77.45% | 91.63% | 99.98% | 9.33% → 9.34% | 99.37% |
| 监督合计 | 10,360,981 | 12.36% → 12.46% | 42.85% → 44.35% | 84.60% | 99.98% | 3.63% → 3.69% | 98.44% |

冻结训练的绝对覆盖量

| 分区 | 样本 | 公司 | 行业 | 市场 | 宏观 | 其他 | 公告 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 新版 | 60,000 | 7,638 | 18,537 | 48,964 | 59,980 | 1,524 | 57,518 |

冻结训练任一新闻 100.00%。公告达到 95% 目标。市场和宏观超过 80%，公司、行业及其他新闻仍低于 80%。 [覆盖、时间与分区校验](E:/Kurumi/artifacts/cn-text/round2/releases/cn-text-ecb74813f733f84b62389770/coverage.json) · [按证券、历史行业和年份分层](E:/Kurumi/artifacts/cn-text/round2/releases/cn-text-ecb74813f733f84b62389770/supervised_slices.parquet)

现有语料在时点、主体与有效窗校验后，冻结训练的候选覆盖上限为公司 13.32%、行业 37.82%、其他 4.27%。 [候选与入模统计](E:/Kurumi/artifacts/cn-text/round2/releases/cn-text-ecb74813f733f84b62389770/event_metrics.json)

## 事件细节、保留率与原生预算

- 同一 198 条固定样本的每千原生文本 token 含独立事实 **13.74 → 13.89**（增幅 1.03%）。独立事实 3,045 → 3,055，新增文本成本 221,538 → 220,006 token。固定旧版事实重放的原生文本压缩 0.83%。 [固定审阅](E:/Kurumi/artifacts/cn-text/round2/releases/cn-text-ecb74813f733f84b62389770/quality.json)
- 固定 308 项关键事实按同一自动口径核实 222 → 222 项。加上两版实际输入均重现的 6 个既有人工核验项，下限 228 → 228 项，保留率持平。
- 比对 63,000 个冻结输入时，两版发现同一组 31 条样本存在旧公告表格数字粘连。全库按两种异常格式定位 139 个事实段，复查 110 份原件，其中 91 段在原件列界中得到恢复，48 段仍缺可确认列界。恢复结果在审阅回执中，正式输入仍使用本轮已核验预算的原选段。 [表格原件与模型审阅](E:/Kurumi/artifacts/cn-text/round2/releases/cn-text-ecb74813f733f84b62389770/quality.json)
- 冻结训练有 372 条样本融合两个或以上原始证据段，其中 6 条确认跨新闻与公告。在两版都选入的 352,103 个事件引用中，293 个增加细节种类，14 个减少。 [事件审计](E:/Kurumi/artifacts/cn-text/round2/releases/cn-text-ecb74813f733f84b62389770/event_fusion_audit.json)
- Karpo 原生逐条核对 63,000 个冻结输入，联合输入超旧版预算 **0** 项，G0 结构化长度变化 **0** 项。训练 GNA 共 234,745,595 token、30,433 包，packing 利用率 94.16%。样本、标签和掩码、分支、Readout 与权重保持原始 M2 V3 契约。本轮 CPU 验证，GPU 训练 0 次。 [原生审计](E:/Kurumi/artifacts/cn-text/round2/releases/cn-text-ecb74813f733f84b62389770/training/native_audit.json)

## 发布与清理

正式包已通过四个监督分区和 GNA SQLite 读取。仓库保留采集、检验和重建代码以及汇总统计。[正式训练视图](E:/Kurumi/artifacts/cn-text/round2/releases/cn-text-ecb74813f733f84b62389770/training/frozen.json) · [覆盖统计](cn_text_current_stats.json)
