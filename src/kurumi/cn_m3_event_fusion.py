"""Render corroborating evidence as one dated financial event."""

from __future__ import annotations

import re
import unicodedata
from datetime import timedelta
from decimal import Decimal
from functools import lru_cache

from .cn_m3_context import compact_publication_days, compact_reporting_columns, render_petroleum_week
from .cn_m3_semantics import financial_normal_form, numeric_marks, reduce_repeated_context, statistical_period
from .cn_text_corpus import reporting_period
from .text_input import render_evidence

EVENT_FUSION_SELECTION = "cn-m3-event-fusion.v1"
DATED_EVENT_FUSION_SELECTION = "cn-m3-event-fusion.v2"
DETAIL_EVENT_FUSION_SELECTION = "cn-m3-event-fusion.v3"
SHARED_FINANCIAL_VALUES_SELECTION = "cn-m3-event-fusion.v4"
DETAIL_EVENT_FUSION_SELECTIONS = frozenset((DETAIL_EVENT_FUSION_SELECTION, SHARED_FINANCIAL_VALUES_SELECTION))
DATED_EVENT_FUSION_SELECTIONS = DETAIL_EVENT_FUSION_SELECTIONS | {DATED_EVENT_FUSION_SELECTION}
EVENT_FUSION_SELECTIONS = DATED_EVENT_FUSION_SELECTIONS | {EVENT_FUSION_SELECTION}
RETAIN_V1_COLUMN = "retain_v1_rendering"
EVENT_DETAIL_COLUMN = "event_detail_fusion"
SHARED_FINANCIAL_VALUES_COLUMN = "shared_financial_values"
_CONTRACT = re.compile(r"(?:合同|订单)")
_AWARD = re.compile(r"(?:签订|签署|订立|获得|获签|斩获|中标)")
_REVISION_OR_INTENT = re.compile(r"修订|修正|更正|撤回|解除|终止|取消|未签|不签|拟签|意向|补充协议|框架协议")
_CONTRACT_TARGET = re.compile(r"([A-Za-z\u4e00-\u9fff0-9·、—（）()]{2,45})(?:合同|订单)")
_TARGET_PREFIX = re.compile(r"^(?:了|一[份项笔个]|日常经营|正在履行|上述|本次|该|重大|总额|关于|"
                            r"有关|签订|签署|获得|获签|中标|采购|销售|新增)+")
_GENERIC_TARGETS = frozenset({"供货", "采购", "销售", "设备", "项目", "商务", "订货", "经营", "日常", "重大"})
_DIRECTION = re.compile(r"(采购|销售|供应|供货)$")
_VALUE = r"(?P<amount>\d+(?:,\d{3})*(?:\.\d+)?)\s*(?P<unit>亿元|万元|元)"
_CONTRACT_VALUE = re.compile(r"(?:合同(?:总)?金额|订单(?:总)?金额|合同价款)(?:合计|共计|总计|为|达|约)?"
                             r"[：:\s]*(?:人民币)?\s*" + _VALUE)
_SIGNED_VALUE = re.compile(r"(?:签订|签署|获得|获签)(?:了|一[份项笔个])?\s*(?:人民币)?\s*" + _VALUE +
                           r"(?=[\u4e00-\u9fff]{2,22}(?:合同|订单))")
_SCALES = {"亿元": 100_000_000, "万元": 10_000, "元": 1}
_FORECAST_REPORT = re.compile(r"预告|预计|预测|传闻|快报|修订|更正|问询|提示|延期|摘要")
_FILING = re.compile(r"定期报告|年度报告|季度报告|半年度报告|年报|季报|半年报|财报|业绩")
_NAMED_RULE = re.compile(r"《([^《》]{10,90}(?:规定|规则|办法|决定|通告|条例|方案|措施))》")
_OBSERVATION = re.compile(r"居民消费价格|工业生产者(?:出厂|购进)价格|CPI|PPI|PMI|采购经理指数|"
                          r"城镇调查失业率|规模以上工业增加值|社会消费品零售总额|社会融资规模|"
                          r"国民生产总值|居民人均可支配收入|国内生产总值|进出口总值|货物贸易")
