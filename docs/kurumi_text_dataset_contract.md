# Kurumi M3 新闻与公告数据契约

M3 使用沪深北 M2 V3 的同一结构化发行版和监督清单。文本通过 NumericTextDataset 接入。与已冻结的 M2 训练视图、各分区覆盖、质量及存储体积实测见当前报告。 [当前发布报告](cn_text_current_report.md) · [轻量统计](cn_text_current_stats.json)

## 时点与主体

每个索引行保存 sample_id、instrument_id、issuer_id、asof_utc、历史行业和分区。所有引用要求文档的 available_at 不晚于 asof_utc。只有日期的首发材料从出版地次日零时可用。境外来源以 `date@IANA 时区` 记录原刊时区，境内来源使用上海时间。出版目录与原页日期冲突、只有标题或无法确认原页版本的记录须另行核实。新版定期报告和经济数据按实际可用时点依同一版本组更新。公司事实必须匹配样本发行人及证券。

行业证据可按样本当时的申万版本与代码匹配。启用 `--observed-industries` 时，清单另外固定证监会历史行业表，文本索引保存独立的 `observed_industry_key`。仅使用预测日已公开的季度分类，并用当日证券代码、证券和发行人关联。下一期分类公开后，上一期映射到期。较晚修订的附件和无法辨认的行业归属均须排除。国家统计局行业事实使用原发布表具体类别和期次，行业目标与证监会历史代码逐项核验。

| 新闻类别 | 样本关联 | 最长参考窗口 |
| --- | --- | --- |
| 公司 | 风险、合同、经营、业绩或交易的披露角色须与样本相符 | 一般 12 日，经营 24 日，重大变更 45 日 |
| 行业 | 行业供需、价格、政策和产能按历史归属匹配 | 数据 12 日，政策 28 日 |
| 市场 | 沪深北适用的交易制度、上市监管或实际资金变化 | 资金 3 日，制度 21 日 |
| 宏观 | 全国性的增长、信用、物价、就业、贸易和可核实政策 | 数据 23–26 日，货币政策 30 日，财政 35 日 |
| 其他 | 有明确国内贸易、行业供应链或跨市场传导路径的事件 | 12 日 |

市场事实须具备可核实的经济内容。政策材料按实际适用范围关联。公司经营按发行人关联，交易对手只在同一事实确立其参与关系时关联。产业事实须描述行业范围内的供需、成本、价格、产能或政策。来源具名的预测保留表述中的主体和不确定性。公告按事件 30 日、定期披露 180 日选择可用版本。

## 金融事实与物理格式

- documents 按年保存共享事实块，每行包含证据版本、原始来源、公开可用时间、主体、事实原始位置及原生 token 成本。布尔数组 usable_facts 标记可选证据。semantic_keys 区分事实内容，event_keys 依据可核实的版本组、期次及事件线索归并事件。修订与进展保留各自的事实及可用时点。新闻与公告可共享事实键。完全重复的事实在联合输入只出现一次。
- sample_text_index 按月保存文档版本及具体事实序号。数值输入、选择、收益标签、有效性掩码、分区和采样权重仍由原数值数据与冻结清单提供。
- 同一来源内可合并连续事实重复的主语、表头和上下文，保留可解读的金额、单位、方向、期间、因果、置信措辞和关键限制。语言改写须核对数字与条件，并降低原生 token 成本。证据版本和每项事实的可用时间随引用保留。
- `cn-m3-event-fusion.v1` 从样本已选中的证据构建事件段。公司事件使用发行人、证券、合同标的与金额、财报期间或同时发表且相同的经济陈述确认关联。市场与行业背景使用当日适用范围、政策名称或相同期次与数值。合同条件、收入确认、同比基数和预计状态随原出处保留。修订、预告与原公告各自维持有效时点。每段可由索引中的原文版本和事实序号重新构建。
- `cn-m3-event-fusion.v2` 对一至两天内的报道使用同一证券的明确交易日期和陈述、具名合同及确切金额，或同一统计指标与期次的数值确认事件。合并的晚发材料带原刊日期。完全相同且不依赖相对日期的完整事实句只入模一次。表格压缩保留单位、审计状态、数值及列的比较关系。
- 跨模态去重要求发行人、币种、具体报告期和模型看到的数值一致。支持部分年度单项财务指标、同一报告期的资产负债项目及同日精确收盘价。带同比、原因、条件、趋势和期间比较的事实继续参加选文。
- 新闻和公告以事件重要性、主体相关性、时效、新增信息及原生 token 成本分配联合预算。每路上限为 1,024 个原生 token，合计上限为 1,840。v2 用旧版已选事实复算逐样本联合原生容量，保留仍适用的公司及公告事实。缺少同类证据时，允许用已核实的公司、行业或外部事件换出一条较低优先级的市场或宏观背景，原有类别仍保留。新版复算成本超过预算时可用受控的旧版渲染，逐行标记 `retain_v1_rendering`。冻结视图再以 Karpo 实际编码逐样本复核。
- manifest.json 固定数值发行版、样本清单、Karpo tokenizer、各表和冻结视图。机器可读的覆盖、迁移、固定事实审阅、事件与新增来源贡献与正式版本一起保存。supervised_slices.parquet 提供按监督分区、年份、历史行业和证券分组的覆盖。冻结视图的 text_manifest_sha256 与正式清单的 audited_candidate_manifest_sha256 一致。正式清单另行固定冻结文件本身的散列。

