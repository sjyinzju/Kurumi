"""Conservative source-local compression and financial fact identity for M3."""

from __future__ import annotations

import re
import unicodedata
from functools import lru_cache
from hashlib import sha256

from .cn_text_corpus import reporting_period

# Phrases have the same meaning in the indicated syntax. Bare verbs and uncertainty
# markers are deliberately left alone. Frame normalization never replaces source data.
_EQUIVALENTS = {
    "归属于上市公司股东的净利润": "归母净利润",
    "归属于母公司所有者的净利润": "归母净利润",
    "归属于母公司股东的净利润": "归母净利润",
    "归属于上市公司普通股股东的净利润": "归属上市公司普通股股东净利润",
    "扣除非经常性损益后归属于上市公司股东的净利润": "扣非归母净利润",
    "归属于上市公司股东的扣除非经常性损益的净利润": "扣非归母净利润",
    "经营活动产生的现金流量净额": "经营现金流净额",
    "归属于上市公司股东的所有者权益": "归母权益",
    "归属于母公司所有者权益": "归母权益",
    "本报告期末比上年度末增减": "较上年末增减",
    "本报告期末比上年末增减": "较上年末增减",
    "本报告期比上年同期增减": "同比增减",
    "年初至报告期末比上年同期增减": "年初至期末同比增减",
    "上年度末": "上年末",
    "与上月相比": "较上月",
    "根据双方签署的合同约定": "按双方合同约定",
    "根据双方签订的合同约定": "按双方合同约定",
    "根据本协议的约定": "按本协议",
    "根据本合同的约定": "按本合同",
    "正式签署了": "正式签署",
    "正式签订了": "正式签订",
    "签署了一份": "签署一份",
    "签订了一份": "签订一份",
    "完成了交付": "完成交付",
    "主要是由于": "主要由于",
    "主要原因系": "主要原因是",
    "主要原因在于": "主要原因是",
    "截至本公告披露之日": "截至公告披露日",
    "自本公告披露之日起": "自公告披露日起",
    "截至目前为止": "截至目前",
    "自本协议签署之日起": "自本协议签署日起",
    "应当按照本合同的约定": "应按本合同",
    "在本报告期内": "本报告期内",
    "截至本报告期末": "截至报告期末",
    "对于本次交易而言": "就本次交易",
    "依据双方的约定": "按双方约定",
    "根据协议约定": "按协议约定",
    "根据合同约定": "按合同约定",
    "将会陆续": "将陆续",
    "货物的交付": "货物交付",
}
_EQUIVALENT = re.compile("|".join(re.escape(p) for p in sorted(_EQUIVALENTS, key=len, reverse=True)))
_COMPARE_DIRECTION = re.compile(r"(?<=同比)(?:上升|增加|上涨)(?=\s*[-+−]?\d)|(?<=同比)(?:减少|下滑|下跌)(?=\s*[-+−]?\d)")
_YEAR_COMPARISON = re.compile(r"(?:与(?:上年|去年)同期相比|较(?:上年|去年)同期)"
                              r"(?=\s*(?:增长|上升|增加|上涨|下降|减少|下滑|降低|下跌|回落|持平))")
_BYLINE = re.compile(r"^(?:新华财经|新华社)(?:[\u4e00-\u9fff]{2,10})?\d{1,2}月\d{1,2}日电"
                     r"(?:\s*[（(](?:记者\s*)?[^）)\n]{1,50}[）)])?\s*[，,]?\s*")
