"""Extract attributable, whole evidence passages from archived originals."""

from __future__ import annotations

import re
import unicodedata
from collections import defaultdict
from types import SimpleNamespace

from .cn_text_corpus import ECONOMIC, SPACE, evidence_spans, normalized_body, source_metadata
from .cn_text_sources import sha

EVIDENCE_VERSION = "cn-company-evidence.v8"
LIMITS = {
    "conservative": {"news": 920, "event": 880, "periodic": 740},
    "compact": {"news": 256, "event": 288, "periodic": 224},
}
PREDICATE = re.compile(
    r"签订|签署|中标|订立|中选|交付|投产|扩产|减产|停产|复产|开工|投运|"
    r"收购|出售|划转|重组|增资|减资|回购|分红|派发|减持|增持|质押|解押|"
    r"处罚|处以|罚款|责令|立案|调查|起诉|被诉|判决|裁定|仲裁|逾期|违约|偿还|冻结|担保|"
    r"公开谴责|通报批评|监管警示|公开认定|出具.{0,30}(?:审计|保留|否定)意见|"
    r"退市|停牌|复牌|风险警示|撤销|终止|取消|减值|计提|核销|"
    r"调整|更正|修订|上修|下修|预计|预亏|扭亏|减少|增加|增长|下降|亏损|"
    r"实现|录得|达到|降至|升至|获批|批准|通过|决定|授信|发行|募集|认购|"
    r"达成|开发|许可|突破|获得|接获|收到|接到|完成|验收|供应(?!链|商|端|体系)|受理|确认|承诺|拖欠|"
    r"(?:营业(?:总)?收入|净利(?:润)?|现金流净额)(?:同比|为|达)"
)
BUSINESS_CONTEXT = re.compile(
    r"合作协议|战略合作|框架协议|服务项目|技术许可|产能|生产线|投标|采购|"
    r"业务(?:拓展|布局|收入|模式)|供货|供应商|客户|交付|补给|销售渠道|"
    r"相应义务|表决权|资金往来|重大风险|一致行动|交割|不再续签"
)
OBSERVED_ACTION = re.compile(r"将|拟|已|计划|协议约定|承接|提供|实施|开展|部署|限制|不能|停止|仍需|尚待")
OPERATING_EXPLANATION = re.compile(r"主要原因|主要系|主要由于|受[^。；，]{2,24}影响|"
                                   r"经营变化|公司业务|报告期内.{0,28}(?:订单|客户|供应商|产能|回款)")
SUBJECT = re.compile(
    r"(?:营业(?:总)?收入|净利润|毛利率|净资产|经营活动.{0,8}现金流|"
    r"每股收益|产销量|销量|产量|订单|合同|货款|应收|贷款|投资额|"
    r"万元|亿元|万美元|亿元人民币|万股|人民币)"
)
OPERATING_SUBJECT = re.compile(r"收入|净利润|毛利率|净资产|现金流|每股收益|产销量|销量|产量|订单|合同|货款|应收|贷款")
QUANTITY = re.compile(r"(?<!\d)[+−-]?\d[\d,.]*(?:\s*[亿万千百]?[元股吨台人]|\s*[%％]|\s*个百分点)")
OPERATING_VOLUME = re.compile(r"(?:产销量|销量|产量|出货量|交付量)\s*(?:为|达[到]?|约|近|超过?|累计)?\s*"
                              r"\d[\d,.]*\s*[万千百亿]?[辆台头套件吨只部]")
MARKET_ONLY = re.compile(r"涨停|跌停|换手|成交额|股价|涨幅|跌幅|市盈率|市值|收盘|开盘|北向资金")
CONTEXT = re.compile(
    r"^(?:该(?:项目|合同|交易|事项|收购|判决|调整|协议|处罚)|其中|上述|本次|原[公告预案合同]|"
    r"更正[前后]|修订[前后]|若|如[果未获尚]|待|尚[需待未]|但|同时仍|仍[需待未有]|"
    r"不[构成会涉及]|未[完成实施达到取得收到确认]|条件|风险提示)"
)
PROTECTION = re.compile(r"尚未|未获|不再|不得|有待|不确定|若|待|更正|修订|终止|取消|违约|不设上限|无上限")
CHROME = re.compile(
    r"重大遗漏|误导性陈述|真实[、,]准确[、,]完整|承担.{0,10}法律责任|"
    r"敬请.{0,6}投资者注意投资风险[。！]?$|详情请[查阅参见]|"
    r"详见.{0,16}(?:指定|巨潮|披露)|证券代码.{0,24}公告编号"
)
PROCEDURAL = re.compile(r"审议通过.{0,20}议案|通过.{0,15}年度报告")
VOTE_TURNOUT = re.compile(r"^(?:其中\s*[:：]\s*)?通过(?:现场(?:和|及)网络|现场|网络)投票的股东"
                          r"[^。！？]{0,130}(?:表决权股份|有表决权股份)[^。！？]*[。！？]?$")
SENTENCE = re.compile(r"[^。！？]+[。！？]*")
COMPARISON = re.compile(r"相较|相比|比较|与.{0,16}(?:相同|类似)|包括|例如|等多家")
REFERENCE_ONLY = re.compile(r"(?:据|参照|参考|包括|例如|截至|来自|援引|相较于|相比于)\s*$")
ANAPHORA = re.compile(r"^(?:该(?:上市公司|公司|集团|企业)|本公司|公司(?!债券)|其(?:在|已|将|仍|尚|未|拟|子公司|控股)|上述公司)")
DEFINED_NAME = re.compile(r"[（(]以下简称[：: ]*?[“‘\"']?([\u3400-\u9fffA-Za-z0-9]{2,12})[”’\"']?[）)]")
ROLE_LEAD = re.compile(r"(?:对|向|以|由|为|与|和|起诉|收购|被告(?:为)?|客户(?:为|是)|供应商(?:为|是)|担保对象(?:为|是))[^，,；。！？]{0,12}$")
ROLE_ACTION = re.compile(r"立案|调查|处罚|罚款|处以|责令|起诉|被诉|判决|裁定|仲裁|冻结|公开谴责|通报批评|监管警示|"
                         r"担保|欠款|拖欠|偿还|供应|采购|客户|供应商|收购|交易对手|签订|签署|订立")