_ACTION_CLAIM = re.compile(r"签订|签署|中标|投产|终止|并购|减持|增持|支付|关税|修订|正式施行|净利润|营业收入")
_EVENT_DAY = re.compile(r"(?<!\d)(?:20\d{2}年)?\d{1,2}月\d{1,2}日")
_EPISODE_SPLIT = re.compile(r"[。；！？\n]+")
_UNCERTAIN_AMOUNT = re.compile(r"美元|欧元|港元|日元|约|预计|拟|上限|最高|至\d|不超过|不少于|不低于")
_BOILERPLATE = re.compile(r"^(?:根据双方(?:签署|签订)的合同约定|按双方合同约定)[，,]?")
_EVENT_DETAIL = re.compile(r"占.{2,30}(?:营收|营业收入|营业总收入)|尚需|验收|履约|交付|收入确认|"
                           r"生效|取决于|支付|不确定|终止|违约|续签")
_GROUPED_DIGITS = re.compile(r"(?<=\d)[,，](?=\d{3}(?:[,.，|％%元\s]|$))")
_TABLE_VALUE_PRECISION = re.compile(r"(\|[-+−]?\d+\.\d*?[1-9])0+(?=%?[|\n]|$)|(\|[-+−]?\d+)\.0+(?=%?[|\n]|$)")
_TABLE_ROW = re.compile(r"^[^|\n]{2,54}\|(?:[-+−]?\d|不适用)")
_SAFE_PHRASES = {
    "较上年同期增长": "同比增长", "较上年同期下降": "同比下降",
    "较上年同期增加": "同比增加", "较上年同期减少": "同比减少",
    "较去年同期增长": "同比增长", "较去年同期下降": "同比下降",
    "占上一年度营业收入的": "占上年营收", "占公司上一年度营业收入的": "占公司上年营收",
    "在未来两年内": "未来两年内", "收入的确认": "收入确认",
    "将根据实际交付进度进行": "将按实际交付进度",
    "本合同的签订与履行": "本合同签订与履行",
    "公司与交易对方不存在关联关系": "公司与交易对方无关联关系",
    "单位：元 币种：人民币": "单位：人民币元", "单位：元币种：人民币": "单位：人民币元",
}
_SAFE_PHRASE = re.compile("|".join(re.escape(phrase) for phrase in _SAFE_PHRASES))
_DATED_EQUIVALENTS = {
    "公司在报告期内": "公司报告期内",
    "本报告期内": "本报告期",
    "截至本报告期末": "截至报告期末",
    "较上年同期增减": "同比增减",
    "比上年同期增减": "同比增减",
    "较去年同期增长了": "同比增长",
    "较去年同期下降了": "同比下降",
    "同比增长了": "同比增长",
    "同比下降了": "同比下降",
    "较上年同期相比": "同比",
    "发布的数据显示，": "发布数据：",
    "公布的数据显示，": "公布数据：",
}
_DATED_PHRASE = re.compile("|".join(re.escape(phrase) for phrase in _DATED_EQUIVALENTS))
_TABLE_LABELS = {
    "单位：元 币种：人民币 审计类型：未经审计": "单位：人民币元，未经审计",
    "单位：元 币种:人民币 审计类型：未经审计": "单位：人民币元，未经审计",
    "本报告期末|上年末|较上年末增减": "本期末|上年末|增减",
    "本报告期|上年同期|同比增减": "本期|上年同期|同比",
    "本报告期|上年同期|同比增减|变动原因": "本期|上年同期|同比|变动原因",
    "项目|本期发生额|上期发生额": "发生额|本期|上期",
    "项目|本期金额|上期金额": "金额|本期|上期",
    "年初至报告期末|上年初至上年报告期末|比上年同期增减（%）": "年初至期末|上年同期|同比（%）",
    "本报告期末|上年末\n增减": "本期末|上年末|增减",
}
_TABLE_HEADER = re.compile("^(" + "|".join(map(re.escape, _TABLE_LABELS)) + ")$", re.M)
_COMPLETE_SENTENCE = re.compile(r"(?<=[。！？])")
_RELATIVE_REFERENCE = re.compile(r"昨[日天]|今[日天]|日前|先前|此前|次日|同日|报告期|本[年月期周]|"
                                 r"去[年月]|上[年月周]|下[年月周]|当日|同期|当期|近日|本次|此次")
