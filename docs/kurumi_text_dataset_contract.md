# Kurumi M3 新闻与公告数据契约

M3 使用沪深北 M2 V3 的同一结构化发行版和监督清单。文本通过 NumericTextDataset 接入。与已冻结的 M2 训练视图、各分区覆盖、质量及存储体积实测见当前报告。 [当前发布报告](cn_text_current_report.md) · [轻量统计](cn_text_current_stats.json)

## 时点与主体

每个索引行保存 sample_id、instrument_id、issuer_id、asof_utc、历史行业和分区。所有引用要求文档的 available_at 不晚于 asof_utc。只有日期的历史文章和公告，从上海当地次日零时可用。出版目录与原页日期冲突、只有标题或无法确认原页版本的记录须另行核实。新版定期报告和经济数据按实际可用时点依同一版本组更新。公司事实必须匹配样本发行人及证券。行业证据按样本当时的申万版本与代码匹配，行业缺失的样本仍可使用可核实的公司和全国证据。

| 新闻类别 | 样本关联 | 最长参考窗口 |
| --- | --- | --- |
| 公司 | 风险、合同、经营、业绩或交易的披露角色须与样本相符 | 一般 12 日，经营 24 日，重大变更 45 日 |
| 行业 | 行业供需、价格、政策和产能按历史归属匹配 | 数据 12 日，政策 28 日 |
| 市场 | 沪深北适用的交易制度、上市监管或实际资金变化 | 资金 3 日，制度 21 日 |
| 宏观 | 全国性的增长、信用、物价、就业、贸易和可核实政策 | 数据 23–26 日，货币政策 30 日，财政 35 日 |
| 其他 | 有明确国内贸易、行业供应链或跨市场传导路径的事件 | 12 日 |

普通市场涨跌和评论、非中国数据的国内误分类、公司经营对整个行业的外推、陈述旧规则的文字及纯预测不计入广义新闻覆盖。政策材料按实际适用范围关联。公告按事件 30 日、定期披露 180 日选择可用版本。

## 金融事实与物理格式

- documents 按年保存共享事实块，每行包含版本、出处、最小时间和主体信息及事实、去重键与原生 token 成本。选入模型的金额、单位、期间、事件状态和限制条件在同一可解释事实块内。正文来源标识留在共享表。
- sample_text_index 按月保存文档版本及具体事实序号。数值输入、选择、收益标签、有效性掩码、分区和采样权重仍由原数值数据与冻结清单提供。
- 对同一主体的同一事实去重。公告中的单一年度财务量只有在同一报告期、币种、数值和发行人都与当时可用的结构化快照一致时才去掉。带同比、原因、条件和期间比较的内容继续参加选文。
- 一般新闻目标预算为 235 个原生 token。重大公司新闻和公告的上限分别为 860 和 1,000，合计以 1,600 为限。只有完整事实块能进入模型。此前已纳入且仍时点有效的高价值公司事实优先参与选择。GNA 从新闻输入移除公告已经承载的同一事实。
- manifest.json 固定数值发行版、样本清单、Karpo tokenizer、各表和冻结视图。机器可读的覆盖、迁移和质量结果与正式版本一起保存。冻结视图的 text_manifest_sha256 与正式清单的 audited_candidate_manifest_sha256 一致。正式清单另行固定冻结文件本身的散列。

## 研究组与冻结视图

| 条件 | 训练输入 | 主验证、校准及测试 |
| --- | --- | --- |
| G0 | 结构化 | 结构化、新闻和公告 |
| GN | 结构化、新闻 | 结构化、新闻和公告 |
| GA | 结构化、公告 | 结构化、新闻和公告 |
| GNA | 结构化、新闻和公告 | 结构化、新闻和公告 |

G0 和 GNA 保留无文本推理诊断。M3 冻结视图复用 M2 V3 的 60,000 条训练和 3,000 条验证样本。原始 Parquet 逐字节保留。文本是仅按 sample_id 关联的独立输入。Karpo 的状态、三个七选项决策分支、Readout 及 8,192 token 的 packing 继续使用 M2 V3 的实现。原有 1、5、20 日标签和验证时间隔离随训练视图生效。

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

公开来源新增正文可用 scripts/acquire_cn_m3_public_news.py 定向采集。cn_m3_facts 从已验证出版日的正文提取事实，cn_m3_qualify 按经济关系复核，cn_m3_text_index 根据结构化时点重建索引。重新生成月索引前核对已使用的数值数据及共享事实分片。旧版全文迁移期间运行 verify_cn_m3_text.py、review_cn_m3_text.py 和 seal_cn_m3_text.py。研究语料和训练包按来源使用范围留在本机。