SHARED_ROLE = re.compile(r"^\s*(?:与|同|及|和|、)\s*$")
FORECAST_RANGE = (r"(?:业绩|净利润)(?:预增|预减)幅度\s*(?:为|在|约为|介于)\s*[\d,.]+\s*[%％]\s*"
                  r"(?:至|到|[-－—~～])\s*[\d,.]+\s*[%％]")
SHARED_OUTCOME = re.compile(r"^[^。！？；，、]{0,54}(?:均|皆|共同)(?=.{0,20}(?:增长|下降|实现|完成|获得|收到|"
                            r"签署|签订|投产|增持|减持|超过|达到|为|被|承担|提供|已|拟|将))|"
                            r"^(?:的)?(?:股份|股权)(?:比例|占比)各自(?:低于|超过|不低于)|"
                            r"^则?向[上下]修正(?:业绩|盈利)(?:预测|预告|预期)|"
                            r"^等(?:上市)?公司[^。！？；，、]{0,55}(?:业绩.{0,12}(?:修正|下修|上修)|"
                            r"签署|签订|收到监管|获准发行)|"
                            r"^\d{1,3}家(?:上市)?公司" + FORECAST_RANGE)
LEADING_SHARED_OUTCOME = re.compile(
    r"(?:向[上下]修正(?:业绩|盈利)(?:预测|预告|预期)的有|"
    r"(?:业绩|净利润|营业(?:总)?收入)(?:增加|减少|增长|下降)(?:超过?|约|逾|不超过|不低于)?"
    r"[\d,.]+\s*(?:[千万元亿]*元|[%％])的公司有[一二两三四五六七八九十\d]+家[，,]\s*分别[是为])\s*$"
)
STAKE_ROLE = re.compile(r"(?:受让|收购|持有|获配|认购|获得|增持|减持|转让|出让|控制)(?:的)?(?:标的)?\s*$")
STAKE_VALUE = re.compile(r"^\s*[\d,.]+\s*(?:(?:万|亿)?股|[%％]\s*(?:的)?(?:股份|股权|股票))")
EQUITY_POSITION = re.compile(r"(?:持有|受让|转让|获配|认购|增持|减持)[^。！？；]{0,55}"
                             r"\d[\d,.]*\s*[%％]\s*(?:的)?(?:股份|股权|股票)")
DISCLOSURE_REFERENCE = re.compile(r"^(?:当日|此前|日前|最新|相关|发布(?:的)?)?公告")
ISSUER_FINANCIAL_EFFECT = re.compile(r"[,，][^。！？；]{0,75}(?:增加|减少)(?:该|本)?公司"
                                     r"(?:20\d{2}年(?:度)?)?(?:损益|营业收入|净利润|利润)")
NEW_SHAREHOLDER_RELATION = re.compile(r"^\s*的?(?:第一大(?:单一)?|控股)股东")
BYLINE = re.compile(r"^(?:[◎⊙○□■]?\s*(?:本报)?记者|[○□]?编辑|20\d{2}[-年]\d{1,2}[-月]\d{1,2}日?\s+来源)")
CONNECTED = re.compile(r"^(?:根据(?:协议|公告|安排)|按照(?:协议|规划)|双方|该(?:业务|服务|协议|方案)|"
                       r"除上述|就此|公司方面|并(?:已|将|拟|在))")
ISSUER_ORDER = re.compile(r"^(?:(?:近日|近期|日前|目前|报告期内)[，,]\s*)?(?:本公司|该公司|公司)"
                          r"(?:已|新)?(?:获得|接获|收到|中标|承接)[^。！？；]{2,100}(?:订单|合同|项目)")
NAMED_STATEMENT = re.compile(r"^(?:曾|此前|近日)?(?:公开|在(?:互动平台|业绩说明会|"
                             r"(?:后续|补充|进展|修订|更正|澄清)?公告中))?"
                             r"(?:补充)?(?:称|表示|披露|指出|说明)[，,：:]")
OWN_DISCLOSURE_SUBJECT = re.compile(r"^\s*(?:本公司|该公司|公司|本次)")
ISSUER_DISCLOSURE = re.compile(
    r"^\s*(?:[（(]\s*\d{6}\s*[）)]\s*)?"
    r"(?:(?:20\d{2}年)?\d{1,2}月\d{1,2}日(?:早间|午间|晚间|上午|下午)?|近日|日前|今日|昨晚)?"
    r"\s*(?:已|正式)?(?:披露|公告|公布|发布)\s*[,，:：]"
)
ARCHIVE_ARTICLE_MARKER = re.compile(r"(?<![=])={5,}\s*文章(?:里面的图片|内容)(?:end)?\s*={5,}", re.I)
DECLARED_OUTCOME = re.compile(r"主要产品为|已经应用(?:到|于)|(?:已|正常)量产交付")
COMPANY_FORM = re.compile(r"(?:(?:生物|医药|制药|科技|集团)|[（(]集团[）)])?"
                          r"(?:股份(?:有限)?公司|有限责任公司|有限公司)")
PROFIT_COMPOSITION = re.compile(r"(?:营业收入|净利润|盈利|现金流|毛利)[，, ]{0,3}"
                                r"(?:几乎全部|主要|全部|绝大部分)(?:来自|来源于|依赖)")
FORECAST_REVISION = re.compile(r"(?:预计业绩|业绩预告|业绩快报)[^。！？；]{0,18}"
                               r"(?:进行了修正|予以修正|作出修正|已修正)|"
                               r"向[上下]修正(?:业绩|盈利)(?:预测|预告|预期)|" + FORECAST_RANGE)
