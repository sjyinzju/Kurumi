# Kurumi 沪深北新闻与公告数据契约

## 数值锚点与实验条件

文本发布绑定 E:/QuantData/numeric/cn-612cc6625177eb8619e452f4f1de659a6177c0c449deb0c721c38b6f020172e3，状态 NUMERIC_READY。数值发布清单 SHA-256 为 b5dedb67575a45fa2203a7bac4f11ad785c1e271c187cceb1eaba8f043336637，监督样本清单 SHA-256 为 5e2052486bd1cef072135aa26f4e23ae017616ee613be4e41184d9aec2b80b5f。构建逐个核实样本分片和身份映射哈希。样本从 2015-01-05 到 2026-06-30，采集请求从 2014-07-09 开始。

原包所有候选样本均有索引，训练继续使用 NumericDataset.iter_sample_ids 的监督清单。按 sample_id、instrument_id、issuer_id 和真实 asof_utc 绑定。1、5、20 日三题七选项、60 日窗口、标签、掩码和时间切分由原加载器提供。2026 年 7 月只用于数值标签兑现。默认沿用严格时点行业配置。行业关联使用历史分类版本及行业代码。使用训练扩展行业版本时需按相同配置重建受影响的文本选择，验证、校准和测试沿用严格版本。

| 研究组 | 收益训练输入 | 验证、校准和主测试 |
| --- | --- | --- |
| G0 | 无新闻和公告 | 新闻与公告 |
| GN | 新闻 | 新闻与公告 |
| GA | 公告 | 新闻与公告 |
| GNA | 新闻与公告 | 新闻与公告 |

G0 和 GNA 保留无文本评价诊断。训练及推理条件分别记录。G0 和未启用或缺正文的槽统一使用中性占位符。GN 和 GA 分别读取各自时点有效的事实。联合输入先应用两路各自的选文，再从新闻中移除已有公告承载的同一主体事实。所有分组复用监督样本和调用方的采样顺序。辅助训练如使用原文，须单独限制训练时间并按来源文档分组。基座记忆历史的风险继续沿用数值契约独立登记。

## 原件、公开时点和归属

按发布地解释可信时钟。巨潮原版 PDF 和沪深交易所附件的归档日期需与索引公开日期一致。索引内为上海当地零点的公告时刻按日期精度处理。只知日期 D 时从上海 D+1 00:00 开始可用。上海证券报、中国证券报、证券时报、证券日报以原出版者固定版次的日期为依据。证券时报移动版核对文章 ID、版次路径和文章公开日。目录与文章正文 JSON 共同证实晚于版次的公开日时，按核实的文章日期处理。统计局使用原文章发布字段或版面时间。原件下载时刻独立记录。缺少有效公开时刻、归档一致性不足、正文冲突无法确定时间的记录留供审计。入样要求 available_at <= asof_utc。

按日验证来源证券代码与上市区间。用冻结历史表处理代码切换、北交所归档别名和退市历史。公司新闻用同一完整句或可证实的承接上下文识别主体，也保留被处罚、被起诉、交易对手和担保等有明确语义角色的证据。相同简称在同一天匹配多家时保留待解析。独立陈述的多公司事实按发行人拆选，共享全文。命名主体的日期化披露和明确的股权共同风险可保留对应事实。例行投票人数片段让出预算给实质性表决与经济结果。统计局归为宏观背景。市场版和明确点出历史行业的报道可作为背景。单样本最多选一条背景新闻。明确是发行人原样披露的正文归入公告。媒体写作与分析保留在新闻。