_HEAD_PREFIX = re.compile(r"^【(?:新华财经|新华解读|新华财经观察|财经分析|财经观察|行业观察|环球财经)】")
_FORMAT_SPACE = re.compile(r"(?<=\d)[ \u3000]+(?=[年月日期亿元万亿%％股吨台辆])|(?<=[年月日])[ \u3000]+(?=\d)")
_BRACKET_NUM = re.compile(r"(?<=\d),(?=\d{3}(?:[,.]|[^\d]|$))")
_DECIMAL = re.compile(r"(?<![A-Za-z0-9.])(-?\d+)\.(\d+)(?![\d.A-Za-z])")
_STRIP_LAYOUT = re.compile(r"[\s，,。；;：:（）()《》“”‘’「」【】|：]")
_FILING_TABLE = re.compile(r"[|│]|\n(?:单位|项目|报告期)")
_MARKERS = re.compile(
    r"尚需|仍需|尚未|未获|未经|不超过|不低于|不少于|不高于|至少|最多|最高|最低|"
    r"预计|预期|预告|拟|可能|或将|如果|若|只有|方可|除非|在.{0,12}条件下|取决于|"
    r"同比|环比|终止|撤销|修订|更正|取消|不确定|以.{2,15}为准|截至"
)
_NUMBERS = re.compile(r"[-−+]?\d+(?:[,，]\d{3})*(?:\.\d+)?")
_WEAK_CONTINUATION = re.compile(r"^(?:其中[，,:： ]*)?[-−+]?\d+(?:[.,]\d+)*(?:%|％)"
                                r"(?:已完成|正在|将于|尚未|涉及|分布|已开展)")
_NUMBER_FRAGMENT = re.compile(r"^\s*(?:合计|共计)?\s*[-+−]?\d[\d.,， ]*(?:万|亿)?"
                              r"(?:元|吨|股|辆|万股|%|％|个百分点)(?:资金占用费)?[。；;，, ]*$")
_ADMIN_TITLE = re.compile(r"(?:制度|议事规则|管理办法|工作细则|授权管理|工作规则|章程)(?:（修订）)?$")
_ADMIN_BODY = re.compile(r"^第[一二三四五六七八九十百零〇\d]+条|应当按照|应当制作|不得擅自|"
                         r"本制度(?:适用|由|自|所称)|档案(?:管理|保存)|依法履行")
_MATERIAL_ADMIN = re.compile(r"新规|正式发布|发布实施|新增|本次修订|自.{0,18}日起|"
                             r"提高.{0,12}上限|调低.{0,12}下限|拟变更|停止执行")
_POLICY_TOPICS = {"monetary", "fiscal", "market_rules"}
_HISTORIC_YEAR = re.compile(r"(20\d{2})年.{0,38}(?:试点|实施|施行|印发|发布|公告)")
_GENUINE_CURRENT = re.compile(r"此次|本次|刚刚|即日起|近日.{0,12}(?:宣布|下发|印发|发布)|"
                              r"正式(?:施行|生效)|延长|续期|本轮|新出台|今年起")
_EVENT_FAMILIES = (
    ("risk", r"被立案|行政处罚|不予核准|涉嫌|逾期|违约|停产|退市|破产|诉讼|判决|信用下降"),
    ("capital", r"回购|增持|减持|分红|派息|再融资|定增|募集资金|股权激励|配股|解禁"),
    ("transaction", r"收购|重组|合并|股权转让|资产出售|控股权|实控人变更"),
    ("orders", r"中标|合同|签约|订单|供货|交付|采购|协议"),
    ("operations", r"投产|达产|扩产|开工|产能|技术突破|获批|新产品|出货|产品上市"),
    ("earnings", r"业绩|营业(?:总)?收入|归母净利润|净利润|扭亏|亏损|盈利|现金流"),
    ("trade", r"关税|对华|进口|出口|反倾销|反补贴|禁运|通关|跨境"),
    ("supply", r"产量|库存|供应|供给|需求|价格|减产|开工率|产销"),
    ("policy", r"规则|政策|征求意见|措施|税率|降准|降息|财政|专项债"),
    ("capital_flow", r"资金|流入|流出|成交|持仓|申购|赎回|汇率|ETF|信用"),
)
_FAMILY_MATCH = tuple((name, re.compile(expr, re.I)) for name, expr in _EVENT_FAMILIES)
_EXPLICIT_PERIOD = re.compile(r"(20\d{2})年\s*(?:(\d{1,2})月(?:\s*(\d{1,2})日)?|"
                              r"(第?[一二三四]季度|上半年|下半年|前三季度|前[三四五六七八九十]个月|度))")