_OFFICIAL_PRICE = re.compile(
    r"(?P<period>20\d{2}年[^，]{1,28})，国家统计局监测的流通市场(?P<product>[^，]{1,85})"
    r"均价(?P<price>-?\d+(?:\.\d+)?)(?P<unit>元/(?:吨|千克|张))，较上期变动"
    r"(?P<change>-?\d+(?:\.\d+)?)(?P=unit)（(?P<ratio>-?\d+(?:\.\d+)?)%）。"
)
_TRADE_FLOW = re.compile(r"^(?=.*(?:进口|出口|装运|出口商|通关|关税))(?=.*\d[\d,.]*(?:万|亿|元|美元|"
                         r"公吨|吨|磅|蒲式耳|桶|包|个月|月龄|天|%|％))")
_TRADE_ACTION = re.compile(r"启动(?:到期复审|现有反倾销措施复审|反倾销调查|反倾销措施适用范围评估)|"
                           r"初步认定存在(?:倾销|可诉补贴)|驳回启动反倾销调查|"
                           r"倾销初步裁定|终止(?:反倾销|调查)|取消.{0,25}上限|继续或恢复倾销")


@lru_cache(maxsize=18_000)
def official_price_fields(text):
    if match := _OFFICIAL_PRICE.fullmatch(text):
        return tuple(match[name] for name in ("period", "product", "price", "unit", "change", "ratio"))
    return None


def measured_scope_fact(document, text):
    if document["scope"] == "industry" and document.get("topic") == "industry_price":
        return bool(official_price_fields(text))
    if document["scope"] == "other" and document.get("topic") in {"external_shock", "trade_policy"}:
        return bool(_TRADE_FLOW.search(text) or _TRADE_ACTION.search(text))
    return False


def render_price_event(document, positions):
    if document.get("provider") != "NBS-production-material-decade" or document.get("topic") != "industry_price":
        return None
    prices = [official_price_fields(document["input_parts"][i]) for i in positions]
    if not prices or not all(prices) or len({item[0] for item in prices}) != 1:
        return None
    period = prices[0][0]
    lines = [f"{product} {price}{unit}，变动{change}{unit}（{ratio}%）"
             for _, product, price, unit, change, ratio in prices]
    heading = f"国家统计局 · {document['published_local_day']}\n{period}流通市场均价（较上期）"
    return heading + "\n" + "。\n".join(lines)


@lru_cache(maxsize=55_000)
def compact_event_part(text, *, dated=False):
    if "|" in text:
        text = _GROUPED_DIGITS.sub("", text)
        text = _TABLE_VALUE_PRECISION.sub(lambda m: m[1] or m[2], text)
        if dated:
            text = _TABLE_HEADER.sub(lambda m: _TABLE_LABELS[m[0]], text)
    if dated:
        text = _DATED_PHRASE.sub(lambda m: _DATED_EQUIVALENTS[m[0]], text)
    return _SAFE_PHRASE.sub(lambda m: _SAFE_PHRASES[m[0]], text)


_EQUAL_REVENUE_ROWS = re.compile(
    r"^(?:一、)?营业总收入\|(?P<cells>[+−\-\d.]+(?:\|[+−\-\d.]+)+)"
    r"\n其中[:：]营业收入\|(?P=cells)$",
    re.M,
)


def share_revenue_values(text):
    """Keep both accounting roles with their shared cells in the original columns."""
    return _EQUAL_REVENUE_ROWS.sub(r"营业总收入（其中营业收入同值）|\g<cells>", text)


