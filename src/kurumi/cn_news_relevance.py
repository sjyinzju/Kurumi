"""Identify financial facts with specific enough exposure to be relevant at an A-share anchor."""

from __future__ import annotations

import re
from collections import defaultdict
from dataclasses import dataclass
from datetime import date

from .cn_text_corpus import article_title_key, evidence_spans
from .cn_text_facts import normal_literal

SCOPE_ORDER = ("company", "industry", "market", "macro", "other")

WINDOWS = {
    "company": 12, "company_operating": 24, "company_strategic": 45,
    "sector_data": 12, "sector_policy": 28, "market_flow": 3, "market_rules": 21,
    "national_output": 26, "prices": 23, "pmi": 24, "national_credit": 24,
    "employment": 24, "external_trade": 24, "monetary": 30, "fiscal": 35, "external_shock": 12,
}

NUMERICAL = re.compile(
    r"[+\-−]?[0-9][\d,.，．]*\s*(?:[%％]|个?百分点|个基点|亿元|万亿元|万?吨|万?辆|万?台|"
    r"万?股|万?桶|万?千瓦|万?件|人民币|亿美元|美元|万元|元[／/每]|万?平方米)"
)
METRIC_ACTION = re.compile(
    r"同比|环比|较上|高于|低于|增加|减少|下降|下滑|回落|走高|缩小|扩大|"
    r"增长|上升|上涨|下跌|降至|升至|创下|达到|净流入|净流出|新增|提高|下调|上调|下修|上修|"
    r"报(?:价|收|在)|(?:总额|规模|总量|数量|金额|余额|利率|产量|开工率)(?:为|达|共|约|分别)"
)
IMPLEMENTED = re.compile(
    r"决定|正式(?:发布|实施|生效|施行|启动|批准|开通|设立)|印发|公布|发布|出台|批复|"
    r"实施|执行|(?:将|已|开始|首次)(?:施行|启动|收取|放宽|取消|调整|禁止|暂停|恢复|纳入|下调|上调)|"
    r"自.{0,27}(?:日起|起)[，,]?\s*(?:实施|执行|生效|下调|上调|暂停|启用|恢复)|"
    r"收紧|(?:首次|新设|新建|新投产|完成|终止|暂停|复产|停产)|"
    r"起征|免征|加征|退税|减产|限产|停产|提价|降准|降息|加息|升息|下调|上调|调高|调低"
)
POLICY_DETAIL = re.compile(
    r"适用|适用于|不得|不再|上限|下限|比例|期限|范围|门槛|标准|规定|取消|禁止|只允许|"
    r"纳入|豁免|暂停|恢复|新设|征收|补贴|降准|降息|加息|扩围|停产|复产|限产|减产|"
    r"增产|减免|限额|配额|额度|公开征求意见|明确.{3,40}(?:应|须|需)|删除|降低|提高"
)
SECTOR_EFFECT = re.compile(
    r"(?:市场|行业|国内|全国|全球|中国|平均|主要|规模以上).{0,20}(?:成本|价格|产量|销量|"
    r"供需|需求|供应|产能|库存|消费|进口|出口|产值|景气|订单|采购|出货|预售|交付|"
    r"开工|投产|利润|收入|零售|运价|投标|报价|减产)|"
    r"出厂价|售价|指导价|执行价|订货量|价格指数|集采|招标量|总产能|产销率|销量|产量|"
    r"库存|供需|涨价函|供给不足|供应不足|终端需求|产能利用率|新增装机|限产|退坡|白名单|"
    r"运价|准入|出口税|进口税|增值税|关税|供给|征税|进口禁令|出口禁令"
)
DOMESTIC = re.compile(r"中国|我国|全国|国内|境内|人民币|内地|国家统计局|人民银行|国务院|财政部|海关总署|国家发展改革委|中央财政|央行")
CHINA = re.compile(r"中国|我国|境内|人民币|内地|国家统计局|人民银行|国务院|财政部|海关总署|国家发展改革委|中央财政")
FOREIGN_ONLY = re.compile(r"(?:美国|英国|德国|法国|欧元区|韩国|日本|澳大利亚|印尼|印度|加拿大|巴西|越南)(?:的|方面)?(?:经济|GDP|国内|CPI|PPI|PMI|就业|失业|央行|官方|制造业|银行)")
FOREIGN = re.compile(r"美国|美联储|英国|德国|法国|欧元区|欧洲央行|韩国|日本|澳大利亚|澳洲|澳联储|新西兰|印尼|"
                     r"印度|加拿大|巴西|越南|俄罗斯|泰国|墨西哥|阿根廷|瑞士|巴基斯坦|南非|沙特|土耳其|"
                     r"意大利|西班牙|马来西亚|新加坡|埃及|海外|全球")