_SERIES = {"national_output", "prices", "pmi", "employment", "external_trade", "national_credit"}
_NAMED_MEASURE = re.compile(r"《([^《》]{8,90}(?:规定|规则|办法|决定|通告|协议|条例|方案))》")
_FILING_TITLE = re.compile(r"^(?P<body>.*?)\s*的公告(?=\s*·|\s*$)")
_FILING_INTRO = re.compile(r"^关于(?=本次|公司|调整|变更|签订|签署|收到|新增|实施|回购|增持|对外)")
_QUARTER_HEADERS = frozenset({
    "第一季度|第二季度|第三季度|第四季度", "本报告期|上年同期|同比增减", "本报告期|上年同期",
})
_SAME_OPEN = re.compile(r"^((?:本报告期内|报告期内|年初至报告期末)[，,:： ]*(?:本公司|本集团|公司))"
                        r"(?=实现|发生|完成|开展|销售|提供|取得|收到|支付|生产)")


@lru_cache(maxsize=24_000)
def compact_language(text):
    """Contract only recognized financial phrases and source-local reporting syntax."""
    headline = _BYLINE.sub("", text.strip())
    converted = _EQUIVALENT.sub(lambda m: _EQUIVALENTS[m[0]], headline)
    converted = _YEAR_COMPARISON.sub("同比", converted)
    converted = _FORMAT_SPACE.sub("", converted)
    # Keep table labels, column order and every cell. Space around delimiters has no meaning.
    if _FILING_TABLE.search(converted):
        converted = re.sub(r"[ \t]*[|│][ \t]*", "|", converted)
    # Removing these grammatical carriers preserves subject, date, amount and action.
    converted = re.sub(r"(?<=签订)(?:了)(?=一份|一项)", "", converted)
    converted = re.sub(r"(?<=签署)(?:了)(?=一份|一项)", "", converted)
    converted = re.sub(r"(确认)仍需依据(具体)?", r"\1仍取决于\2", converted)
    converted = re.sub(r"陆续完成交付", "陆续交付", converted)
    converted = re.sub(r"(?<=本公司)实现的(?=营业收入|净利润|归母净利润)", "", converted)
    return converted


@lru_cache(maxsize=24_000)
def financial_normal_form(source):
    text = unicodedata.normalize("NFKC", compact_language(source)).replace("−", "-")
    text = _COMPARE_DIRECTION.sub(lambda m: "增长" if m[0] in ("上升", "增加", "上涨") else "下降", text)
    text = _BRACKET_NUM.sub("", text)
    text = _DECIMAL.sub(lambda m: m[1] + ("." + tail if (tail := m[2].rstrip("0")) else ""), text)
    return _STRIP_LAYOUT.sub("", text).lower()


def numeric_marks(text, *, normalize_precision=False):
    values = (_BRACKET_NUM.sub("", m[0].replace("−", "-")) for m in _NUMBERS.finditer(
        unicodedata.normalize("NFKC", _BYLINE.sub("", text.strip()))))
    if normalize_precision:
        return tuple(value.rstrip("0").rstrip(".") if "." in value else value for value in values)
    return tuple(values)


def eligible_language(d, source):
    """Reject fragments that do not establish a usable claim or its economic scope."""
    trimmed = source.strip()
    if _NUMBER_FRAGMENT.fullmatch(trimmed):
        return False
    if d["scope"] == "company" and d["kind"] == "news" and _WEAK_CONTINUATION.match(trimmed):
        return False
    title = d["title"].strip()
    if d["kind"] == "announcement" and _ADMIN_TITLE.search(title) and _ADMIN_BODY.search(trimmed):
        return bool(_MATERIAL_ADMIN.search(trimmed) and _NUMBERS.search(trimmed))
    if d["topic"] in _POLICY_TOPICS and not _GENUINE_CURRENT.search(trimmed):
        old_actions = [int(m[1]) for m in _HISTORIC_YEAR.finditer(trimmed)]
        if len(old_actions) >= 2 and max(old_actions) < d["published_local_day"].year:
            return False
    return True