def monthly_industry_heading(document, positions):
    if document.get("provider") != "NBS-industry-monthly-original":
        return None
    title, _, source = document["input_heading"].partition("\n")
    sector, delimiter, covered = title.partition(" · ")
    if not delimiter or source != f"国家统计局 · {document['published_local_day']}":
        return None
    period = statistical_period(covered)
    if period and all(sector in part and statistical_period(part) == period
                      for part in selected_text(document, positions)):
        return source
    return None


def same_industry_release(first, other):
    left, lpos, _ = first
    right, rpos, _ = other
    return bool(
        left["scope"] == right["scope"] == "industry" and left["kind"] == right["kind"] == "news"
        and not (left.get("is_update") or right.get("is_update"))
        and left.get("source_url") and left["source_url"] == right.get("source_url")
        and left["available_at"] == right["available_at"] and left.get("topic") == right.get("topic")
        and (heading := monthly_industry_heading(left, lpos)) and heading == monthly_industry_heading(right, rpos)
    )


def event_parts(document, parts, *, dated=False, shared_values=False):
    rendered = []
    table = {}
    for part in parts:
        compact = compact_event_part(part, dated=dated)
        if "|" in compact and document.get("document_class") == "periodic":
            if shared_values and document["kind"] == "announcement":
                compact = share_revenue_values(compact)
            lines = compact.split("\n")
            first = next((i for i, line in enumerate(lines) if _TABLE_ROW.match(line)), 0)
            if 0 < first <= 5 and "|" in "\n".join(lines[:first]):
                header = tuple(lines[:first])
                if header in table:
                    rendered[table[header]] += "\n" + "\n".join(lines[first:])
                    continue
                table[header] = len(rendered)
        rendered.append(compact)
    return reduce_repeated_context(document, rendered)


def render_event_evidence(document, positions, *, dated=False, detail=False, shared_values=False):
    if not positions:
        return render_evidence(document, positions)
    if detail and (price_event := render_price_event(document, positions)):
        return price_event
    parts = event_parts(document, selected_text(document, positions), dated=dated, shared_values=shared_values)
    heading = document["input_heading"]
    if shared_values and (source := monthly_industry_heading(document, positions)):
        return source + "\n" + "\n".join(parts)
    if document["scope"] == "company" and document["kind"] == "news":
        name, delimiter, posted = heading.partition(" · ")
        if delimiter and parts[0].startswith(name) and len(name) >= 3:
            heading = posted
    elif dated:
        title, separator, posted = heading.rpartition(" · ")
        if separator and len(title) >= 10 and any(
            part == title or (part.startswith(title) and part[len(title)] in "，。；：,:;\n") for part in parts
        ):
            heading = posted
        elif document["scope"] == "industry" and document.get("provider") == "NBS-industry-original":
            sector, _, publisher = title.partition(" · ")
            if sector and publisher == "国家统计局" and any(sector in part for part in parts):
                heading = publisher + separator + posted
    return heading + "\n" + "\n".join(parts)


def amount(match):
    return Decimal(match["amount"].replace(",", "")) * _SCALES[match["unit"]]


def contract_target(text):
    subject = text.rsplit("：", 1)[-1].rsplit(":", 1)[-1]
    action = _AWARD.search(subject)
    focus = subject[action.end():] if action else subject
    if match := _CONTRACT_TARGET.search(focus):
        raw = _TARGET_PREFIX.sub("", match[1])
        raw = re.sub(r"^(?:\d+(?:\.\d+)?(?:亿元|万元|元))", "", raw)
        raw = financial_normal_form(raw)
        match_dir = _DIRECTION.search(raw)
        obj = raw[:match_dir.start()] if match_dir else raw
        if len(obj) >= 2:
            return obj, match_dir[0] if match_dir else "", raw
    return "", "", ""