NATIONAL_MACRO_REPORTS = {"NBS", "NBS-analysis"}
REPORTED = re.compile(r"数据显示|发布的|报告显示|统计显示|最新发布|初步核算|国民经济运行|初值|终值|调查结果|统计局|采购经理")
EDITORIAL = re.compile(
    r"免责声明|市场有风险|仅供参考|不构成投资建议|敬请关注|更多精彩|责任编辑|未经授权|"
    r"微信公众号|记者手记|历史复盘|盘点|估值建议|投资策略|明日股市|资金流向一览|"
    r"推荐关注|值得关注|把握机会|热点轮动|一图看懂|涨停复盘"
)
PREDICTION = re.compile(r"(?:分析人士|分析师|市场人士|机构|券商|投资者|多数人|普遍)(?:认为|预计|预期)|"
                        r"(?:分析师|研究员|经济学家).{0,14}(?:认为|预计|预测)|"
                        r"(?:调查的|受访)经济学家|大概率|或将|预计将|有望|可能会|或有|分析认为|此前预计")
EXPECTED_REPORT = re.compile(r"预计.{0,70}(?:CPI|PPI|PMI|GDP|利率|增长|下降)|"
                             r"(?:调查|普遍|受访|市场).{0,22}(?:预期|预测|预计)")
HYPOTHETICAL = re.compile(r"敏感性分析|估算|测算|假设|若.{0,35}(?:则|会|将|可能)|"
                          r"如果.{0,35}(?:则|会|将|可能)|我们的分析|按.{0,24}估计")
PURE_TAPE = re.compile(r"上证指数|深成指|沪指|创业板指|北证50|科创50|指数收盘|两市成交|涨跌家数|[涨跌]停[股板]")
SYSTEMIC = re.compile(r"A股|Ａ股|沪深(?:两市|交易所)|沪深北|境内(?:资?本市场|交易所)|资本市场|证券市场|上市公司|[沪深]港通|北交所|科创板|创业板|新三板")
MARKET_EVENT = re.compile(
    r"印花税|交易制度|涨跌幅(?:限制|规则)|熔断|交易(?:费用|费率|规则|佣金|改革)|"
    r"注册制|转板|退市(?:制度|规则|标准)|再融资|融资融券|减持(?:规则|新规|制度)|"
    r"上市(?:规则|规定|审核)|发行(?:制度|规则|改革)|暂停(?:转融券|融券|IPO|交易)|"
    r"互联互通|互换便利|入市|股票回购增持再贷款|股票回购增持贷款|期指.{0,5}(?:限仓|限制)|"
    r"降费|清算机制|结算备付金|ETF.{0,8}(?:扩容|纳入|开通)|交易经手费|保证金比例"
)
MARKET_CHANGE = re.compile(
    r"(?:证监会|(?:沪深|上海|深圳|北京)?(?:证券|期货)交易所|上交所|深交所|北交所|交易所|"
    r"国务院|人民银行|财政部|证券业协会|结算公司|金融监管总局).{0,34}"
    r"(?:正式|决定|发布了?|出台|印发|修订|调降|宣布|批准|启动|实行|实施|启用|开通|"
    r"同意|取消|暂缓|调整|公开征求意见)|"
    r"(?:自|将于|从).{2,22}(?:日|起).{0,8}(?:下调|上调|实施|施行|正式执行|生效|调整)|"
    r"(?:新规|新制度|修订后的规则|注册制改革).{0,20}(?:实施|生效|发布|扩大|启动|施行|明确)"
)
FRESH_RULE_IMPACT = re.compile(r"(?:新规|新制度|交易新政).{0,12}(?:实施满|实施后首|生效后首|施行以来)")
LIMITED_BOARD = re.compile(r"科创板|创业板|北交所|新三板")
NATIONAL_RULE = re.compile(r"全市场|沪深北|所有A股|所有上市公司|沪深.{0,6}(?:市场|交易所)|境内证券市场|全国证券市场")
OLD_RULE = re.compile(r"^(?:又如[，,]?)?(?:根据|依据|参照适用|按照|上述情形属于|对应).{0,135}(?:规定|规则|条|通知|解答)")
NARROW_MARKET_STORY = re.compile(
    r"房企|房地产企业|房地产行业|单一行业|医药板块|科技板块|退市公司落定|关注审计意见|"
    r"上市后首|个别上市公司|公司股票终止上市|前述公司的股票"
)
DATED_ACTION = re.compile(
    r"^(?:[“\"《（(]|[\s　]|据公开资料[，,])*"
    r"(?:(20\d{2})年)?(\d{1,2})月(?:(\d{1,2})[日号])?[，,、\s]*"
    r"(?=.{0,35}(?:宣布|发布|出台|决定|修订|正式|联名|取消|通知|成文|要求|已下调|已上调))"
)
ISSUER_ONLY = re.compile(r"该公司|本公司|该发行人|发行人申请|该企业|公司(?:年报|季报|业绩|表示|公告)|公司营业收入")
SYSTEM_SCOPE = re.compile(r"全市场|所有上市公司|境内发行人|行业内|沪深北|两市|股票交易|上市(?:规则|指引)|"
                          r"发行(?:规定|规范|规则|制度)|再融资(?:监管|规则|政策)|全体上市公司|上市公司.{0,12}(?:减持|回购)")
