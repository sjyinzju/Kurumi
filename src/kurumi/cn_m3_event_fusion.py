"""Render corroborating evidence as one dated financial event."""

from __future__ import annotations

import re
import unicodedata
from decimal import Decimal
from functools import lru_cache

from .cn_m3_semantics import financial_normal_form, numeric_marks, reduce_repeated_context, statistical_period
from .cn_text_corpus import reporting_period
from .text_input import render_evidence

EVENT_FUSION_SELECTION = "cn-m3-event-fusion.v1"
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


@lru_cache(maxsize=55_000)
def compact_event_part(text):
    if "|" in text:
        text = _GROUPED_DIGITS.sub("", text)
        text = _TABLE_VALUE_PRECISION.sub(lambda m: m[1] or m[2], text)
    return _SAFE_PHRASE.sub(lambda m: _SAFE_PHRASES[m[0]], text)


def event_parts(document, parts):
    rendered = []
    table = {}
    for part in parts:
        compact = compact_event_part(part)
        lines = compact.split("\n")
        if "|" in compact and document.get("document_class") == "periodic":
            first = next((i for i, line in enumerate(lines) if _TABLE_ROW.match(line)), 0)
            if 0 < first <= 5 and "|" in "\n".join(lines[:first]):
                header = tuple(lines[:first])
                if header in table:
                    rendered[table[header]] += "\n" + "\n".join(lines[first:])
                    continue
                table[header] = len(rendered)
        rendered.append(compact)
    return reduce_repeated_context(document, rendered)


def render_event_evidence(document, positions):
    if not positions:
        return render_evidence(document, positions)
    parts = event_parts(document, selected_text(document, positions))
    heading = document["input_heading"]
    if document["scope"] == "company" and document["kind"] == "news":
        name, delimiter, posted = heading.partition(" · ")
        if delimiter and parts[0].startswith(name) and len(name) >= 3:
            heading = posted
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
    observations = set()
    for part in parts:
        for unit in _EPISODE_SPLIT.split(part):
            if not 20 <= len(unit) <= 210:
                continue
            if _ACTION_CLAIM.search(unit) and numeric_marks(unit):
                claims.add(financial_normal_form(unit))
            if metric := _OBSERVATION.search(unit):
                if (period := statistical_period(unit) or statistical_period(title)) and (values := numeric_marks(unit)):
                    observations.add((topic, metric[0], period, values))
        rules.update(_NAMED_RULE.findall(part))
    return claims, rules, observations


def same_recorded_event(left, right):
    if (left.get("is_update") or right.get("is_update") or left["scope"] != right["scope"]
            or left["published_local_day"] != right["published_local_day"]):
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
        return bool(a[0] & b[0])
    return bool(a[1] & b[1] or a[2] & b[2])


def compatible(first, other):
    left, first_signature = first
    right, other_signature = other
    if first_signature is None or other_signature is None:
        return same_recorded_event(left, right)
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
        return days <= 1 and value == other_value
    # In the absence of an amount on both editions, require the same dated named target.
    return days == 0 and target == other_target and (
        direction and (value is not None or other_value is not None) or len(product) >= 8
    )


def compatible_members(a, b):
    if compatible((a[0], a[2]), (b[0], b[2])):
        return True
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


def render_bundle(bundle):
    if len(bundle) == 1:
        document, positions, _ = bundle[0]
        return render_event_evidence(document, positions)
    ordered = sorted(bundle, key=lambda row: (
        row[0]["available_at"], row[0]["kind"] != "news", row[0]["doc_version_id"],
    ))
    anchor, _, signature = ordered[0]
    heading = anchor["input_heading"]
    is_contract = signature is not None and signature[0] == "contract"
    name = next((d["input_heading"].split(" · ", 1)[0] for d, _, _ in ordered if d["kind"] == "news"), "")
    parts, text_blocks = [], []
    for document, positions, proof in ordered:
        source = selected_text(document, positions)
        short = [shorter_award(part, name, proof, parts)
                 if is_contract and document is not anchor and proof and proof[0] == "contract" else part
                 for part in source]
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
        text_blocks.extend(event_parts(document, short))
        parts.extend(source)
    return heading + "\n" + "\n".join(text_blocks)


def fuse_sections(news, announcements):
    """Return both text sections from selected, already validated evidence ordinals."""
    bundles = []
    same_day = {}
    for document, positions in (*news, *announcements):
        signature = event_descriptor(document)
        row = document, positions, signature
        key = document["scope"], document["published_local_day"]
        for bundle in same_day.get(key, ()):
            anchor = bundle[0]
            if compatible((anchor[0], anchor[2]), (document, signature)) and all(
                compatible_members(member, row) for member in bundle[1:]
            ):
                bundle.append(row)
                break
        else:
            new = [row]
            bundles.append(new)
            same_day.setdefault(key, []).append(new)

    out_news, out_announcements = [], []
    for bundle in bundles:
        sink = out_news if any(d["kind"] == "news" for d, _, _ in bundle) else out_announcements
        sink.append(render_bundle(bundle))
    return {"news": tuple(out_news), "announcements": tuple(out_announcements)}