FORECAST_REVISION_TITLE = re.compile(r"(?:业绩|盈利)(?:预告|预测)(?:的)?(?:修正|修订)")
FORECAST_REVISION_SECTION = re.compile(r"修正后(?:的)?(?:预计业绩|业绩(?:预告|预计))")
FORECAST_YEAR = r"(?:[（(]20\d{2}[ \t]*年[）)])?"
FORECAST_TABLE_HEADER = re.compile(
    r"^[ \t]*项[ \t]*目[ \t|]+本报告期" + FORECAST_YEAR + r"[ \t|]+上年同期" + FORECAST_YEAR + r"[ \t]*$|"
    r"^[ \t]*本报告期[ \t]*\n(?:[ \t]*\n)*[ \t]*项[ \t]*目[ \t|]+上年同期[ \t]*\n"
    r"(?:[ \t]*\n)*[ \t]*修正前[ \t|]+修正后[ \t]*$", re.M
)
FORECAST_NEXT_SECTION = re.compile(r"^[ \t]*(?:[一二三四五六七八九十]+、|[1-9]\d?[、.．])[ \t]*[^\d\s]", re.M)
FORECAST_TABLE_NUMBER = re.compile(r"[-+−]?\d[\d,.]*[ \t]*(?:[%％]|[亿万]?元)")
MONEY_CONTINUATION = re.compile(r"^(?:亿|万)?元\s*(?:至|到|[–—-])")
INCENTIVE_TARGET = re.compile(r"(?:激励计划|限制性股票)[^。！？；]{0,55}(?:考核年度|考核目标|业绩考核|归属条件)")
UNREALIZED_SALES = re.compile(r"(?:尚未|暂未|未能)(?:实现|形成)(?:大规模|规模化|规模性)?(?:销售|量产|交付|收入)")
PLACEMENT_AMOUNT = re.compile(r"(?:认购|获配)[^。！？；]{0,15}\d[\d,.]*\s*(?:亿|万)"
                              r"(?:元|股|份)?(?=[，,。；;]|\s|$)")
CONTRACT_RISK = re.compile(
    r"^(?:若|如若|如果|一旦)[^。！？]{0,64}(?:合同|协议|交易|项目)"
    r"(?=[^。！？]{0,100}(?:费用|支出|成本|损失|赔偿))"
    r"[^。！？]{0,100}(?:承担|视作|视为|计入|不予补偿|不再退还)"
)
COMPENSATION = re.compile(
    r"(?:全额|足额|先行|不予|拒绝)(?:赔付|赔偿)(?!率|标准|比例|金额)|"
    r"(?:将|已|承诺|拟|同意|决定)[^，,。！？；]{0,18}(?:赔付|赔偿)"
    r"[^，,。！？；]{0,32}(?:损失|费用|人民币|\d)"
)
CONTINUED_PERIOD = re.compile(r"^(?:第?[一二三四1-4]季度|\d{1,2}月\d{1,2}日|度)")
MONTH_AT_LINE_END = re.compile(r"20\d{2}[ \t]*年[ \t]*\d{1,2}$")
DAY_AT_LINE_START = re.compile(r"^月[ \t]*\d{1,2}[ \t]*日")
WRAPPED_FINANCIAL_WORDS = frozenset({"余额", "金额", "数量", "占比", "净利", "股份", "合计"})
UNSAFE_COLUMNS = re.compile(r"[\u3400-\u9fff] {3,}[\u3400-\u9fff]|\d {3,}[-+−]?\d")
CLAUSE_END = re.compile(r"[。！？][”’」』）)]*$")
PDF_PROSE = re.compile(r"(?:[“‘]?[\u3400-\u9fff]|20\d{2}[ \t]*年)[^\t\f]*[\u3400-\u9fff，、）]$")
QUOTED_REPLY = re.compile(r"(?:主要内容为|(?:内容|回复|说明)如下)[：:]$")
TRANSACTION_PROGRESS = re.compile(
    r"(?:划转|转让|收购|重组|本次交易)[^。！？；，]{0,26}(?:尚未|仍未|未能)(?:完成|办理)(?:过户|登记|交割)|"
    r"(?:划转|转让|收购|重组|本次交易)(?:事项|事宜)?(?:正在|仍在|持续)推进|"
    r"(?:划转|转让|收购|重组|本次交易)[^。！？；]{0,44}(?:过户|登记|交割)[^。！？；]{0,14}仍存在不确定性"
)
METRIC_NAME = (r"(?:营业(?:总)?收入|归属于.{0,24}(?:净利润|权益)|扣除.{0,24}净利润|"
               r"经营活动.{0,12}现金流|(?:总)?资产(?:总计|总额)?|负债(?:合计|总计|总额)?|"
               r"(?:加权平均)?净资产(?:收益率)?|[基本稀释]{2}每股收益|(?:销售)?毛利率[%％]?|"
               r"利润总额|营业(?:总)?成本|研发投入(?:合计)?|分部收入|主营业务成本|分部利润)")
METRIC_LABEL_PREFIX = r"(?:(?:[一二三四五六七八九十]+|[1-9]\d?)\s*[、.)）]\s*|其中\s*[:：]\s*)?"
METRIC_ROW = re.compile(r"^\s*" + METRIC_LABEL_PREFIX + METRIC_NAME
                        + r"[^\d\n\f]{0,32}(?:[ \t]{2,}|\|)\s*[-−+]?\d[^\n\f]*$")
WRAPPED_METRIC_NAME = re.compile(r"^\s*" + METRIC_LABEL_PREFIX + METRIC_NAME + r"\s*(?:[（(](?:万)?元[）)])?\s*$")
WRAPPED_METRIC_VALUES = re.compile(r"^\s*[-−+]?\d[\d,.+%−-]*(?:\s{2,}|\s*\|\s*)[-−+]?\d")
PERIOD_COLUMNS = re.compile(r"本报告期|本季度|本期金额|本期发生额|年初至报告期末|本期末|本报告期末|本年末|"
                            r"第一季度(?=[^\n\f]{0,80}(?:第二|第三|第四)季度)")