INVESTOR_FLOW = re.compile(r"北向资金|外资(?:净|连续)|外资机构.{0,20}A股|股票型ETF|中央汇金|国家队|中证金融")
RISK_IMPACT = re.compile(r"(?:连续.{0,5}(?:流入|流出|增持|减持)|净(?:流入|流出|申购|赎回)|增持.{0,15}(?:持有|ETF)|"
                         r"申购.{0,16}(?:ETF|金额)|认购.{0,12}ETF|(?:实际|累计)增持)")
MONEY = re.compile(r"存款准备金率|降准|降息|货币政策|政策利率|贷款市场报价利率|LPR|存贷款基准利率|基础货币|SLF|MLF|"
                   r"中期借贷便利|公开市场|再贷款|再贴现|融资成本|逆回购(?:利率|操作利率)|新设.{0,18}便利", re.I)
TARGETED_CREDIT = re.compile(r"科技创新和技术改造再贷款|煤炭清洁高效利用专项再贷款|保障性住房再贷款|"
                             r"设备更新改造专项再贷款|交通物流专项再贷款|碳减排支持工具|"
                             r"普惠小微贷款支持工具|支农支小再贷款|支小再贷款")
MONEY_CHANGE = re.compile(
    r"决定.{0,31}(?:降准|降息|利率|再贷款|再贴现)|(?:中国)?人民银行.{0,28}(?:上调|下调|设立|新增|增加|扩大|"
    r"调降|将.{0,9}下调|将.{0,9}上调|已于|宣布|决定)|(?:央行|人民银行).{0,20}(?:降准|降息|加息)|"
    r"(?:利率|准备金率).{0,14}(?:上调|下调|下行|调降|降至|提高至|上升至|降了|调整至|调到|维持在)"
    r".{0,17}(?:%|基点|百分点)|(?:新增|增加|下达|投放).{0,25}(?:再贷款|再贴现).{0,16}(?:额度|亿元|万亿元)"
)
FISCAL = re.compile(r"政府工作报告|中央经济工作会议|国务院常务会议|财政预算|财政赤字|赤字率|地方政府专项债|超长期特别国债|"
                    r"特别国债|全国财政|财政收支|财政政策|增值税|所得税|出口退税|全国一般公共预算")
INTERNATIONAL = re.compile(r"对华|中美|中欧|中国.{0,20}(?:出口|进口|供应链)|美国.{0,15}(?:芯片|半导体)|"
                           r"国际油价|石油输出国组织|欧佩克|OPEC|布伦特|霍尔木兹|俄乌|红海|贸易战|"
                           r"出口管制|贸易制裁|关税|公共卫生事件", re.I)