@lru_cache(maxsize=12_000)
def descriptor(title, parts):
    title = unicodedata.normalize("NFKC", title)
    if _FILING.search(title) and not _FORECAST_REPORT.search(title):
        if period := reporting_period(title):
            return ("report", period)
    if not _CONTRACT.search(title) or _REVISION_OR_INTENT.search(title):
        return None
    objects = [value for content in (title, *parts[:6]) if (value := contract_target(content))[0]]
    if not objects:
        return None
    obj, direction, raw = objects[0]
    # Titles that only name generic contract types need an identifiable project in the prose.
    if obj in _GENERIC_TARGETS - {"设备"}:
        named = next((v for v in objects[1:] if v[0] not in _GENERIC_TARGETS and len(v[0]) >= 4), None)
        if named is None:
            return None
        obj, direction, raw = named
    amounts = set()
    for part in (title, *parts[:6]):
        for match in (*_CONTRACT_VALUE.finditer(part), *_SIGNED_VALUE.finditer(part)):
            surroundings = part[max(0, match.start() - 5):match.end()]
            if not _UNCERTAIN_AMOUNT.search(surroundings):
                amounts.add(amount(match))
    if len(amounts) > 1:
        return None
    return "contract", obj, direction, raw, next(iter(amounts), None)


def event_descriptor(document):
    if document["scope"] != "company" or not document.get("issuer_id") or document.get("is_update"):
        return None
    if "_fusion_descriptor" not in document:
        document["_fusion_descriptor"] = descriptor(document["title"], tuple(document["input_parts"][:6]))
    return document["_fusion_descriptor"]


@lru_cache(maxsize=24_000)
def recorded_anchors(title, topic, parts):
    # Identical material claims can identify an event even when headlines use different names.
    claims = set()
    rules = set(_NAMED_RULE.findall(title))
    observations, dated_claims = set(), set()
    for part in parts:
        for unit in _EPISODE_SPLIT.split(part):
            if not 20 <= len(unit) <= 210:
                continue
            if _ACTION_CLAIM.search(unit) and numeric_marks(unit):
                claim = financial_normal_form(unit)
                claims.add(claim)
                if _EVENT_DAY.search(unit):
                    dated_claims.add(claim)
            if metric := _OBSERVATION.search(unit):
                if (period := statistical_period(unit) or statistical_period(title)) and (values := numeric_marks(unit)):
                    observations.add((topic, metric[0], period, values))
        rules.update(_NAMED_RULE.findall(part))
    return claims, rules, observations, dated_claims


def same_recorded_event(left, right, *, cross_day=False):
    days = abs((left["published_local_day"] - right["published_local_day"]).days)
    if (left.get("is_update") or right.get("is_update") or left["scope"] != right["scope"]
            or days > (2 if cross_day else 0)):
        return False
    if not left.get("source_url") or left["source_url"] == right.get("source_url"):
        return False
    if left["scope"] == "company":
        if (not left.get("issuer_id") or left["issuer_id"] != right.get("issuer_id")
                or left.get("instrument_id") != right.get("instrument_id")):
            return False
        if bool(_FORECAST_REPORT.search(left["title"])) != bool(_FORECAST_REPORT.search(right["title"])):
            return False
    elif left.get("topic") != right.get("topic") or left.get("targets") != right.get("targets"):
        return False
    a, b = (recorded_anchors(d["title"], d.get("topic"), tuple(d["input_parts"][:8])) for d in (left, right))
    if left["scope"] == "company":
        return bool(a[3] & b[3] if days else a[0] & b[0])
    if days:
        if _FORECAST_REPORT.search(left["title"]) or _FORECAST_REPORT.search(right["title"]):
            return False
        return bool(a[2] & b[2])
    return bool(a[1] & b[1] or a[2] & b[2])