发行人公开资料确认的媒体简称沿用冻结证券的有效日期区间。行业词组中的同名片段按句中用途判断。 [农业银行历史年报目录](https://www.abchina.com/cn/AboutABC/investor_relations/report/am/default_2.htm)

以相对样本本地日的自然日差计算窗口。公司新闻差值为 0 至 6 日，行业、市场和宏观为 0 至 2 日，事件公告为 0 至 29 日，定期报告为 0 至 179 日。先过滤关联、窗口和公开时点，再选当时可见版本。深交所历史目录的零点占位按日期精度处理，原字段写入来源回执。同报告期纳入同一版本组。同一可用时点依次优先使用已发布更正、完整报告和官方原件。单独发布的更正、补充、澄清和进展作为有单独时钟的公告保留。事件公告优先占用预算，剩余预算按可用时间纳入各报告期未重复的事实。

正式报告使用「一季度」「第一季度」或「第1季度」等标题写法时，仍按同一报告期组织。审议、延期及更正通知继续使用公告时点和事件窗口。

## 清洗与原生输入

PDF 按全页提取并保留原页边界。网络流超过 8 MiB 后转入非系统盘临时目录，完整提取和收据核验结束后立即删除。项目已有 PDF 在正文或缺口收据写入并重读后逐份删除。原件哈希、提取版本和处置状态进入收据。HTML 和原版文章 JSON 在内存提取，保留章节、段落、表格行列和脚注。上海证券报旧页出现已核实的表格闭合错误时，核对原版标题和日期后从出版者划定的正文区间恢复表格和后续段落。正文用 UTF-8 内容哈希归并为单一文本对象。时点相近的转载在同一通道按发行人事实键去重，金额、否定、条件、更正和进展差异进入各自的事实键。联合输入按同一事实键去掉两路重合片段。

部分提取的 PDF 保留 `partial` 状态及未核实页清单。其完整事实可从同一连续可读页区间选取，证据偏移、主体和时点逐项验收。同页断行的报告期间和金额短语可依据连续字符区间复原。带序号或“其中”前缀的财务行保留印刷的单位和列标题。受损页、跨越受损页的拼接及依据不足的 OCR 内容留供审计。短篇公司新闻在标题和正文共同确认同一企业时保留有直接事实或明确承接关系的段落。同段中各公司明确引述的独立事实按公司选段。并列主体共享显式共同结果，交易对手或股份标的保留实际关系。引用公司披露时保留诉讼影响的计量条件、拟议交易的生效条件、业绩修正方向和激励考核期间。

模型证据须具有可核实的来源标题。原刊标题缺失时，可对照同一出版者公开的同稿正文恢复标题，并把标题出处及对应原页哈希写入原件收据。可用时点继续按实际引用的原刊核验。

扫描公告的文字可按同一原件哈希逐页与原图校对。正文收据记录原件、页图、识别语言模型与校对后的正文哈希，并保留来源 URL、页码和公示时点。相邻页都经过校对且确有连续的余额金额或报告期间时，可保留跨页的整句及起始页与原文偏移。校对读回后清理页图和重复草稿。

同一证据保存完整原句、字符偏移和页码。定期报告优先保留可靠的币种、单位、期间与表格行，以及经营解释和公司变化。更正、补充、终止、进展与原事件只有在同发行人和同公告主题可核时链接。独立审阅从原文抽取主要会计行和披露事实，在同一文档与样本上对照原方案、保守方案和压缩方案。分档收益、未来波动和真实标签均不进入选文。

新闻和公告各有 1,024 个独立的 Karpo 原生 token 预算，计入标题、来源、公开时间、栏目标题与分隔。完整的事实单元和必要承接句一起保留。剩余预算可改选同篇较短的完整事实，片段序号与正文半开区间同时可追溯。背景新闻优先保留经济事实、主要解释和风险条件，520 token 为可省略叙述的选文目标。标题和开头核实报道主体时，订单归给实际获得订单的一方。构建时复核实际渲染的 token 数。三个期限共用一个数值与文本上下文。超出完整三题上下文时显式报错。数值模板的既有调用仍支持原占位符。

## 物理表

| 表 | 粒度和主要字段 |
| --- | --- |
| documents | 按发布年份分区。每行一个 doc_version_id，保存 doc_id、原生来源 ID、URL、原始时间、available_at、retrieved_at、精度、来源证据、raw_hash、raw_file_state、body_hash、提取状态和版本关系。original_version_id 连接来源版本，body_owner_ref 指向共享正文的登记行。evidence_issuer_id 和 evidence_keys 标识入模的公司事实。input_spans 保存全文半开字符区间与页码，input_parts 保存对应渲染片段。event_thread 和 related_prior_event 登记主题关系。 |
| document_entities | 按文档公开年份分区。保存 doc_version_id、entity_type、entity_id、关系及匹配方法和历史映射版本。 |
| sample_text_index | 按样本月分区。保留全部原样本键、当日时钟及历史身份。news_refs 和 announcement_refs 指向具体版本，news_parts 和 announcement_parts 指明对应事实子集，空子列表使用该版本已选片段。记录各路 token 成本、状态和 selection_hash。 |
| gaps | 独立记录空正文、下载或解析失败、历史上市区间不符和可重取的来源参数。 |
| texts | 路径由 manifest 的 body_store 指定。body 按清洗后全文 SHA-256 存储 UTF-8 文本，originals 按原文件 SHA-256 存储可复核的提取状态、方法和全文哈希。 |
| coverage | 每个发生过的来源请求、归档版次或外部权限检查一行。包含 query_status、分页完成标志、返回数、正文成功数、缺正文、下载失败、解析失败、原因和收据路径。声明范围与实际观察到的公开日期分别保存。 |
| manifest.json | 固定数值包及监督清单、文本版本、源码和处理规则版本、Karpo 编码器及 tokenizer 哈希、来源范围、文件 SHA-256 和实验条件。 |

覆盖可证明且窗口内有合格文本时用 present，覆盖可证明且窗口内无合格文本时用 empty。采集范围尚有缺口但窗口内有可用文本时用 partial，无可用文本且来源建设不足时用 unavailable。查询返回零条和分片失败分别留在 coverage 中。样本缺源、解析和下载状态仅出现在审计字段。验收以最终入模并匹配样本发行人的证据为准，按原监督清单及各 split 固定分母分别计算。采集目录的独立原件分母和未取得分区单独报告。发布结果见 acceptance.json。

原件哈希用于来源追溯。正文对象、提取收据、样本引用、时点和主体校验支持离线验收，重新采集会校验已保存的正文。项目结构化源档案沿用只读访问方式。当前发布沿用正式目录，修订号以 manifest 内的 `text_version` 为准。构建先写同级暂存分片，校验后持短写锁整体切换。按月依赖摘要保留可复用的索引分片。中断时可用 `--resume-stage` 指向同级临时构建目录，逐月核对依赖摘要和文件哈希后续建。原生缓存按完整渲染请求、样本、数值版本、分组和编码版本命中。真实源正文用于本地研究，发布代码和小型说明时保留供应方与原出版方的使用条款。

## 复现与训练接入

从新闻分支工作树执行。以下命令使用本机已有的 Karpo 源码、tokenizer 和依赖目录。`capture` 与 `round2/capture` 保留来源目录和收据。已有正文在 `round2/texts` 内，复用时核对全文哈希。来自独立结构化项目的来源台账和文本快照以只读方式读取。当前修订、统计和数据位置登记在当前报告。 [当前发布报告](cn_text_current_report.md)

~~~powershell
$taskText = 'E:/Kurumi/artifacts/cn-text'
$anchorText = 'E:/QuantData/numeric/cn-612cc6625177eb8619e452f4f1de659a6177c0c449deb0c721c38b6f020172e3'
$karpoText = 'E:/Kurumi/artifacts/karpo-b8e6fd7'
$pythonText = 'E:/quant/.venv/Scripts/python.exe'
$textDirectory = "$taskText/round2/releases/cn-text-ecb74813f733f84b62389770"
$env:PYTHONPATH = "$PWD/src;$taskText/runtime;E:/Kurumi/artifacts/karpo-runtime;E:/Kurumi/artifacts/efficiency-runtime;E:/Kurumi/reference/karpo-decision/src"
$env:TOKENIZERS_PARALLELISM = 'false'
$env:OMP_NUM_THREADS = '1'
$archiveText = @('--capture', "$taskText/round2/capture", '--prior-capture', "$taskText/capture")
$numericTextSources = @('--project', 'E:/Kurumi', '--external-sources', 'E:/QuantData/numeric/.build-cn/sources',
    '--prior-text', 'E:/Kurumi/artifacts/cn_numeric_followup/expanded-sources-20261125/issuer_reports_pit/issuer_reports_pit.parquet')
$workText = "$taskText/.verify-current"
New-Item -ItemType Directory -Force -Path "$workText/temp" | Out-Null
$env:TEMP = "$workText/temp"
$env:TMP = $env:TEMP
$sourceTextAudit = (Get-Content -Raw -LiteralPath "$textDirectory/manifest.json"|ConvertFrom-Json).source_audit
$priorManifest = (Get-FileHash -Algorithm SHA256 -LiteralPath "$textDirectory/manifest.json").Hash.ToLowerInvariant()
$stagedText = & $pythonText -m kurumi.cn_text_index --numeric $anchorText @archiveText @numericTextSources --tokenizer $karpoText --previous $textDirectory --output "$taskText/round2/releases" --cache "$taskText/round2/current-cache" --source-audit $sourceTextAudit --stage-only | Select-Object -Last 1
& $pythonText scripts/verify_cn_text.py --numeric $anchorText --text $stagedText --tokenizer $karpoText --output "$workText/verify.json" --cache $workText
& $pythonText scripts/publish_cn_text_update.py --current $textDirectory --staged $stagedText --expected $priorManifest --verification "$workText/verify.json" --output "$workText/publication.json"
~~~

增量采集使用 `scripts/acquire_cn_text_gaps.py`。队列在完整定期报告和重要事件间轮转，随后处理其余已知目录。`--numeric` 按固定监督母集的真实无公告日期估计可补足样本，`--priority-samples` 接收冻结清单。排序依次使用冻结样本可补足数、历史缺口及已知原件体积。可选试采数量由调用方指定，默认范围按已知来源收据续跑。巨潮跨日期区间发现页码重置时按日期拆分。沪深交易所目录使用 `scripts/acquire_cn_exchange_text.py`，上交所目录用于定位公告原件。证券时报使用 `kurumi.cn_text_sources STCN-paper --mobile-editions` 读取官方移动版，其他报纸读取原始电子报。

`scripts/acquire_cn_sina_reports.py` 补充新浪定期报告存档中的可读原文。默认使用年报，`--periods zqbg yjdbg sjdbg` 可补采半年度及一、三季度报告。存档日期、证券、报告期及修订标记与巨潮目录匹配，另核对正文封面、发行人和财务报表。按日期精度时点入库，翻页依据实际文档 ID 检测重复。结构化 HTML 与预排版文字沿用同一正文对象和收据存储。

`scripts/acquire_cn_eastmoney_disclosures.py` 用东方财富公开正文镜像补齐巨潮目录中的缺口。公告标题含修订后缀、证券和日期需与巨潮独立匹配。完整正文的每页核对公告标识、标题、证券、日期、页数与重复页，收据保留按序页哈希。仅有日期的公告从次日起可用。

`scripts/acquire_cn_sse_supervision.py` 按历史区间分页读取上交所公开的监管措施和问询函。以目录证券代码和同一交易所的原件地址关联发行人。按目录日期、内容管理更新时间和可验证的网页归档日期取较晚日，从次日起可用。旧版封装 PDF 校验首尾边界，保留原 PDF 与传输字节的哈希。空网页和正文未核实的 Word 目录导出保留来源地址和缺口。附件返回验证页时登记该状态，来源连续失败后从已核验回执暂停。

`kurumi.cn_text_sources ECONREF-paper` 可读取《经济参考报》历史电子报。版面与文章使用同日的出版社归档，原文核对标题、可见发布日期和正文节点，按日期精度次日起可用。带有跨版提示的正文保留可读内容和续版标识，状态为 `partial`。同日报社网页的全文可核对首版、续版及作者后入库。`scripts/acquire_cn_econref_companions.py` 按原文指定的版面补采。加 `--reconcile-known-editions` 从已核对版面恢复跨版全文，要求同日首尾有唯一的双向续版标记、完整句组和共有文字。收据按原版顺序保存两页原文及正文的哈希。

`scripts/acquire_cn_cnfin_archive.py` 从新华财经公开的月度网站地图读取股市及产业频道。归档地址、可见日期与原页元数据相符后保存正文和原页哈希。归档修改日与发布日不一致的正文留待核实，同日时间证据存在差异或只有日期时，从次日起可用。采集可按月续跑，直接复用通过校验的正文。 [新华财经网站地图](https://www.cnfin.com/sitemap/xml/sitemap-index.xml)

`scripts/acquire_cn_yicai_editions.py` 读取第一财经日报公开电子报的逐日目录。公司密钥、资本和产业版面优先补采，其他新闻版面沿用同一队列。按报纸文章逐份核对目录版面、原版地址、标题及可见日期，只保存正文和校验收据。按日期精度从次日起可用。 [第一财经日报历史版面](https://www.yicai.com/epaper/m/201910/09/node_A01.html)

公司新闻中的法定公司名称按完整后缀识别，并列签约按实际当事方共享。证券简称同时是行业词时，以全称、证券代码或明确的公司披露语境核对主体。句组拆分无法确认各自当事方时，使用完整原段判断主体。具名的认购规模、同一公司利润来源和明确宣布的业绩预计修正保留原句与条件。

同一公开时点有不同定期报告时，较近报告期优先。定期报告在原有预算内优先保留列标题完整的分季度比较表。多个表共享同一个印刷单位时，后表沿用该单位和自己的比较列，前表各行可单独选入。年报的增减列标题跨行时，用印刷百分号或两个可复算的原始行核实列位置，再合并表头。其他有效经营解释继续参与选段。
对同页连续排版的 PDF 公告，使用原页偏移恢复跨行的完整句子。并保留实际赔付对象、条件、期限及金额上限，以及持股和转让的当事方与比例。

完整性验收核对全文哈希、历史收据、证据偏移、逐月样本键和时点、通道预算、原生加载及缓存重放。覆盖比较用固定监督分母，另验 V3 及实际冻结清单。`scripts/measure_cn_text_update.py --progress` 可保存逐年结果，续跑前核对清单、覆盖口径和提取规则的哈希。新增信息规则估计与独立语义审阅分别登记。固定事实对照使用 `scripts/review_cn_text_update.py --fixed-statistics docs/cn_text_current_stats.json` 中的原始锚点指纹。

~~~python
from kurumi.encoding_cache import EncodingCache
from kurumi.karpo_numeric import KarpoNumericEncoder, packed_logits
from kurumi.text_dataset import NumericTextDataset

data = NumericTextDataset(numeric_directory, text_directory)
encoder = KarpoNumericEncoder.from_checkpoint(tokenizer_directory)
cache = EncodingCache(cache_directory, touch_interval_seconds=60)
batch = data.load_research_batch(sample_ids, group="GN", phase="train")
plans = data.plan_batch(encoder, batch, cache=cache)
logits = packed_logits(plans, packed_backbone, backbone, readout, device)
labels, mask = batch.supervision.as_torch(device)
~~~

可用 iter_sample_ids 从原监督清单取样，再按研究所选时间和共享顺序组成批次。NumericTextDataset 按月份读取样本引用，按年份批取正文片段并复用进程内缓存。确定性选段按内容、主体、可用时间和规则版本缓存。样本编排对新闻和公告分别按各自候选复用选择结果。训练可按实测 token 长度组批，交给原生 pack 无 padding 打包。磁盘编码缓存键包括样本 ID、真实渲染请求、数值版本、分组、模板、原生编码器、tokenizer、长度、运行库和序列化格式。CPU 验收核对 Readout、mask 和标签。训练使用 Packed 与 Readout 正向和反向，参数变化后重新计算受影响模型状态。

## 后续数值包迁移

样本键及其证券、发行人、截点和行业规则继续一致时，在明确核对优化包后传入 TextIndexMigration()，使用原索引稳定键连接。数值包保留子集时复用同一方式逐批连接。样本键变化时提供 TextIndexMigration(old_sample_id_by_new_id=...) 的显式新到旧映射。加载时验证实际证券、发行人、截点和历史行业。因输入截点或选文规则变化的样本需要重建对应索引。原件、正规正文和无关样本引用可继续复用。完整编码缓存由当前数值版本及请求内容决定，模板或数值内容有变化时使用新键。