MECHANISM = re.compile(r"中国.{0,50}(?:出口|进口|供给|供应|成本|生产|订单|关税|需求|船舶|市场)|"
                       r"对华.{0,32}(?:关税|限制|出口|进口|禁令|制裁)|"
                       r"减产.{0,26}(?:油|煤|船|供|产量)|(?:红海|霍尔木兹).{0,45}(?:通航|运输|停航|运价|"
                       r"燃油|绕行|封锁|油轮|航线)|油.{0,24}(?:减产|供应中断|供给缺口|产量配额)")
EXTERNAL_EVENT = re.compile(r"禁止|禁令|暂停|取消|实施|认定|调整|改道|停航|封锁|延误|新一轮|"
                            r"出口管制|关税(?:率|上调|下调|生效)|配额|交付中断|供给中断|"
                            r"永久停产|停工|增加配额|减少配额|减产|限产|恢复供应|进口国增加")
SECTOR_LEVEL = re.compile(r"全国|国内|全行业|全市场|主要港口|行业平均|规模以上|国家(?:发展|统计|能源)|"
                          r"协会|研究院.{0,8}(?:公布|统计)|多个地区|主产区|行业|产业|行业协会|"
                          r"集中带量采购|集采|产业链|同类产品|供需缺口|进口(?:量|额)|出口(?:量|额)")
SECTOR_POLICY = re.compile(r"印发|征求意见|正式(?:实施|施行|生效)|将于.{1,20}(?:日起|起)(?:实施|执行)|上调.{0,20}(?:税率|关税)|"
                           r"下调.{0,20}(?:税率|关税)|发布.{0,15}(?:管理办法|规范|条例|文件|新规)|"
                           r"出厂价格执行|取消.{0,22}(?:配额|限制|补贴)|(?:新开|取消|暂停).{0,10}(?:集采|配额)|"
                           r"责令.{0,20}(?:停产|复产)|强制限产|公布.{0,10}(?:配额|关税|指导价)")
HISTORICAL_YEAR = re.compile(r"^[“”\"（(\s]*(?:(?:早在|回溯至|早于|追溯到|回顾)\s*)?(20[012]\d)年")
STRATEGIC_COMPANY = re.compile(r"重大资产重组|吸收合并|并购|股权收购|重大项目|战略投资|重大合同|新建.{0,20}项目|"
                              r"首次公开发行|破产重整|终止上市|控制权|停工停产|判决生效")
OPERATING_COMPANY = re.compile(r"业绩(?:预告|快报|修正|预计)|重大订单|签订|签署|在手订单|新增产能|营收|净利润|"
                              r"诉讼|行政处罚|中标|减产|扩产|停产|投产|收购|回购|股东减持")
CORRECTION = re.compile(r"澄清|更正|修订|修正|撤回|取消|终止|改为|恢复|最新进展")
REPORT_TOPIC = (
    ("pmi", re.compile(r"采购经理指数|(?<![A-Za-z])(?i:PMI)(?![A-Za-z])")),
    ("prices", re.compile(r"居民消费价格|工业生产者(?:出厂|购进)价格|(?<![A-Za-z])(?i:CPI|PPI)(?![A-Za-z])")),
    ("national_credit", re.compile(r"社会融资规模|货币供应量|金融统计数据|广义货币|狭义货币|(?i:M[012])(?:余额|同比)|人民币贷款增加")),
    ("employment", re.compile(r"城镇调查失业率|新增就业|调查失业率|就业形势")),
    ("external_trade", re.compile(r"进出口(?:总值|总额|规模)|贸易顺差|出口总值|货物贸易|进口总值")),
    ("national_output", re.compile(r"国内生产总值|GDP|国民经济运行|规模以上工业增加值|社会消费品零售总额|固定资产投资|工业企业利润", re.I)),
)