def compatible(first, other, *, cross_day=False):
    left, first_signature = first
    right, other_signature = other
    if first_signature is None or other_signature is None:
        return same_recorded_event(left, right, cross_day=cross_day)
    if (first_signature[0] != other_signature[0] or left["issuer_id"] != right["issuer_id"]
            or left["instrument_id"] != right["instrument_id"]):
        return False
    days = abs((left["published_local_day"] - right["published_local_day"]).days)
    if first_signature[0] == "report":
        return days == 0 and first_signature == other_signature and left["kind"] != right["kind"]
    _, product, direction, target, value = first_signature
    _, other_product, other_direction, other_target, other_value = other_signature
    if product != other_product or (direction and other_direction and direction != other_direction):
        return False
    if value is not None and other_value is not None:
        if cross_day and days and (
            not left.get("source_url") or left.get("source_url") == right.get("source_url")
            or product in _GENERIC_TARGETS
        ):
            return False
        return days <= 1 and value == other_value
    # In the absence of an amount on both editions, require the same dated named target.
    return days == 0 and target == other_target and (
        direction and (value is not None or other_value is not None) or len(product) >= 8
    )


def compatible_members(a, b, *, cross_day=False):
    if compatible((a[0], a[2]), (b[0], b[2]), cross_day=cross_day):
        return True
    if cross_day and a[0]["published_local_day"] != b[0]["published_local_day"]:
        return False
    left, right = a[2], b[2]
    return bool(left and right and left[0] == right[0] == "contract" and left[1] == right[1]
                and (left[-1] is None or right[-1] is None or left[-1] == right[-1])
                and (not left[2] or not right[2] or left[2] == right[2]))


def selected_text(document, positions):
    return [document["input_parts"][i] for i in positions]


def shorter_award(text, name, signature, earlier_text):
    _, product, _, _, value = signature
    if value is None or not name or not earlier_text:
        return text
    chunks = re.split(r"[，。]|(?<!\d),(?!\d)", text, maxsplit=2)
    if len(chunks) != 3 or not _EVENT_DETAIL.search(chunks[2]):
        return text
    action = _AWARD.search(chunks[0])
    repeated = _CONTRACT_VALUE.fullmatch(chunks[1].strip())
    if not action or not repeated or _UNCERTAIN_AMOUNT.search(chunks[1]) or amount(repeated) != value:
        return text
    if chunks[0][:action.start()].strip().removesuffix("已") not in {name, "公司", "本公司"}:
        return text
    lead_objects = {"重大" + product, product, product + "采购", product + "供货", product + "供应"}
    if chunks[0][action.end():].strip().removeprefix("了").removesuffix("合同").removesuffix("订单") not in lead_objects:
        return text
    if action[0] not in {"获得", "获签", "签订", "签署"} or not any(
        (contract_target(block)[0] == product and (earlier := _AWARD.search(block))
         and (action[0] == "获得" or earlier[0] in {"签订", "签署", "订立", "获签"})
         and any(amount(m) == value for m in (*_SIGNED_VALUE.finditer(block), *_CONTRACT_VALUE.finditer(block))))
        for block in earlier_text
    ):
        return text
    # The retained clause adds a ratio, timing, condition or similar information to the same contract.
    return chunks[2].lstrip()


def repeated_contract_value(text, signature, earlier_text):
    initial, separator, detail = text.partition("，")
    if not separator or not _EVENT_DETAIL.search(detail):
        return text
    repeated = _CONTRACT_VALUE.fullmatch(initial)
    if not repeated or _UNCERTAIN_AMOUNT.search(initial) or amount(repeated) != signature[-1]:
        return text
    for block in earlier_text:
        if contract_target(block)[0] != signature[1]:
            continue
        for match in (*_SIGNED_VALUE.finditer(block), *_CONTRACT_VALUE.finditer(block)):
            if amount(match) == signature[-1] and not _UNCERTAIN_AMOUNT.search(block[max(0, match.start()-5):match.end()]):
                return detail.lstrip()
    return text