## 研究组与冻结视图

| 条件 | 训练输入 | 主验证、校准及测试 |
| --- | --- | --- |
| G0 | 结构化 | 结构化、新闻和公告 |
| GN | 结构化、新闻 | 结构化、新闻和公告 |
| GA | 结构化、公告 | 结构化、新闻和公告 |
| GNA | 结构化、新闻和公告 | 结构化、新闻和公告 |

G0 和 GNA 保留无文本推理诊断。M3 冻结视图复用 M2 V3 的 60,000 条训练和 3,000 条验证样本。原始 Parquet 逐字节保留。文本是仅按 sample_id 关联的独立输入。Karpo 的状态、三个七选项决策分支、Readout 及 8,192 token 的 packing 继续使用 M2 V3 的实现。原有 1、5、20 日标签和验证时间隔离随训练视图生效。

GA 和 GN 各自渲染本组可见事实。联合输入允许将两侧属于同一事件的事实合入一个段落，新闻与公告的贡献依据入选证据引用计算。冻结版为联合输入保存独立的新闻和公告渲染列。相同事实压缩与事件细节统计固定样本和原生 tokenizer 后比较，覆盖率依正式时点索引实际引用计算。

## 本机读取与生成训练迁移包

从新闻公告分支运行。使用安装在本机的 Karpo 原生源码及 CPU 依赖。

~~~powershell
$pythonM3 = 'E:/quant/.venv/Scripts/python.exe'
$textM3 = 'E:/Kurumi/artifacts/cn-text/round2/releases/cn-text-ecb74813f733f84b62389770'
$numericM3 = 'E:/QuantData/numeric/cn-612cc6625177eb8619e452f4f1de659a6177c0c449deb0c721c38b6f020172e3'
$m2M3 = 'E:/Kurumi/artifacts/m2/m2-v3-60k-ready'
$poolM3 = 'E:/Kurumi/artifacts/cn-efficiency-v3/final/pool'
$tokenizerM3 = 'E:/Kurumi/artifacts/karpo-b8e6fd7'
$env:PYTHONPATH = "$PWD/src;E:/Kurumi/artifacts/cn-text/runtime;E:/Kurumi/artifacts/karpo-runtime;E:/Kurumi/artifacts/efficiency-runtime;E:/Kurumi/reference/karpo-decision/src"
$env:TOKENIZERS_PARALLELISM = 'false'
$env:OMP_NUM_THREADS = '1'
$argsM3 = @('--numeric', $numericM3, '--text', $textM3, '--m2', $m2M3,
    '--pool', $poolM3, '--tokenizer', $tokenizerM3, '--output', "$textM3/training")
& $pythonM3 scripts/prepare_cn_m3_view.py @argsM3 --export-group GN --export-to 'E:/Kurumi/artifacts/cn-text/exports'
~~~

正式视图随包提供 GNA 的 SQLite 和训练配置。可按需生成其他研究组的 SQLite。迁移到 GPU 训练机时使用选定组的 SQLite、配套配置及既有模型依赖。完整文本库用于检索和构造新视图。

公开来源正文可通过 scripts/acquire_cn_m3_public_news.py 和 scripts/acquire_cn_m3_cnfin_gaps.py 定向采集。cn_m3_facts 从已验证出版日的正文提取事实，cn_m3_qualify 按经济关系复核，cn_m3_enhance 迁移并压缩共享事实库，cn_m3_text_index 根据结构化时点重建索引。生成月索引前核对数值数据及共享事实分片。发布前运行 verify_cn_m3_text.py、review_cn_m3_enhancement.py、measure_cn_m3_events.py 和 seal_cn_m3_text.py。研究语料和训练包按来源使用范围留在本机。

授权财经网站正文可由 `scripts/acquire_cn_m3_cnopendata.py` 按日下载并核对回执，密钥从终端隐藏输入。先完成下载、日期、来源、主体和有效事实复核，再用 `scripts/seal_acquisition.py` 记录本轮来源清单并通过 `scripts/merge_acquired_cn_m3.py` 合并证据。用 `cn_m3_text_index --event-fusion` 创建新版索引。 `scripts/audit_cn_m3_fusion.py` 核查冻结样本的事件细节及来源合并。原生编码支持通过 `--audit-only` 重新启动，复核输入散列和已处理样本顺序后继续。

批量公共发布目录由 `scripts/acquire_cn_m3_csrc_industry.py` 与 `scripts/acquire_cn_m3_nbs_industry.py` 采集。对应的 `parse_cn_m3_*` 工具从原始附件生成历史行业表和逐行业事实。境外交易与公司原页证据经 `scripts/stage_cn_m3_bulk_evidence.py` 复核，输入为原发事实回执及已核验的段落表。合并已封存的采集结果后，用 `cn_m3_text_index --dated-event-fusion --observed-industries <行业表>` 重建更新。 [证监会历史分类](https://www.csrc.gov.cn/csrc/c100103/common_list.shtml) · [国家统计局发布目录](https://www.stats.gov.cn/sj/zxfb/)