# Apply the versioned industry code of the sample, including old and new Shenwan names.
SECTORS = (
    (("农林牧渔",), r"农(?:业|产品|作物)|生猪|猪肉|种业|大豆|玉米|小麦|水产|畜禽|养殖|饲料"),
    (("煤炭", "采掘"), r"煤炭|动力煤|焦煤|煤矿|煤电|煤价|原煤|焦化"),
    (("石油石化", "采掘"), r"石油|石化|原油|成品油|油气|炼厂|液化天然气|汽柴油|汽油|柴油|欧佩克|OPEC"),
    (("基础化工", "化工"), r"化工|化肥|磷肥|尿素|染料|农药|化纤|乙烯|纯碱|聚乙烯|聚丙烯"),
    (("钢铁",), r"钢铁|粗钢|钢材|螺纹钢|铁矿石|高炉|特钢"),
    (("有色金属",), r"有色金属|稀土|金属矿|电解铝|工业硅|氧化铝|锂矿|碳酸锂|铜价|镍价|铝价|锡矿|铜矿"),
    (("电子",), r"半导体|集成电路|晶圆|存储芯片|芯片|消费电子|面板|光刻机|功率器件|晶片|封测"),
    (("汽车",), r"汽车|乘用车|商用车|卡车|新能源车|新能源汽车|整车"),
    (("家用电器",), r"家电|家用电器|空调|冰箱|洗衣机|厨房电器|白电|小家电"),
    (("食品饮料",), r"食品饮料|白酒|啤酒|乳制品|乳业|休闲食品|调味品|食糖|软饮"),
    (("纺织服饰", "纺织服装"), r"纺织|服装|服饰|棉纺|鞋服|成衣|纱线"),
    (("轻工制造",), r"造纸|纸浆|包装|家具|家居|木材加工|轻工"),
    (("医药生物",), r"医药|药品|制药|疫苗|中药|创新药|仿制药|生物制药|医疗器械|耗材|医保集采"),
    (("公用事业",), r"燃气|煤电|火电|核电|水电|电力|电网|电价|发电量|供电量|用电量"),
    (("环保",), r"污水处理|环保工程|垃圾焚烧|烟气治理|碳排放权交易|环境治理|固废"),
    (("交通运输",), r"交通运输|货运|客运|运价|航空|空运|铁路|高速公路|航运|海运|公路运输|港口|集运|快递|民航|轮船"),
    (("房地产",), r"房地产|新房|商品房|二手房|住宅销售|房企|住房|棚改|房贷"),
    (("商业贸易", "商贸零售"), r"商贸零售|批发零售|连锁超市|零售业|百货业|免税店|跨境电商"),
    (("休闲服务", "社会服务"), r"旅游|酒店|餐饮|文旅|景区|在线教育|培训机构"),
    (("建筑材料",), r"建筑材料|建材|水泥|混凝土|平板玻璃|砂石|玻纤"),
    (("建筑装饰",), r"建筑装饰|建筑业|建设投资|建筑工程|工程建设|施工|基建投资"),
    (("电气设备", "电力设备"), r"电气设备|电力设备|太阳能|光伏|风电设备|风机|动力电池|锂电池|电网设备|储能"),
    (("机械设备",), r"机械设备|工程机械|挖掘机|工业机器人|机床|仪器仪表|通用设备|专用设备|农机"),
    (("国防军工",), r"军工|国防工业|军用飞机|军用船舶|航空航天|军品"),
    (("计算机",), r"计算机|软件行业|操作系统|云计算|数据库|信创|网络安全|服务器|国产软件|算力"),
    (("传媒",), r"传媒|电影|票房|网游|影视|游戏版号|广告投放|演出市场"),
    (("通信",), r"通信|电信运营商|运营商集采|光模块|无线基站|5G基站|移动网络"),
    (("银行",), r"银行业|商业银行|城商行|农商行|存贷款|贷款利率|银行不良贷款|存款准备金率|净息差"),
    (("非银金融",), r"证券业|证券公司|券商|保险业|保费|融资融券|基金公司|私募基金|金融租赁|证券经纪"),
    (("美容护理",), r"化妆品|美容护理|医美|个人护理|化妆品零售"),
)


@dataclass(frozen=True)
class NewsFact:
    scope: str
    topic: str
    targets: tuple[str, ...]
    lifetime: int
    impact: int
    text: str


def company_lifetime(text):
    if STRATEGIC_COMPANY.search(text):
        return WINDOWS["company_strategic"]
    if OPERATING_COMPANY.search(text):
        return WINDOWS["company_operating"]
    return WINDOWS["company"]