YEAR_COLUMNS = r"20\d{2}[ \t]*年(?=.*(?:[ \t]{2,}|\|)[ \t]*20\d{2}[ \t]*年)"
ANNUAL_COLUMNS = re.compile(r"^[ \t]*(?:项目[ \t|]+)?" + YEAR_COLUMNS, re.M)
ANNUAL_SOURCE_COLUMNS = re.compile(r"^[ \t]*(?:(?:项目|主要会计数据|主要财务指标)[ \t|]+)?" + YEAR_COLUMNS, re.M)
ANNUAL_CHANGE_START = re.compile(r"本(?:年|期)比上年(?:同期)?增?")
ANNUAL_CHANGE_END = re.compile(r"(?:(?:同期)?增)?减\s*[（(]?\s*[%％]\s*[）)]?")
PRINTED_YEAR = re.compile(r"20\d{2}\s*年")
PRINTED_AMOUNT = re.compile(r"[-+−]?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?")
MONEY_UNIT = re.compile(r"[（(](?:(?:人民币|美元|港币)?(?:亿|万|千)?元)[）)]|"
                        r"单位\s*[:：]\s*(?:(?:亿|万|千)?元|人民币|美元|港币)")
EXPLICIT_UNIT = re.compile(r"单位\s*[:：]\s*(?:(?:人民币|美元|港币)\s*)?(?:亿|万|千)?元")
COMPARISON_HEADER = re.compile(r"^(?:项目 \| )?(?:本报告期末|本报告期|本期金额|本期发生额|年初至报告期末)"
                               r" \| (?:上年|上期)")
TABLE_NUMBER = re.compile(r"(?<![\d.])[-−+]?\d[\d,]*(?:\.\d+)?%?")
LABEL_TAIL = re.compile(r"[\u3400-\u9fff]{2,20}")
CHINESE_WRAP = re.compile(r"(?<=[\u3400-\u9fff])\s*\n\s*(?=[\u3400-\u9fff])")
DISCLOSED_OUTCOME = re.compile(r"(?:予以|采取|决定)[^。；]{0,28}(?:公开谴责|通报批评|监管警示|公开认定)|"
                               r"(?:出具|发表)[^。；]{0,34}(?:无保留意见|保留意见|否定意见|无法表示意见)")
REGULATORY_FACT = re.compile(
    r"非经营性(?:资金占用|占用(?:上市)?公司资金)|"
    r"(?:营业收入|利润|财务信息|招股说明书|资金往来)[^。！？；]{0,42}(?:披露不准确|披露错误|存在(?:重大)?错报)|"
    r"现金管理超出审批额度|(?:代垫款项|占用(?:的)?资金|占用款项)[^。！？；]{0,32}(?:全部收回|已归还)|"
    r"部分违规事实[^。！？]{0,58}不再重复处理"
)
SCANNED_AMOUNT = re.compile(r"^\d[\d,.]*\s*(?:亿|万)?元[。；，]")
ACCOUNTING_POLICY = re.compile(
    r"(?:在(?:租赁开始日|判断金融资产转移)|合同中存在可变对价|预期信用损失[，,]?(?:是指|指)|"
    r"金融资产转移不满足终止确认条件|在初始确认日发生违约|"
    r"继续涉入被转移金融资产|金融工具信用风险自初始确认|收取该金融资产现金流量的合同权利终止|"
    r"以常规方式买卖金融资产|在租赁期开始日|该指定一经作出[,，]不得撤销|"
    r"设定受益计划产生的服务成本|持续经营损益和终止经营损益|终止经营的减值损失和转回金额)"
)
OCCURRED = re.compile(r"本报告期|报告期内|本期实际|(?:20\d{2}年)?\d{1,2}月\d{1,2}日|截至|"
                      r"已(?:签订|收到|支付|发生|取得|完成|确认|终止|转让)")


def normal_literal(text):
    return normalized_body(text).strip("。；;")


def substantive(text):
    if len(text) < 12 or VOTE_TURNOUT.fullmatch(text):
        return False
    progress = TRANSACTION_PROGRESS.search(text)
    boilerplate = CHROME.search(text)
    if boilerplate and not (progress and boilerplate[0].startswith("敬请")):
        return False
    if (progress or DISCLOSED_OUTCOME.search(text) or REGULATORY_FACT.search(text) or CONTRACT_RISK.search(text) or COMPENSATION.search(text)
            or EQUITY_POSITION.search(text) or UNREALIZED_SALES.search(text)
            or FORECAST_REVISION.search(text) or OPERATING_VOLUME.search(text)
            or (PLACEMENT_AMOUNT.search(text) and re.search(r"发行|债券|定增|配售", text))):
        return True
    subject = SUBJECT.search(text)
    if MARKET_ONLY.search(text) and not OPERATING_SUBJECT.search(text) and not ECONOMIC.search(text):
        return False
    if subject and QUANTITY.search(text):
        return True
    business = BUSINESS_CONTEXT.search(text)
    return bool((PREDICATE.search(text) or business and OBSERVED_ACTION.search(text))
                and (ECONOMIC.search(text) or subject or QUANTITY.search(text) or business)
                and not (PROCEDURAL.search(text) and not QUANTITY.search(text)))


def policy_template(text):
    return bool(ACCOUNTING_POLICY.search(text)) and not OCCURRED.search(text)


def prose_text(literal):
    literal = ARCHIVE_ARTICLE_MARKER.sub(" ", literal)
    return SPACE.sub(" ", CHINESE_WRAP.sub("", literal)).strip()


def join_labeled_values(row, suffix):
    label, separator, values = row.partition(" | ")
    if (separator and LABEL_TAIL.fullmatch(suffix) and WRAPPED_METRIC_NAME.fullmatch(label + suffix)
            and WRAPPED_METRIC_VALUES.match(values)):
        return label + suffix + separator + values
    return None


def join_annual_change_header(rows):
    for i in range(1, len(rows) - 2):
        if not (ANNUAL_CHANGE_START.fullmatch(rows[i - 1]) and ANNUAL_CHANGE_END.fullmatch(rows[i + 1])):
            continue
        columns = rows[i].split(" | ")
        if len(columns) not in {3, 4} or not all(PRINTED_YEAR.fullmatch(year) for year in columns[-3:]):
            continue
        confirmed = 0
        for row in rows[i + 2:]:
            cells = row.split(" | ")
            if len(cells) != 5:
                break
            _, current, prior, change, earlier = cells
            if not all(PRINTED_AMOUNT.fullmatch(amount) for amount in (current, prior, earlier)):
                continue
            rate = change.rstrip("%％")
            if not PRINTED_AMOUNT.fullmatch(rate):
                continue
            if rate != change:
                confirmed = 2
                break
            current, prior, rate_value = (float(amount.replace(",", "").replace("−", "-"))
                                          for amount in (current, prior, rate))
            precision = 0.5 * 10 ** -len(rate.partition(".")[2])
            if prior and abs((current - prior) * 100 / abs(prior) - rate_value) <= precision:
                confirmed += 1
        if confirmed >= 2:
            heading = rows[i - 1] + rows[i + 1]
            rows[i - 1:i + 2] = [" | ".join([*columns[:-1], heading, columns[-1]])]
            return