def compressed_heading(document):
    text = document["input_heading"]
    # The economic title and local publication date remain available to the model.
    text = _HEAD_PREFIX.sub("", re.sub(r"[ \t]+", " ", text.strip())).strip()
    if document["kind"] == "announcement":
        text = _FILING_TITLE.sub(lambda m: _FILING_INTRO.sub("", m["body"]), text)
        text = re.sub(r"(20\d{2})年第一季度报告", r"\1年一季报", text)
        text = re.sub(r"(20\d{2})年第三季度报告", r"\1年三季报", text)
    return text


def reduce_repeated_context(document, parts):
    if document["scope"] != "company" or len(parts) < 2:
        return parts
    result = []
    previous_header = previous_lead = None
    for text in parts:
        lines = text.split("\n", 2)
        header = None
        if (document.get("document_class") == "periodic" and len(lines) == 3
                and lines[0].startswith(("单位：", "单位:")) and lines[1] in _QUARTER_HEADERS):
            header = tuple(lines[:2])
        lead = _SAME_OPEN.match(text)
        if header and header == previous_header:
            result[-1] += "\n" + lines[2]
        elif lead and lead[1] == previous_lead and "\n" not in text:
            result[-1] = result[-1].rstrip("。；;") + "；" + text[len(lead[1]):]
        else:
            result.append(text)
        previous_header = header
        previous_lead = lead[1] if lead else None
    return result


def statistical_period(text):
    match = _EXPLICIT_PERIOD.search(text)
    if not match:
        return None
    if match[2]:
        return f"{match[1]}-{int(match[2]):02}-" + (f"{int(match[3]):02}" if match[3] else "")
    return match[1] + match[4].removeprefix("第")


def digest(*values):
    return sha256("\x1f".join(map(str, values)).encode()).hexdigest()[:24]


def material_identity(d, text, original_key):
    """Tie equivalent wording to the same subject and dated evidence."""
    actor = d["issuer_id"] or (d["scope"], tuple(sorted(d["targets"])), d["topic"])
    explicit = statistical_period(text)
    titled_period = reporting_period(d["title"]) if d["document_class"] == "periodic" else None
    anchor = explicit or titled_period or d["published_local_day"].isoformat()
    normal = financial_normal_form(text)
    if len(normal) < 14:
        return digest(actor, anchor, original_key)
    return digest(actor, anchor, normal, numeric_marks(text, normalize_precision=True))


def event_family(d, text):
    if d["document_class"] == "periodic":
        return "earnings"
    if d["scope"] in {"macro", "market", "industry", "other"}:
        return d["topic"]
    focus = text if len(text) <= 170 else d["title"] + text[:120]
    return next((name for name, expression in _FAMILY_MATCH if expression.search(focus)), "company_event")


def event_identity(d, text):
    """Group contemporaneous references to the same identifiable financial episode."""
    actor = d["issuer_id"] or (d["scope"], tuple(sorted(d["targets"])))
    family = event_family(d, d["title"])
    if d["document_class"] == "periodic":
        anchor = reporting_period(d["title"]) or d["version_group"]
    elif d["event_thread"] and not d["is_update"]:
        anchor = d["event_thread"]
    elif family in _SERIES and (period := statistical_period(text[:100]) or statistical_period(d["title"])):
        anchor = period
    elif family in _POLICY_TOPICS | {"policy"} and (
        measure := _NAMED_MEASURE.search(d["title"])
    ):
        anchor = (measure[1], d["published_local_day"])
    else:
        anchor = d["version_group"]
    return family + ":" + digest(actor, family, anchor)