def broad_story_candidate(title, provider):
    # Newspaper sections alone convey no eligibility.
    return bool(title and not EDITORIAL.search(title) and (
        provider in NATIONAL_MACRO_REPORTS or SYSTEMIC.search(title) or DOMESTIC.search(title)
        or INTERNATIONAL.search(title) or MARKET_EVENT.search(title) or FISCAL.search(title)
        or any(pattern.search(title) for _, pattern in SECTOR_MATCHERS)
        or any(match.search(title) for _, match in REPORT_TOPIC)
    ))


SECTOR_MATCHERS = tuple((names, re.compile(pattern, re.I)) for names, pattern in SECTORS)


def sector_tags(title, text, industries):
    effect = SECTOR_EFFECT.search(text)
    if not effect:
        return ()
    names = set()
    for groups, match in SECTOR_MATCHERS:
        if match.search(text) and (match.search(title) or len(text) <= 165 and SECTOR_LEVEL.search(text)):
            for label in groups:
                names.update(industries.get(label, ()))
    return tuple(sorted(names))


def timely_policy(text, published_day, lifetime):
    if not published_day or not (stamp := DATED_ACTION.match(text)):
        return True
    year, month = int(stamp[1] or published_day.year), int(stamp[2])
    if not stamp[1] and month > published_day.month:
        year -= 1
    try:
        observed = date(year, month, int(stamp[3] or 1))
    except ValueError:
        return False
    if stamp[3] is None:
        # With month precision, allow the latest possible day in the stated month.
        if month == 12:
            following = date(year + 1, 1, 1)
        else:
            following = date(year, month + 1, 1)
        return (published_day - following).days < lifetime
    return 0 <= (published_day - observed).days < lifetime