def table_text(literal):
    rows = []
    for line in re.split(r"[\n\f]", literal):
        if not line.strip():
            continue
        normalized = re.sub(r"[ \t]{2,}|\t", " | ", line.strip())
        if rows and WRAPPED_METRIC_NAME.fullmatch(rows[-1]) and WRAPPED_METRIC_VALUES.match(line):
            rows[-1] += " | " + normalized
        elif rows and (restored := join_labeled_values(rows[-1], normalized)):
            rows[-1] = restored
        else:
            rows.append(normalized)
    join_annual_change_header(rows)
    headers = [index for index, row in enumerate(rows) if COMPARISON_HEADER.match(row)]
    if len(headers) > 1:
        # A shared printed unit can precede several independently readable comparison tables.
        unit = next((row for row in reversed(rows[:headers[-1]]) if EXPLICIT_UNIT.search(row)), None)
        if unit:
            rows = [unit, *rows[headers[-1]:]]
    return "\n".join(rows)


def prose_blocks(body, reconnect, pdf_prose, reviewed_scan=False):
    previous = None
    for start, end, page, _ in evidence_spans(body, split_long=False):
        if previous:
            leading, trailing, prior_page = previous
            if (reviewed_scan and prior_page is not None and page == prior_page + 1
                    and body[trailing:start].strip(" \t\n\r") == "\f"):
                tail, next_start = body[max(leading, trailing - 15):trailing], body[start:start + 32]
                if (tail.endswith("余额为") and SCANNED_AMOUNT.match(next_start)
                        or re.search(r"第[一二三四]$", tail) and next_start.startswith("季度报告")):
                    previous = (leading, end, prior_page)
                    continue
            if (reconnect and prior_page == page and not body[trailing:start].strip()
                    and not CLAUSE_END.search(body[leading:trailing])):
                tail = body[max(leading, trailing - 24):trailing]
                last_line = body[leading:trailing].rsplit("\n", 1)[-1].lstrip()
                next_line = body[start:end].split("\n", 1)[0]
                contiguous_prose = (pdf_prose and body[trailing:start] in ("\n", "\n\n")
                                    and not UNSAFE_COLUMNS.search(last_line) and not UNSAFE_COLUMNS.search(next_line))
                short_ending = len(next_line) >= 3 and (CLAUSE_END.search(next_line) or QUOTED_REPLY.search(next_line))
                wrapped_line = contiguous_prose and (
                    MONTH_AT_LINE_END.search(last_line) and DAY_AT_LINE_START.match(next_line)
                    or len(last_line) >= 28 and (len(next_line) >= 20 or short_ending)
                    and PDF_PROSE.fullmatch(last_line) and re.match(r"[\u3400-\u9fff]|（以下简称", next_line)
                )
                quoted_progress = (pdf_prose and next_line.startswith(("“", "‘"))
                                   and QUOTED_REPLY.search(last_line)
                                   and TRANSACTION_PROGRESS.search(prose_text(body[leading:trailing])))
                if (re.search(r"20\d{2}\s*年$", tail) and CONTINUED_PERIOD.match(body[start:start + 18])
                        or tail[-1] + body[start] in WRAPPED_FINANCIAL_WORDS
                        and QUANTITY.search(body[leading:trailing]) or wrapped_line or quoted_progress):
                    previous = (leading, end, page)
                    continue
            yield previous
        previous = (start, end, page)
    if previous:
        yield previous


def fragments(body, *, complete_prose, pdf_prose=False, reviewed_scan=False):
    for start, end, page in prose_blocks(body, reconnect=complete_prose, pdf_prose=pdf_prose, reviewed_scan=reviewed_scan):
        literal = body[start:end]
        parts = list(SENTENCE.finditer(literal))
        for i, part in enumerate(parts):
            text = prose_text(part[0])
            if (complete_prose and not CLAUSE_END.search(text)) or len(UNSAFE_COLUMNS.findall(part[0])) >= 2:
                continue
            has_context = CONTEXT.match(text)
            if has_context and i and substantive(prose_text(parts[i - 1][0])):
                continue
            if not substantive(text):
                continue
            final = part.end()
            for following in parts[i + 1:i + 3]:
                follow_text = prose_text(following[0])
                if ((complete_prose and not CLAUSE_END.search(follow_text)) or not CONTEXT.match(follow_text)
                        or UNSAFE_COLUMNS.search(following[0]) or VOTE_TURNOUT.fullmatch(follow_text)):
                    break
                final = following.end()
            yield (start + part.start(), start + final, page,
                   prose_text(literal[part.start():final]))