def render_bundle(bundle, *, dated=False, detail=False, shared_values=False):
    if len(bundle) == 1:
        document, positions, _ = bundle[0]
        return render_event_evidence(document, positions, dated=dated, detail=detail, shared_values=shared_values)
    ordered = sorted(bundle, key=lambda row: (
        row[0]["available_at"], row[0]["kind"] != "news", row[0]["doc_version_id"],
    ))
    anchor, anchor_positions, signature = ordered[0]
    heading = monthly_industry_heading(anchor, anchor_positions) if shared_values else None
    heading = heading or anchor["input_heading"]
    is_contract = signature is not None and signature[0] == "contract"
    name = next((d["input_heading"].split(" · ", 1)[0] for d, _, _ in ordered if d["kind"] == "news"), "")
    parts, text_blocks = [], []
    stated = set()
    for document, positions, proof in ordered:
        source = selected_text(document, positions)
        short = [shorter_award(part, name, proof, parts)
                 if is_contract and document is not anchor and proof and proof[0] == "contract" else part
                 for part in source]
        if detail and is_contract and document is not anchor and proof and proof[0] == "contract":
            short = [repeated_contract_value(part, proof, parts) for part in short]
        if is_contract and document is not anchor:
            short = [_BOILERPLATE.sub("", text) for text in short]
        if document["published_local_day"] != anchor["published_local_day"] or (
            is_contract and document["kind"] != anchor["kind"]
        ):
            label = "公告" if document["kind"] == "announcement" else "报道"
            text_blocks.append(f"{label} · {document['published_local_day']}")
        if document["kind"] != anchor["kind"] and not is_contract:
            # Earnings numbers require their original report title and period.
            text_blocks.append(document["title"])
        rendered = event_parts(document, short, dated=dated, shared_values=shared_values)
        if dated:
            for part in rendered:
                clauses = []
                for clause in _COMPLETE_SENTENCE.split(part):
                    if (len(clause) >= 20 and clause.endswith(("。", "！", "？")) and "\n" not in clause
                            and not _RELATIVE_REFERENCE.search(clause)):
                        if clause in stated:
                            continue
                        stated.add(clause)
                    clauses.append(clause)
                if compact := "".join(clauses).strip():
                    text_blocks.append(compact)
        else:
            text_blocks.extend(rendered)
        parts.extend(source)
    return heading + "\n" + "\n".join(text_blocks)


def fuse_sections(news, announcements, *, cross_day=False, detail=False, shared_values=False, compact_context=False):
    """Return both text sections from selected, already validated evidence ordinals."""
    bundles = []
    by_publication_day = {}
    offsets = (0, -1, 1, -2, 2) if cross_day else (0,)
    for document, positions in (*news, *announcements):
        signature = event_descriptor(document)
        row = document, positions, signature
        scope, day = document["scope"], document["published_local_day"]
        key = scope, day
        candidates = (bundle for offset in offsets
                      for bundle in by_publication_day.get((scope, day + timedelta(days=offset)), ()))
        for bundle in candidates:
            anchor = bundle[0]
            if ((shared_values and same_industry_release(anchor, row)) or
                compatible((anchor[0], anchor[2]), (document, signature), cross_day=cross_day)) and all(
                    (shared_values and same_industry_release(member, row)) or
                    compatible_members(member, row, cross_day=cross_day) for member in bundle[1:]
                ):
                bundle.append(row)
                break
        else:
            new = [row]
            bundles.append(new)
            by_publication_day.setdefault(key, []).append(new)

    out_news, out_announcements = [], []
    for bundle in bundles:
        sink = out_news if any(d["kind"] == "news" for d, _, _ in bundle) else out_announcements
        document, positions, _ = bundle[0]
        block = render_petroleum_week(document, positions) if compact_context and len(bundle) == 1 else None
        if block is None:
            block = render_bundle(bundle, dated=cross_day, detail=detail, shared_values=shared_values)
        if compact_context:
            block = compact_publication_days(block)
            if any(d["document_class"] == "periodic" for d, _, _ in bundle):
                block = compact_reporting_columns(block)
        sink.append(block)
    return {"news": tuple(out_news), "announcements": tuple(out_announcements)}