def fact_relation(title, text, provider, industries, published_day=None):
    frame = title + " " + text
    if published_day and (historical := HISTORICAL_YEAR.match(text)) and int(historical[1]) < published_day.year - 1:
        return None
    quantities = bool(NUMERICAL.search(text))
    measurable = quantities and bool(METRIC_ACTION.search(text))
    policy = bool(IMPLEMENTED.search(text) and (POLICY_DETAIL.search(text) or quantities))
    domestic = bool(DOMESTIC.search(frame) or provider in NATIONAL_MACRO_REPORTS or provider in {"PBC", "NDRC", "CSRC"})
    foreign = bool((FOREIGN_ONLY.search(text) or FOREIGN.search(text[:58]) or FOREIGN.search(title[:48]))
                   and not CHINA.search(text[:90]) and provider not in NATIONAL_MACRO_REPORTS)
    forecast = bool(PREDICTION.search(text) or EXPECTED_REPORT.search(text) or HYPOTHETICAL.search(text))
    fresh_report = bool(REPORTED.search(frame) and not forecast)
    issuer_market = bool(SYSTEMIC.search(frame) or provider == "CSRC")
    scope_risk = bool(SYSTEM_SCOPE.search(text) or not ISSUER_ONLY.search(text))
    market_change = MARKET_CHANGE.search(text) or FRESH_RULE_IMPACT.search(text) and measurable
    if (issuer_market and MARKET_EVENT.search(text) and (policy or measurable) and market_change
            and scope_risk and not forecast and not OLD_RULE.search(text)
            and not ((LIMITED_BOARD.search(title) or NARROW_MARKET_STORY.search(frame))
                     and not NATIONAL_RULE.search(text))
            and timely_policy(text, published_day, WINDOWS["market_rules"])):
        return "market", "market_rules", ("CN",), 10
    if issuer_market and INVESTOR_FLOW.search(text) and RISK_IMPACT.search(text) and measurable and not forecast:
        return "market", "market_flow", ("CN",), 7
    if (domestic and not foreign and not forecast and MONEY.search(text) and policy
            and MONEY_CHANGE.search(text) and not TARGETED_CREDIT.search(text) and (
        re.search(r"降准|降息|加息|再贷款|存款准备金率|(?:上调|下调|调整|下行|由).{0,25}(?:利率|水平)|"
                  r"(?:存贷款基准|政策|逆回购操作)利率.{0,20}(?:下调|上调|调整|下行)|新设.{0,18}便利", text)
        and (CHINA.search(text) or re.search(r"央行|人民银行|贷款报价|存款准备金率|降准|降息", title))
        and not re.match(r"^(?:此前|过去|近年来|回顾|去年|市场|业内|分析|从历史上看|通常|根据现行)", text)
        and timely_policy(text, published_day, WINDOWS["monetary"])
    )):
        return "macro", "monetary", ("CN",), 10
    if (domestic and not foreign and FISCAL.search(text) and not forecast and (policy or measurable and fresh_report)
            and timely_policy(text, published_day, WINDOWS["fiscal"])):
        if re.search(r"全国|中央|国家|国务院|财政部|超长期特别国债|全国人大", frame):
            if re.search(r"预算|财政支出|财政收入|财政政策|国债|专项债|税率|赤字|增值税|所得税", text):
                return "macro", "fiscal", ("CN",), 9
    if domestic and not foreign and measurable and fresh_report and (
        provider in NATIONAL_MACRO_REPORTS or CHINA.search(frame) or not FOREIGN.search(frame[:140])
    ):
        for topic, pattern in REPORT_TOPIC:
            if topic == "national_output" and not re.search(
                r"国内生产总值|(?<![A-Za-z])GDP(?![A-Za-z])|全国固定资产投资|国民经济运行|规模以上工业增加值|社会消费品零售总额|"
                r"全国规模以上工业企业.{0,12}利润|全国工业企业利润", text, re.I
            ):
                continue
            if pattern.search(text) or (
                pattern.search(title) and text.startswith(("其中", "从", "分", "制造业", "服务业", "上游", "居民", "工业"))
            ):
                return "macro", topic, ("CN",), 8
    explicit_sectors = sector_tags(title, text, industries)
    if domestic and not foreign and not forecast and policy and TARGETED_CREDIT.search(text):
        targets = set(explicit_sectors)
        for qualifier, industries_affected in (
            ("保障性住房", ("房地产", "银行")), ("煤炭", ("煤炭", "采掘")),
            ("交通物流", ("交通运输",)), ("支农", ("农林牧渔",)),
        ):
            if qualifier in text:
                for name in industries_affected:
                    targets.update(industries.get(name, ()))
        if targets:
            return "industry", "sector_policy", tuple(sorted(targets)), 9
    if (INTERNATIONAL.search(frame) and MECHANISM.search(text) and EXTERNAL_EVENT.search(text) and not forecast
            and timely_policy(text, published_day, WINDOWS["external_shock"])):
        if explicit_sectors:
            return "other", "external_shock", explicit_sectors, 9
        if re.search(r"对华.{0,25}(?:全面|普遍|所有).{0,15}(?:关税|进口)|中国.{0,20}(?:出口总额|进口总额|整体贸易)", text):
            return "other", "external_shock", ("CN",), 9
    if explicit_sectors and (policy or measurable) and not forecast and not ISSUER_ONLY.search(text):
        if not PURE_TAPE.search(text) and (
            SECTOR_LEVEL.search(text)
            or re.search(r"全国|行业|板块|产业|国内|协会|集采|交易所|价格调整", title) and
               re.search(r"限产|价格指数|汽柴油|成品油|进口|出口|关税|库存|准入|全行业", text)
        ):
            durable = bool(SECTOR_POLICY.search(text))
            if durable and not timely_policy(text, published_day, WINDOWS["sector_policy"]):
                return None
            return "industry", "sector_policy" if durable else "sector_data", explicit_sectors, 7 + int(durable)
    return None


def background_facts(title, body, provider, industries, published_day=None):
    if not broad_story_candidate(title, provider):
        return ()
    groups = defaultdict(dict)
    for _, _, _, raw in evidence_spans(body):
        sentences = tuple(re.finditer(r"[^。！？\n]+[。！？]*", raw))
        for sentence in sentences:
            text = sentence[0].strip()
            if not 19 <= len(text) <= 320 or EDITORIAL.search(text) or PURE_TAPE.search(text) and not (
                MARKET_EVENT.search(text) or INVESTOR_FLOW.search(text)
            ):
                continue
            if result := fact_relation(title, text, provider, industries, published_day):
                scope, topic, targets, impact = result
                key = normal_literal(text)
                if key and key != article_title_key(title):
                    facts = groups[(scope, topic, targets)]
                    facts.setdefault(key, NewsFact(scope, topic, targets, WINDOWS[topic], impact, text))
    return tuple(fact for facts in groups.values() for fact in facts.values())