def periodic_table(body):
    """Keep contiguous, interpretable rows and their printed column and currency context."""
    header = None
    wrapped = False
    start = end = 0
    page = start_page = 1
    consumed = -1
    for line in re.finditer(r"[^\n\f]+|\f", body):
        if line.start() < consumed:
            continue
        literal = line[0]
        if literal == "\f":
            page += 1
            continue
        has_header = bool(ANNUAL_SOURCE_COLUMNS.match(literal) or (PERIOD_COLUMNS.search(literal)
                          and not METRIC_ROW.fullmatch(literal)
                          and ("|" in literal or re.search(r"\s{2,}\S|上年同期|上期", literal))))
        if has_header:
            if end:
                yield start, end, start_page, table_text(body[start:end])
                end = 0
            same_page = body.rfind("\f", 0, line.start()) + 1
            prefix = body[max(line.start() - 240, same_page):line.start()]
            units = list(MONEY_UNIT.finditer(prefix))
            if not units:
                # Some quarterly reports print just one unit above both current-period tables.
                prefix = body[max(line.start() - 650, same_page):line.start()]
                units = list(EXPLICIT_UNIT.finditer(prefix))
            unit_line = max(prefix.rfind(separator, 0, units[-1].start()) for separator in ("\n", "\f")) + 1 if units else len(prefix)
            header = (line.start() - len(prefix) + unit_line, line.end(), page)
            wrapped = False
            continue
        if header and WRAPPED_METRIC_NAME.fullmatch(literal):
            wrapped = True
            continue
        combined = wrapped and WRAPPED_METRIC_VALUES.match(literal)
        wrapped = False
        next_line = None
        repaired = None
        if header and re.search(r"[ \t]{2,}[-−+]?\d", literal.strip()):
            next_line = re.match(r"\n[ \t]*([\u3400-\u9fff]{2,20})[ \t]*(?=[\n\f]|$)",
                                 body[line.end():line.end() + 55])
            repaired = next_line and join_labeled_values(re.sub(r"[ \t]{2,}|\t", " | ", literal.strip()), next_line[1])
        if header and (METRIC_ROW.fullmatch(literal) or combined or repaired) and len(TABLE_NUMBER.findall(literal)) >= 2:
            if not end:
                start, header_end, start_page = header
                if line.start() - header_end > 205 or not MONEY_UNIT.search(body[start:line.end()]):
                    header = None
                    continue
            end = line.end()
            if repaired:
                end += next_line.end()
                consumed = end
            continue
        if end and MONEY_UNIT.fullmatch(literal.strip()):
            end = line.end()
            continue
        if end and re.match(r"^\s*(?:注\s*[:：]|说明\s*[:：])", literal):
            end = line.end()
        if end:
            yield start, end, start_page, table_text(body[start:end])
            end = 0
            header = None
        elif header and line.end() - header[1] > 205:
            header = None
    if end:
        yield start, end, start_page, table_text(body[start:end])


def forecast_revision_table(body):
    """Keep the printed revised forecast together with its comparison columns."""
    for header in FORECAST_TABLE_HEADER.finditer(body):
        page_start = body.rfind("\f", 0, header.start()) + 1
        prefix = body[max(page_start, header.start() - 480):header.start()]
        if "修正后" not in header[0] and not FORECAST_REVISION_SECTION.search(prefix):
            continue
        page_end = body.find("\f", header.end())
        boundary = min(len(body) if page_end < 0 else page_end, header.end() + 800)
        following = FORECAST_NEXT_SECTION.search(body, header.end(), boundary)
        if following:
            boundary = following.start()
        literal = body[header.start():boundary].rstrip()
        rows = body[header.end():header.start() + len(literal)]
        if (not re.search(r"净利|每股收益|归属于上市公", rows) or
                len(FORECAST_TABLE_NUMBER.findall(rows)) < 2):
            continue
        yield header.start(), header.start() + len(literal), body.count("\f", 0, header.start()) + 1, table_text(literal)


def shared_outcomes(text, matches):
    group = []
    for index, mention in enumerate(matches):
        group.append(mention)
        end = mention[1]
        next_start = matches[index + 1][0] if index + 1 < len(matches) else len(text)
        if index + 1 < len(matches) and SHARED_ROLE.fullmatch(text[end:next_start]):
            continue
        if len({actor for _, _, actor, _ in group}) > 1:
            prefix = text[:group[0][0]]
            lead = re.split(r"[,，；。！？]", prefix)[-1]
            tail = text[end:]
            stated_before_list = not tail.strip(" 。！？") and LEADING_SHARED_OUTCOME.search(prefix)
            if not (COMPARISON.search(lead) or REFERENCE_ONLY.search(lead)) and (
                stated_before_list or SHARED_OUTCOME.search(tail)
            ):
                yield from ((actor, name) for _, _, actor, name in group)
        group = []


def news_mentions(text, identity, day):
    """Keep a listed issuer's legal suffix with its name before checking for co-actors."""
    matches = []
    legal_end = 0
    for start, end, issuer, name in identity.mentions(text, day):
        if start < legal_end:
            continue
        if legal_form := COMPANY_FORM.match(text, end):
            end = legal_end = legal_form.end()
        matches.append((start, end, issuer, name))
    return matches


def news_actors(text, identity, day, matches=None):
    text = unicodedata.normalize("NFKC", text)
    if matches is None:
        matches = news_mentions(text, identity, day)
    if not matches:
        return ()
    actors = dict(shared_outcomes(text, matches))
    for start, end, instrument, name in matches:
        intro = re.split(r"[,，；。！？]", text[:start])[-1]
        tail = text[end:]
        lead = re.split(r"[。；！？]", tail, maxsplit=1)[0]
        verb = (PREDICATE.search(lead) or COMPENSATION.search(lead)
                or FORECAST_REVISION.search(lead) or INCENTIVE_TARGET.search(lead) or OPERATING_VOLUME.search(lead))
        published = ISSUER_DISCLOSURE.match(lead)
        statement = published or NAMED_STATEMENT.match(lead)
        competing_issuer = (not verb or statement is not None) and any(
            end <= pos < end + len(lead) and other != instrument for pos, _, other, _ in matches)
        if not verb:
            if published and not competing_issuer and substantive(text):
                verb = published
            elif not competing_issuer and (composition := PROFIT_COMPOSITION.search(lead)):
                verb = composition
            elif BUSINESS_CONTEXT.search(text):
                verb = OBSERVED_ACTION.search(lead)
        localized = re.split(r"[,，；。！？]", lead, maxsplit=1)[0]
        if COMPARISON.search(intro) or COMPARISON.match(lead):
            continue
        stake = STAKE_ROLE.search(intro) and STAKE_VALUE.search(localized)
        named_disclosure = (REFERENCE_ONLY.search(intro) and DISCLOSURE_REFERENCE.search(localized)
                            and (re.search(r"[,，]\s*(?:公司|该(?:公司|交易|协议|事项)|本次)", lead)
                                 or (ISSUER_FINANCIAL_EFFECT.search(lead)
                                     and all(other == instrument for _, _, other, _ in matches))))
        ownership_target = (NEW_SHAREHOLDER_RELATION.match(localized)
                            and re.search(r"成为\s*$", intro) and EQUITY_POSITION.search(text[:start]))
        if stake or named_disclosure or ownership_target:
            actors[instrument] = name
            continue
        if REFERENCE_ONLY.search(intro):
            continue
        if (statement and OWN_DISCLOSURE_SUBJECT.match(lead[statement.end():]) and not competing_issuer
                and substantive(text)):
            actors[instrument] = name
            continue
        role = ROLE_LEAD.search(intro) and ROLE_ACTION.search(intro + localized)
        if not role and (not verb or PREDICATE.search(intro) or COMPARISON.search(lead[:verb.start()])):
            continue
        if verb:
            competitors = [(pos, stop) for pos, stop, other, _ in matches
                           if end <= pos < end + verb.start() and other != instrument]
            if competitors and not (len(competitors) == 1 and SHARED_ROLE.fullmatch(text[end:competitors[0][0]])
                                    and ROLE_ACTION.search(lead[verb.start():])):
                continue
        actors[instrument] = name
    return tuple(actors.items())


def news_units(body, span, identity, day):
    start, end, page, text = span
    matches = news_mentions(unicodedata.normalize("NFKC", text), identity, day)
    if len({m[2] for m in matches}) <= 1:
        yield span, news_actors(text, identity, day, matches), bool(matches)
        return
    literal = body[start:end]
    statements = []
    clauses = re.finditer(r"[^；;]+[；;]*", literal) if re.search(r"[；;]", literal) else ()
    for clause in clauses:
        clause_text = prose_text(clause[0])
        normalized = unicodedata.normalize("NFKC", clause_text)
        named = news_mentions(normalized, identity, day)
        if (not named or normalized[:named[0][0]].strip(" “\"") or
                not NAMED_STATEMENT.match(normalized[named[0][1]:]) or
                not (substantive(clause_text) or DECLARED_OUTCOME.search(clause_text))):
            statements.clear()
            break
        _, _, issuer, name = named[0]
        statements.append(((start + clause.start(), start + clause.end(), page, clause_text), ((issuer, name),), True))
    if len({actors[0][0] for _, actors, _ in statements}) > 1:
        yield from statements
        return
    # Separate independent clauses by explicitly named actor. Keep joint transaction clauses whole.
    clauses = list(re.finditer(r"[^，,；]+[，,；]*", literal))
    named = [(i, news_actors(prose_text(clause[0]), identity, day)) for i, clause in enumerate(clauses)
             if substantive(prose_text(clause[0]))]
    named = [(i, actors) for i, actors in named if actors]
    if len({actor for _, actors in named for actor, _ in actors}) <= 1:
        yield span, news_actors(text, identity, day, matches), True
        return
    for (i, actors), (following, _) in zip(named, named[1:] + [(len(clauses), ())], strict=True):
        left = start + (0 if i == named[0][0] else clauses[i].start())
        right = start + clauses[following - 1].end()
        yield (left, right, page, prose_text(body[left:right])), actors, True


def article_identity(identity, day, body):
    definitions = {}
    for match in DEFINED_NAME.finditer(body[:3_000]):
        prefix = re.split(r"[。！？；\n]", body[max(0, match.start() - 55):match.start()])[-1]
        named = {instrument: name for _, _, instrument, name in identity.mentions(prefix, day)}
        if len(named) == 1:
            actor, name = next(iter(named.items()))
            alias = match[1]
            if all(instrument == actor for _, _, instrument, _ in identity.mentions(alias, day)):
                definitions.setdefault(alias, set()).add((actor, name))
    aliases = {alias: next(iter(matches)) for alias, matches in definitions.items() if len(matches) == 1}
    if not aliases:
        return identity
    pattern = re.compile("|".join(re.escape(alias) for alias in sorted(aliases, key=len, reverse=True)))

    def mentions(text, when):
        existing = identity.mentions(text, when)
        explicit = [(m.start(), m.end(), *aliases[m[0]]) for m in pattern.finditer(text) if not any(
            m.start() < end and start < m.end() for start, end, _, _ in existing)]
        return sorted([*existing, *explicit])

    return SimpleNamespace(mentions=mentions, name_at=identity.name_at)


def focused_paragraphs(body, title, identity, day, issuer_link):
    """Keep connected paragraphs of short, directly attributed company stories."""
    if len(body) > 1_850 or len(issuer_link) != 1 or COMPARISON.search(title):
        return ()
    instrument = issuer_link[0][1]
    headline = {actor for _, _, actor, _ in identity.mentions(title, day)}
    if headline != {instrument} or {actor for _, _, actor, _ in identity.mentions(body, day)} != headline:
        return ()
    title_key = normal_literal(title)
    anchored = False
    spans = []
    for start, end, page, _ in evidence_spans(body, split_long=False):
        text = prose_text(body[start:end])
        if not 20 <= len(text) <= 550 or BYLINE.match(text) or normal_literal(text) == title_key:
            continue
        facts = [piece[0] for piece in SENTENCE.finditer(text) if substantive(piece[0])]
        contains_issuer = any(actor == instrument for fact in facts for actor, _ in news_actors(fact, identity, day))
        connected = anchored and (CONTEXT.match(text) or ANAPHORA.match(text) or CONNECTED.match(text))
        if (not (contains_issuer or connected) or COMPARISON.match(text)
                or not CLAUSE_END.search(text)):
            continue
        spans.append((start, end, page, text))
        anchored = True
    if spans:
        return {(instrument, identity.name_at(instrument, day) or title): spans}
    return ()


def company_facts(row, body, identity, day, relations):
    """Return whole fact spans grouped by the actor that can see them in training."""
    ranges = row.get("_readable_ranges")
    if ranges is None:
        return _company_facts(row, body, identity, day, relations)
    result = defaultdict(list)
    for start, end, page in ranges:
        for actor, spans in _company_facts(row, body[start:end], identity, day, relations).items():
            result[actor].extend((start + lo, start + hi, page + (pg or 1) - 1, text) for lo, hi, pg, text in spans)
    return result


def _company_facts(row, body, identity, day, relations):
    if not day or row.get("news_scope") == "macro":
        return {}
    result = defaultdict(list)
    observed_names = {}
    issuer_link = [link for link in relations if link[0] == "instrument"]
    if row["kind"] == "announcement" and len(issuer_link) != 1:
        return {}
    title = row.get("title", "")
    revision = list(forecast_revision_table(body)) if (row["kind"] == "announcement"
                                                     and FORECAST_REVISION_TITLE.search(title)) else []
    primary = ()
    if row["kind"] == "news":
        identity = article_identity(identity, day, body)
        if focus := focused_paragraphs(body, title, identity, day, issuer_link):
            return focus
        headlines = {instrument: name for _, _, instrument, name in identity.mentions(title, day)}
        if len(headlines) == 1:
            instrument, name = next(iter(headlines.items()))
            if any(actor == instrument for _, _, actor, _ in identity.mentions(body[:900], day)):
                primary = ((instrument, name),)
    title_actors = news_actors(title, identity, day) if row["kind"] == "news" else ()
    if not title_actors and row["kind"] == "news" and "股份有限公司" in title:
        title_actors = tuple({i: name for _, _, i, name in identity.mentions(title, day)}.items())
    previous = title_actors if len(title_actors) == 1 else ()
    previous_end = 0
    for span in fragments(body, complete_prose=row["kind"] == "announcement",
                          pdf_prose=row.get("parser") == "pdf-all-pages-text.v2",
                          reviewed_scan=row.get("parser") == "pdf-visual-transcript.v1"):
        if revision and (MONEY_CONTINUATION.match(span[-1]) or
                         any(start <= span[0] and span[1] <= end for start, end, *_ in revision)):
            continue
        if row["document_class"] == "periodic" and policy_template(span[-1]):
            continue
        if row["kind"] == "announcement":
            instrument, name = issuer_link[0][1], row.get("publisher")
            # The original disclosure identifies its reporting issuer. Do not count an unrelated actor's news.
            if not name:
                name = identity.name_at(instrument, day)
            units = [(span, ((instrument, name),), True)]
        else:
            units = news_units(body, span, identity, day)
        for unit, actors, mentions in units:
            if row["kind"] == "news":
                if not actors and not mentions and unit[0] - previous_end <= 520 and (
                    ANAPHORA.match(unit[-1]) or CONTEXT.match(unit[-1])
                ):
                    actors = previous
                if not actors and primary and ISSUER_ORDER.match(unit[-1]):
                    actors = primary
                # A separately named company in a continuation cannot inherit the former actor.
                if actors or mentions:
                    previous = actors if len(actors) == 1 else ()
                    previous_end = unit[1]
            for instrument, name in actors:
                observed_names.setdefault(instrument, identity.name_at(instrument, day) or name or row.get("symbol") or "")
                result[instrument].append(unit)
    if row["kind"] == "announcement" and row["document_class"] == "periodic":
        revision.extend(periodic_table(body))
    if revision:
        instrument = issuer_link[0][1]
        observed_names.setdefault(instrument, identity.name_at(instrument, day) or row.get("publisher") or "")
        result[instrument][:0] = revision
    return {(instrument, observed_names[instrument]): spans for instrument, spans in result.items()}


def fact_key(issuer, name, text):
    literal = normal_literal(text)
    if name:
        subject = normal_literal(name)
        literal = re.sub(r"^(?:(?:记者获悉|公告显示)[,，:：])", "", literal)
        literal = re.sub(r"^(?:本公司|公司)", subject, literal)
        literal = re.sub(r"^" + re.escape(subject) + r"(?:发布公告称|发布公告|公告称|披露称|表示)[:,，]?", subject,
                         literal)
    return sha((issuer + "\0" + literal).encode())[:32]


def pick_facts(row, spans, issuer, name, budget, profile):
    if row["kind"] == "news":
        heading = f"{name}\n{row.get('publisher') or row['provider']} · {row['published_raw']}"
    else:
        heading = source_metadata(row)
    limit = LIMITS[profile][row["document_class"]]
    seen = set()
    candidates = []
    for number, span in enumerate(spans):
        text = span[-1]
        key = fact_key(issuer, name, text)
        if key in seen:
            continue
        seen.add(key)
        table = (row["document_class"] == "periodic" and " | " in text
                 and bool(PERIOD_COLUMNS.search(text) or ANNUAL_SOURCE_COLUMNS.search(text)))
        quarterly_breakdown = table and "第一季度" in text and "第四季度" in text
        explicit = bool(QUANTITY.search(text))
        opening = number < 3 and span[0] < 3_500 and explicit
        explains = row["document_class"] == "periodic" and not table and bool(OPERATING_EXPLANATION.search(text))
        priority = (opening and not table, quarterly_breakdown, table, bool(PROTECTION.search(text)), explains, explicit,
                    min(len(ECONOMIC.findall(text)), 3))
        candidates.append((priority, span, key))
    # Only useful passages are tokenized, and batching bounding both work and memory keeps large PDFs cheap.
    ranked = sorted(candidates, key=lambda x: (x[0], -x[1][0]), reverse=True)[:96]
    costs = budget.counts([span[-1] for _, span, _ in ranked])
    left = limit - budget.count(heading) - 2
    chosen = []
    for (_, span, key), cost in zip(ranked, costs, strict=True):
        if cost + 2 <= left:
            chosen.append((span, key))
            left -= cost + 2
    # Prose and table spans can share offsets even when only the table has a page number.
    chosen.sort(key=lambda item: (item[0][:2], item[0][2] is not None, item[0][2:], item[1]))
    while chosen:
        packed = heading + "\n" + "\n".join(span[-1] for span, _ in chosen)
        count = budget.count(packed)
        if count <= limit:
            return packed, [dict(start=s[0], end=s[1], page=s[2], rendered=s[-1]) for s, _ in chosen], count, [
                key for _, key in chosen], len(candidates)
        chosen.pop()
    return "", [], 0, [], len(candidates)
