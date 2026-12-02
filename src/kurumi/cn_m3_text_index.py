"""Build the M3 point-in-time index using shared financial evidence and numeric anchors."""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import re
import shutil
import unicodedata
from bisect import bisect_right
from collections import Counter, defaultdict
from concurrent.futures import ProcessPoolExecutor, as_completed
from datetime import date
from decimal import Decimal
from functools import lru_cache
from heapq import merge
from pathlib import Path

import duckdb
import pyarrow as pa
import pyarrow.parquet as pq

from .cn_m3_context import CONTEXT_FORMAT
from .cn_m3_event_fusion import (
    DATED_EVENT_FUSION_SELECTION,
    DATED_EVENT_FUSION_SELECTIONS,
    DETAIL_EVENT_FUSION_SELECTION,
    EVENT_DETAIL_COLUMN,
    EVENT_FUSION_SELECTION,
    EVENT_FUSION_SELECTIONS,
    RETAIN_V1_COLUMN,
    SHARED_FINANCIAL_VALUES_COLUMN,
    SHARED_FINANCIAL_VALUES_SELECTION,
    compact_event_part,
    compatible,
    event_descriptor,
    fuse_sections,
    measured_scope_fact,
    monthly_industry_heading,
)
from .cn_m3_facts import FORMAT
from .cn_m3_industry import (
    OBSERVED_INDUSTRY_COLUMN,
    OBSERVED_INDUSTRY_CONTRACT,
    OBSERVED_INDUSTRY_FILE,
    OBSERVED_INDUSTRY_JOIN,
    OBSERVED_INDUSTRY_KEY,
    load_csrc_members,
)
from .cn_news_relevance import SCOPE_ORDER
from .cn_text_corpus import NativeBudget, reporting_period
from .cn_text_index import PARTS, REFS, UTC_TS, checked_anchor
from .cn_text_sources import file_hash, read_json, write_json
from .karpo_numeric import KARPO_CODE_REVISION
from .text_input import (
    BUDGET,
    TRAIN_CONDITIONS,
    compact_evidence_applicable,
    fact_positions,
    material_keys,
    nonduplicate_news_parts,
    render_evidence,
    section_text,
)

CAPS = {"news": (235, 860), "announcement": (580, 1000)}
JOINT_CAP = 1600
ENHANCED_JOINT_CAP = 1840
SCOPE_BITS = {scope: 1 << i for i, scope in enumerate(SCOPE_ORDER)}
RECURRING = {"national_output", "prices", "pmi", "employment", "external_trade", "national_credit"}
ACCOUNTING_TABLE = re.compile(r"营业总?收入|归母净利润|股东的净利润|每股收益|经营活动现金流|非经常性损益|总资产")
COLUMN_PERIOD = re.compile(r"上年同期|上年末|第一季度.*第四季度|本报告期|本期金额|报告期末|20\d{2}年")
RELEVANT_DETAIL = re.compile(r"尚需|仍需|验收|收入确认|实际交付|重大不确定|业绩承诺|重大差异|"
                             r"导致|主要原因|主要由于|不予核准|违约|前置条件|付款条件|预付款")
BACKGROUND_VIEW = re.compile(r"(分析师|专家|研报|策略|市场人士|展望).{0,14}(认为|表示|预计|指出|判断)|"
                             r"有望|值得期待|多数观点认为|市场普遍认为|有[助利]于|预计|判断|值得关注|"
                             r"未来可能|风险偏好|市场情绪")
SOURCE_DATE = re.compile(r"(?:20\d{2}年)?\d{1,2}月\d{1,2}[日号]|[12]\d{3}-\d{2}-\d{2}")
CONCRETE_DETAIL = re.compile(r"\d|百分之|[一二三四五六七八九两十百千]+(?:万元|亿元|美元|港元|万股|万套|吨|日|月|年)|"
                              r"签署|确认|导致|修订|生效|更正|宣布|决定|前提|由此|不超过|不低于|可能性|"
                              r"纳入|实施|上调|下调|停产|复产|取消|豁免|征收|下发|起诉|裁定|暂缓")
BACKGROUND_PROTECTION = re.compile(r"首(?:次|套|家|轮)|新规|新政|生效|正式|试点|撤回|修改|修订|更正|"
                                   r"货币政策操作|决定|公告|通知|宣布|发布会|终止|取消|豁免|实施|政策利率")
ANNUAL = re.compile(r"^(?:(20\d{2})年(?:度)?[，, ]*)?(?:本公司|公司|本集团)?"
                    r"(?:实现|的)?(营业总?收入|营业收入|归属于(?:(?:上市公司|母公司)股东|母公司所有者)的净利润|"
                    r"经营活动产生的现金流量净额|资产总额|负债总额)(?:为|达|达到|共计)?[：: ]*"
                    r"([-−+]?\d+(?:,\d{3})*(?:\.\d+)?)\s*(元|万元|亿元)[。.]?$")
FIN_FIELD = {
    "营业总收入": "revenue_ttm", "营业收入": "revenue_ttm",
    "归属于上市公司股东的净利润": "net_income_parent_ttm",
    "归属于母公司股东的净利润": "net_income_parent_ttm",
    "归属于母公司所有者的净利润": "net_income_parent_ttm",
    "经营活动产生的现金流量净额": "operating_cashflow_ttm", "资产总额": "assets", "负债总额": "liabilities",
}
SCALES = {"元": 1, "万元": 10_000, "亿元": 100_000_000}
BALANCE = re.compile(r"^(?:本报告期末|报告期末|期末)[，,:： ]*(?:本公司|本集团|公司)?"
                     r"(资产总额|总资产|负债总额|归母所有者权益|归属于母公司股东权益)"
                     r"(?:[（(](元|万元|亿元)[）)])?(?:为|达|共计|\|)?\s*([-−+]?\d+(?:,\d{3})*(?:\.\d+)?)"
                     r"\s*(元|万元|亿元)?[。.]?$")
BALANCE_FIELD = {"资产总额": "assets", "总资产": "assets", "负债总额": "liabilities",
                 "归母所有者权益": "parent_equity", "归属于母公司股东权益": "parent_equity"}
PERIOD_END = {"年度": (12, 31), "第一季度": (3, 31), "半年度": (6, 30), "第三季度": (9, 30)}
MODEL_ANNUAL = re.compile(r"^(?:(20\d{2})年(?:度)?[，, ]*)?(?:本公司|公司|本集团)?"
                          r"(?:实现)?(营业总?收入|归母净利润|经营现金流净额|资产总额|负债总额)"
                          r"(?:为|达|达到|共计)?[：: ]*([-−+]?\d+(?:,\d{3})*(?:\.\d+)?)"
                          r"\s*(元|万元|亿元)[。.]?$")
MODEL_ANNUAL_FIELDS = FIN_FIELD | {"归母净利润": "net_income_parent_ttm", "经营现金流净额": "operating_cashflow_ttm"}
PURE_CLOSE = re.compile(r"^(?:该股|公司股票|该股票)?(?:当日|当天)?收盘价(?:为|报)\s*"
                       r"(\d+(?:\.\d+)?)\s*(?:元/股|元每股|元)[。.]?$")
SNAPSHOT_COLUMNS = (
    "fundamental_snapshot_id", "issuer_id", "available_at", "fiscal_period_end", "reporting_currency",
    "revenue_ttm", "net_income_parent_ttm", "operating_cashflow_ttm", "assets", "liabilities", "parent_equity",
)
INDEX = pa.schema([
    ("sample_id", pa.string()), ("local_trade_date", pa.date32()), ("asof_utc", UTC_TS),
    ("instrument_id", pa.string()), ("issuer_id", pa.string()), ("industry_key", pa.string()), ("split", pa.string()),
    ("news_refs", REFS), ("announcement_refs", REFS), ("news_parts", PARTS), ("announcement_parts", PARTS),
    ("news_tokens", pa.int16()), ("announcement_tokens", pa.int16()),
    ("news_status", pa.string()), ("announcement_status", pa.string()),
    ("news_scope_bits", pa.uint8()), ("combined_news_scope_bits", pa.uint8()),
    ("company_news_7d", pa.bool_()), ("facts_news", pa.int16()), ("facts_announcement", pa.int16()),
])


def disclosed_number(document, text):
    """Recognize only a single annual metric that can be identical to the visible numeric input."""
    if document["kind"] != "announcement" or document["document_class"] != "periodic":
        return None
    period = reporting_period(document["title"])
    if not period or period[1] != "年度":
        return None
    match = ANNUAL.fullmatch(unicodedata.normalize("NFKC", text.strip()))
    if not match or match[1] not in (None, period[0]):
        return None
    year = int(period[0])
    amount = float(match[3].replace(",", "").replace("−", "-")) * SCALES[match[4]]
    if not math.isfinite(amount):
        return None
    return FIN_FIELD[match[2]], date(year, 12, 31), amount


def duplicate_in_snapshot(fact, snapshot, issuer, cutoff):
    if fact is None or snapshot is None:
        return False
    field, period, value = fact
    return bool(snapshot["issuer_id"] == issuer and snapshot["available_at"] <= cutoff
                and snapshot["fiscal_period_end"] == period and snapshot["reporting_currency"] == "CNY"
                and snapshot[field] == value)


def rendered_financial_fact(document, text):
    """Recognize exact atomic amounts with a fiscal period present in the model."""
    if document["kind"] != "announcement" or document["document_class"] != "periodic":
        return None
    period = reporting_period(document["title"])
    if not period or period[1] not in PERIOD_END:
        return None
    value = unicodedata.normalize("NFKC", text.strip())
    fiscal_end = date(int(period[0]), *PERIOD_END[period[1]])
    if (balance := BALANCE.fullmatch(value)) and (currency := balance[2] or balance[4]):
        if balance[2] and balance[4] and balance[2] != balance[4]:
            return None
        amount = Decimal(balance[3].replace(",", "").replace("−", "-")) * SCALES[currency]
        return BALANCE_FIELD[balance[1]], fiscal_end, amount
    if period[1] == "年度" and (annual := MODEL_ANNUAL.fullmatch(value)) and annual[1] in (None, period[0]):
        amount = Decimal(annual[3].replace(",", "").replace("−", "-")) * SCALES[annual[4]]
        return MODEL_ANNUAL_FIELDS[annual[2]], fiscal_end, amount
    return None


def duplicate_in_rendered_snapshot(fact, snapshot, issuer, cutoff):
    if fact is None or snapshot is None:
        return False
    field, period, amount = fact
    value = snapshot.get(field)
    if value is None or not math.isfinite(value):
        return False
    # v3_final_full60 displays financial amounts in millions with 3 significant digits.
    return (snapshot["issuer_id"] == issuer and snapshot["available_at"] <= cutoff
            and snapshot["fiscal_period_end"] == period and snapshot["reporting_currency"] == "CNY"
            and Decimal(str(value)) == amount
            and Decimal(format(value / 1_000_000, ".3g")) * 1_000_000 == amount)


def reported_close(document, text):
    if document["kind"] != "news" or document["scope"] != "company":
        return None
    if match := PURE_CLOSE.fullmatch(unicodedata.normalize("NFKC", text.strip())):
        return Decimal(match[1])


def version_priority(d):
    return (d["available_at"], d["is_update"], "报告摘要" not in d["title"],
            d["provider"] in {"CNINFO", "SSE-disclosure", "SZSE-disclosure", "BSE-disclosure"},
            len(d["input_parts"]), d["doc_version_id"])


class EvidenceTimeline:
    def __init__(self, documents):
        self.documents = {}
        per_entity = defaultdict(list)
        for doc in documents:
            ref = doc["doc_version_id"]
            if ref in self.documents:
                raise ValueError(f"Repeated shared evidence record: {ref}")
            self.documents[ref] = doc
            doc["ordinal"] = doc["published_local_day"].toordinal()
            doc["best_facts"] = sorted(range(len(doc["input_parts"])),
                                       key=lambda i: (-doc["fact_scores"][i], doc["fact_tokens"][i], i))
            recognizer = rendered_financial_fact if "semantic_keys" in doc else disclosed_number
            doc["exact_numeric"] = [recognizer(doc, part) for part in doc["input_parts"]]
            if "semantic_keys" in doc and doc["kind"] == "news" and doc["scope"] == "company":
                doc["exact_close"] = [reported_close(doc, part) for part in doc["input_parts"]]
            doc["core_table"] = {
                i for i, part in enumerate(doc["input_parts"])
                if doc["document_class"] == "periodic" and "|" in part
                and ACCOUNTING_TABLE.search(part) and COLUMN_PERIOD.search(part)
            }
            entities = (doc["instrument_id"],) if doc["scope"] == "company" else doc["targets"]
            for entity in entities:
                per_entity[(entity, doc["kind"])].append(doc)
        self.times = {}
        for entity, refs in per_entity.items():
            refs.sort(key=lambda d: (d["ordinal"], d["available_at"], d["doc_version_id"]))
            self.times[entity] = tuple(d["ordinal"] for d in refs), refs

    def eligible(self, entity, mode, row):
        days, docs = self.times.get((entity, mode), ((), ()))
        ordinal = row["local_trade_date"].toordinal()
        lifetime = 180 if mode == "announcement" else 45
        lo, hi = bisect_right(days, ordinal - lifetime), bisect_right(days, ordinal)
        return [d["doc_version_id"] for d in docs[lo:hi] if compact_evidence_applicable(d, row)]

    @lru_cache(maxsize=4096)
    def background(self, day, cutoff, industry, observed=None):
        row = {"local_trade_date": day, "asof_utc": cutoff, "industry_key": industry,
               OBSERVED_INDUSTRY_COLUMN: observed, "instrument_id": "CN-market"}
        common = self.eligible("CN", "news", row)
        if industry is not None:
            common += self.eligible(industry, "news", row)
        if observed is not None and observed != industry:
            common += self.eligible(observed, "news", row)
        return tuple(sorted(set(common)))


class M3Selection:
    def __init__(self, timeline, budget, fundamentals, prior_fact_keys=None):
        self.timeline = timeline
        self.docs = timeline.documents
        self.budget = budget
        self.fundamentals = fundamentals
        self.prior_fact_keys = prior_fact_keys or {}

    def previous_parts(self, refs, parts, active):
        active = set(active)
        previous = []
        for ref, positions in zip(refs, parts, strict=True):
            keys = self.prior_fact_keys.get(ref)
            if ref in active and keys:
                selected = tuple(keys[i] for i in positions) if positions else keys
                previous.append((ref, selected))
        return tuple(previous)

    def current_versions(self, references):
        groups = {}
        for ref in references:
            d = self.docs[ref]
            # A new observation replaces the old release of a periodic macro series when actually visible.
            group = (d["scope"], d["topic"]) if d["topic"] in RECURRING else (d["scope"], d["version_group"])
            old = groups.get(group)
            if old is None or version_priority(d) > version_priority(old):
                groups[group] = d
        return groups.values()

    @staticmethod
    def fact_rank(d, i, ordinal=None, latest_periodic=None):
        score = d["fact_scores"][i]
        if d["kind"] == "announcement":
            score += 6 if d["document_class"] == "event" else 2 + (
                3 if d["available_at"] == latest_periodic else 0)
            if i in d["core_table"]:
                score += 8
            if d["same_fact_as_v9"][i]:
                score += 3
        elif d["scope"] == "company":
            score += 10 + (2 if d["same_fact_as_v9"][i] else 0)
        elif d["scope"] == "industry":
            score += 3
        if d["is_update"]:
            score += 4
        if ordinal is not None:
            score -= 6 * max(0, ordinal - d["ordinal"]) / d["lifetime_days"]
        # Give preference to dense complete facts without letting short, routine facts dominate important ones.
        cost = d["fact_tokens"][i] + 0.33 * d["heading_tokens"]
        return score - min(8, cost / 66)

    def choose(self, mode, refs, limit, snapshot, cutoff=None, ordinal=None, preferred=(), hard_limit=None):
        candidates = []
        preferred = {ref: set(keys) for ref, keys in preferred}
        hard_limit = CAPS[mode][1] if hard_limit is None else hard_limit
        versions = self.current_versions(refs)
        latest_periodic = max((d["available_at"] for d in versions if d["document_class"] == "periodic"), default=None)
        for d in versions:
            ref = d["doc_version_id"]
            prior_keys = preferred.get(ref, ())
            top_facts = d["best_facts"][:22]
            options = list(dict.fromkeys((*top_facts, *sorted(d["core_table"]),
                           *(i for i, key in enumerate(d["evidence_keys"]) if key in prior_keys))))
            for i in options:
                if mode == "announcement" and duplicate_in_snapshot(d["exact_numeric"][i], snapshot, d["issuer_id"], cutoff):
                    continue
                rank = self.fact_rank(d, i, ordinal, latest_periodic)
                retained = d["evidence_keys"][i] in prior_keys
                if retained:
                    rank += 40
                candidates.append((rank, d["available_at"], ref, i, retained))
        candidates.sort(reverse=True)
        positions = {}
        seen = set()
        scope_count = Counter()
        chosen = []
        total = 8
        for rank, _, ref, i, retained in candidates:
            d = self.docs[ref]
            key = d["evidence_keys"][i]
            if key in seen:
                continue
            new = ref not in positions
            scope = d["scope"]
            if mode == "news" and new and not retained and scope_count[scope] >= {"company": 3, "industry": 2, "macro": 2,
                                                                  "market": 1, "other": 1}[scope]:
                continue
            if mode == "announcement" and new and not retained and len(positions) >= 5:
                continue
            if not retained and not new and len(positions[ref]) >= (5 if mode == "news" else 8):
                continue
            if positions and mode == "news" and rank < 9:
                continue
            cost = d["fact_tokens"][i] + 2 + ((d["heading_tokens"] + 2) if new else 0)
            if total + cost > limit:
                continue
            if new:
                positions[ref] = []
                scope_count[scope] += 1
            positions[ref].append(i)
            chosen.append((ref, i))
            total += cost
            seen.add(key)
        if not chosen:
            # A standalone whole fact may be longer than the ordinary or approximate budget.
            for _, _, ref, i, _ in candidates:
                if self.budget.count(section_text(mode, [render_evidence(self.docs[ref], (i,))])) <= hard_limit:
                    positions[ref] = [i]
                    chosen.append((ref, i))
                    break
        if not positions:
            return (), (), 0, 0
        while chosen:
            selected = tuple(positions)
            parts = tuple(tuple(sorted(positions[ref])) for ref in selected)
            tokens = self.budget.count(section_text(mode, [render_evidence(self.docs[ref], part)
                                                            for ref, part in zip(selected, parts, strict=True)]))
            if tokens <= hard_limit:
                return selected, parts, tokens, len(chosen)
            ref, i = chosen.pop()
            positions[ref].remove(i)
            if not positions[ref]:
                del positions[ref]
        raise ValueError("M3 selection did not fit the native token limit")

    @lru_cache(maxsize=48_000)
    def announcements(self, refs, snapshot_id, preferred):
        snapshot = self.fundamentals.get(snapshot_id)
        # PIT membership and chronology of the snapshot are checked before entering the cached selection.
        cutoff = snapshot["available_at"] if snapshot else None
        preferred_parts = [self.docs[ref]["fact_tokens"][i]
                           for ref, keys in preferred for i, key in enumerate(self.docs[ref]["evidence_keys"])
                           if key in keys]
        priority = (sum(preferred_parts) > 570 or any(
            self.docs[ref]["is_update"] or self.docs[ref]["heading_tokens"] > 68 for ref in refs))
        limit = CAPS["announcement"][1] if priority else max(CAPS["announcement"][0], 700 if len(refs) > 1 else 0)
        return self.choose("announcement", refs, limit, snapshot, cutoff, preferred=preferred)

    @lru_cache(maxsize=28_000)
    def news(self, direct, background, ordinal, preferred, hard_limit):
        target = CAPS["news"][0] if not direct else CAPS["news"][1] if preferred else 485
        return self.choose("news", direct + background, min(target, hard_limit), None, ordinal=ordinal,
                           preferred=preferred, hard_limit=hard_limit)

    def build(self, sample):
        day, cutoff, industry = (sample[key] for key in ("local_trade_date", "asof_utc", "industry_key"))
        symbol = sample["instrument_id"]
        announcement = self.timeline.eligible(symbol, "announcement", sample)
        snapshot_id = sample["fundamental_snapshot_id"]
        if snapshot := self.fundamentals.get(snapshot_id):
            if snapshot["available_at"] > cutoff or snapshot["issuer_id"] != sample["issuer_id"]:
                raise ValueError(f"Numeric financial vintage or issuer differs at {sample['sample_id']}")
        prior_ann = self.previous_parts(sample["previous_announcements"], sample["previous_ann_parts"], announcement)
        ann, aparts, acost, a_facts = self.announcements(tuple(announcement), snapshot_id, prior_ann)
        company = self.timeline.eligible(symbol, "news", sample)
        prior_news = self.previous_parts(sample["previous_news"], sample["previous_news_parts"], company)
        hard_news = (min(CAPS["news"][1], JOINT_CAP - acost) if company
                     else JOINT_CAP - CAPS["announcement"][1])
        # Nearby budgets share the same news selection cache safely.
        hard_news = hard_news // 16 * 16
        background = self.timeline.background(day, cutoff, industry, sample.get(OBSERVED_INDUSTRY_COLUMN))
        news, nparts, ncost, n_facts = self.news(tuple(company), background,
                                                day.toordinal(), prior_news, hard_news)
        return self.index_row(sample, news, nparts, ncost, n_facts, ann, aparts, acost, a_facts)

    def index_row(self, sample, news, nparts, ncost, n_facts, ann, aparts, acost, a_facts):
        day, cutoff, industry = (sample[key] for key in ("local_trade_date", "asof_utc", "industry_key"))
        symbol = sample["instrument_id"]
        ann_facts = {material_keys(self.docs[ref])[i] for ref, parts in zip(ann, aparts, strict=True)
                     for i in fact_positions(self.docs[ref], parts)}
        flags = combined = 0
        old_style = False
        for ref, parts in zip(news, nparts, strict=True):
            d = self.docs[ref]
            flag = SCOPE_BITS[d["scope"]]
            flags |= flag
            old_style |= d["scope"] == "company" and day.toordinal() - d["ordinal"] < 7
            if nonduplicate_news_parts(d, parts, ann_facts) is not None:
                combined |= flag
        result = dict(
            sample_id=sample["sample_id"], local_trade_date=day, asof_utc=cutoff, instrument_id=symbol,
            issuer_id=sample["issuer_id"], industry_key=industry, split=sample["split"],
            news_refs=news, announcement_refs=ann, news_parts=nparts, announcement_parts=aparts,
            news_tokens=ncost, announcement_tokens=acost, news_status="present" if news else "unavailable",
            announcement_status="present" if ann else "unavailable", news_scope_bits=flags,
            combined_news_scope_bits=combined, company_news_7d=old_style, facts_news=n_facts, facts_announcement=a_facts,
        )
        if OBSERVED_INDUSTRY_COLUMN in sample:
            result[OBSERVED_INDUSTRY_COLUMN] = sample[OBSERVED_INDUSTRY_COLUMN]
        return result


class EnhancedSelection(M3Selection):
    """Allocate one token budget over the eligible news and announcement facts."""

    event_fusion = False
    cross_day_fusion = False
    detail_fusion = False
    share_financial_values = False

    @lru_cache(maxsize=35_000)
    def event_part_cost(self, text, original_cost):
        compact = compact_event_part(text, dated=self.cross_day_fusion)
        return original_cost if compact == text else self.budget.count(compact)

    @lru_cache(maxsize=5_000)
    def ranked(self, mode, references, snapshot_id=None, ordinal=None, preferred=()):
        candidates = []
        preferred = {ref: set(keys) for ref, keys in preferred}
        snapshot = self.fundamentals.get(snapshot_id)
        versions = self.current_versions(references)
        latest = max((d["available_at"] for d in versions if d["document_class"] == "periodic"), default=None)
        for d in versions:
            ref = d["doc_version_id"]
            prior = preferred.get(ref, ())
            for i in d["best_facts"]:
                if not d["usable_facts"][i] or d["fact_tokens"][i] + d["heading_tokens"] >= BUDGET:
                    continue
                if snapshot and duplicate_in_rendered_snapshot(
                    d["exact_numeric"][i], snapshot, d["issuer_id"], snapshot["available_at"]
                ):
                    continue
                score = self.fact_rank(d, i, ordinal, latest)
                if self.detail_fusion and measured_scope_fact(d, d["input_parts"][i]):
                    score += 10
                if self.share_financial_values and monthly_industry_heading(d, (i,)):
                    score += 6
                if d["evidence_keys"][i] in prior:
                    score += 8 if mode == "announcement" else 6
                    if self.event_fusion and mode == "announcement":
                        score += 5
                if mode == "announcement" and d["document_class"] == "periodic" and i in d["core_table"]:
                    score -= 2
                if d["scope"] == "other":
                    score += 2
                if d["scope"] in ("industry", "market") and ordinal is not None:
                    score += 1
                if self.event_fusion and d["kind"] == "announcement" and RELEVANT_DETAIL.search(d["input_parts"][i]):
                    score += 4
                cost = d["fact_tokens"][i] + 2
                if self.event_fusion:
                    cost = self.event_part_cost(d["input_parts"][i], d["fact_tokens"][i]) + 2
                    score -= max(0, cost - 75) / 65
                    if mode == "announcement" and d["same_fact_as_v9"][i]:
                        score += 3
                    if mode == "announcement" and i in d["core_table"]:
                        score += 3
                score -= max(0, cost - 115) / 95
                if score >= 9:
                    candidates.append((score, ref, i, cost, d["event_keys"][i], d["semantic_keys"][i], d["scope"]))
        candidates.sort(reverse=True)
        ordered = []
        event_uses = Counter()
        seen_keys = set()
        for score, ref, i, cost, event, material, scope in candidates:
            if material in seen_keys:
                continue
            seen_keys.add(material)
            novelty = event_uses[event]
            event_uses[event] += 1
            # Additional facts about a single event remain usable, with diminishing value.
            ordered.append((score - min(7, novelty * (1.1 if mode == "announcement" else 1.65)),
                            ref, i, cost, event, material, scope))
        available_cost = 0
        frontier = []
        for item in sorted(ordered, reverse=True):
            frontier.append(item)
            available_cost += item[3]
            if available_cost >= 4 * ENHANCED_JOINT_CAP:
                break
        return tuple(frontier)

    @lru_cache(maxsize=20_000)
    def section(self, mode, references, parts, *, detail=False, shared_values=False, compact_context=False):
        if not references:
            return 0
        evidence = tuple((self.docs[ref], positions) for ref, positions in zip(references, parts, strict=True))
        if self.event_fusion:
            news, announcements = (evidence, ()) if mode == "news" else ((), evidence)
            groups = fuse_sections(news, announcements, cross_day=self.cross_day_fusion,
                                   detail=detail, shared_values=shared_values, compact_context=compact_context)
            blocks = groups["news" if mode == "news" else "announcements"]
        else:
            blocks = [render_evidence(d, positions) for d, positions in evidence]
        return self.budget.count(section_text(mode, blocks))

    @staticmethod
    def result_parts(positions):
        return tuple(positions), tuple(tuple(sorted(p)) for p in positions.values())

    def applicable_context(self, sample):
        day, cutoff, industry = (sample[k] for k in ("local_trade_date", "asof_utc", "industry_key"))
        src = sample["instrument_id"]
        ann_refs = tuple(self.timeline.eligible(src, "announcement", sample))
        background = self.timeline.background(day, cutoff, industry, sample.get(OBSERVED_INDUSTRY_COLUMN))
        news_refs = tuple(self.timeline.eligible(src, "news", sample)) + background
        sid = sample["fundamental_snapshot_id"]
        if snapshot := self.fundamentals.get(sid):
            if snapshot["available_at"] > cutoff or snapshot["issuer_id"] != sample["issuer_id"]:
                raise ValueError(f"Financial snapshot after its prediction cutoff at {sample['sample_id']}")
        return ann_refs, news_refs, sid

    def build(self, sample):
        day = sample["local_trade_date"]
        ann_refs, news_refs, sid = self.applicable_context(sample)
        ann_past = self.previous_parts(sample["previous_announcements"], sample["previous_ann_parts"], ann_refs)
        news_past = self.previous_parts(sample["previous_news"], sample["previous_news_parts"], news_refs)
        ann = self.ranked("announcement", ann_refs, snapshot_id=sid, preferred=ann_past)
        news = self.ranked("news", news_refs, ordinal=day.toordinal(), preferred=news_past)
        available_news_scopes = {entry[-1] for entry in news if entry[0] >= 12}
        unique_local_events = {
            entry[4] for entry in news if entry[-1] in {"company", "industry", "other"} and entry[0] >= 15
        }
        target = 1056 + min(3, len(available_news_scopes)) * 35 + min(4, len(unique_local_events)) * 36
        if (ann and ann[0][0] >= 30 and ann[0][3] > 220) or (
            news and news[0][0] >= 30 and news[0][3] > 220
        ):
            target += 110
        limit = ENHANCED_JOINT_CAP
        if self.event_fusion and (previous_budget := sample.get("previous_budget")):
            limit = min(limit, previous_budget)
            target = limit
        positions = {"announcement": {}, "news": {}}
        estimate = {"announcement": 8, "news": 8}
        seen = set()
        events = Counter()
        scope_uses = Counter()
        history = []
        quote = sample.get("quoted_close")
        displayed_close = Decimal(format(quote, ".8g")) if quote is not None and math.isfinite(quote) else None

        def add(entry, allow_larger=False):
            score, ref, i, cost, event, key, scope = entry
            d = self.docs[ref]
            mode = d["kind"]
            first = ref not in positions[mode]
            provisional = cost + (d["heading_tokens"] + 2 if first else 0)
            if key in seen or estimate[mode] + provisional > BUDGET:
                return
            if (displayed_close is not None and d.get("exact_close") and d["published_local_day"] == day
                    and d["exact_close"][i] == displayed_close):
                return
            importance = score - min(6, events[event]) - min(4, max(0, scope_uses[scope] - 2) * .75)
            if history and importance < 9.5 and not allow_larger:
                return
            allowed = min(ENHANCED_JOINT_CAP - 16, target + 100) if importance >= 23 else target
            if self.event_fusion:
                allowed = min(limit, allowed) + 35
            if sum(estimate.values()) + provisional > allowed and not allow_larger:
                return
            positions[mode].setdefault(ref, []).append(i)
            estimate[mode] += provisional
            seen.add(key)
            events[event] += 1
            if mode == "news":
                scope_uses[scope] += 1
            history.append((mode, ref, i))

        # Preserve previously selected issuer evidence while it is usable and current.
        # The identifiers are the prior input for every sample, independent of the quality benchmark.
        prior_direct = {ref: set(keys) for ref, keys in news_past if self.docs[ref]["scope"] == "company"}
        for entry in news:
            ref, i = entry[1:3]
            if ref in prior_direct and self.docs[ref]["evidence_keys"][i] in prior_direct[ref]:
                add(entry, allow_larger=True)
        # A well-supported issuer event is specific to the security being predicted.
        direct = next((item for item in news if item[-1] == "company" and item[0] >= 18), None)
        if direct:
            add(direct, allow_larger=True)
        # Keep a usable anchor for each modality before spending the remaining budget.
        for candidate in news:
            if positions["news"]:
                break
            add(candidate, allow_larger=True)
        for candidate in ann:
            add(candidate, allow_larger=True)
            if positions["announcement"]:
                break
        if self.event_fusion:
            # Put the strongest eligible fact for each absent scope into competition before
            # spending the remaining tokens on a second or subsequent fact about the same topic.
            for scope in ("market", "other", "industry", "macro"):
                if not scope_uses[scope]:
                    anchor = next((x for x in news if x[-1] == scope and x[0] >= 10), None)
                    if anchor:
                        add(anchor)
            company_anchors = [self.docs[ref] for ref in positions["news"] if self.docs[ref]["scope"] == "company"]
            for candidate in ann[:28] if company_anchors else ():
                _, ref, i, cost, _, key, _ = candidate
                doc = self.docs[ref]
                if (key not in seen and cost <= 180 and RELEVANT_DETAIL.search(doc["input_parts"][i])
                        and any(compatible((n, event_descriptor(n)), (doc, event_descriptor(doc)),
                                           cross_day=self.cross_day_fusion)
                                for n in company_anchors)):
                    before = len(history)
                    add(candidate)
                    if len(history) != before:
                        break
        for candidate in merge(news, ann, reverse=True):
            add(candidate)
            if sum(estimate.values()) >= target + 70:
                break
        filled = False
        while True:
            nrefs, nparts = self.result_parts(positions["news"])
            arefs, aparts = self.result_parts(positions["announcement"])
            ntokens = self.section("news", nrefs, nparts)
            atokens = self.section("announcement", arefs, aparts)
            if max(ntokens, atokens) <= BUDGET and ntokens + atokens <= limit:
                spare = limit - ntokens - atokens
                if self.event_fusion and not filled and spare >= 20:
                    filled = True
                    tokens = {"news": ntokens, "announcement": atokens}
                    before = len(history)
                    for candidate in merge(news, ann, reverse=True):
                        score, ref, _, cost, _, key, _ = candidate
                        document = self.docs[ref]
                        mode = document["kind"]
                        extra = cost if ref in positions[mode] else cost + document["heading_tokens"] + 2
                        if key not in seen and score >= 12 and extra <= min(spare, BUDGET - tokens[mode]):
                            add(candidate, allow_larger=True)
                            if len(history) != before:
                                break
                    if before != len(history):
                        continue
                return self.index_row(sample, nrefs, nparts, ntokens, sum(map(len, nparts)),
                                      arefs, aparts, atokens, sum(map(len, aparts)))
            mode, ref, i = history.pop()
            positions[mode][ref].remove(i)
            if not positions[mode][ref]:
                del positions[mode][ref]


class DatedSelection(EnhancedSelection):
    """Enrich already selected evidence within the previous model input's capacity."""

    event_fusion = True
    cross_day_fusion = True
    compact_context = False
    previous_compact_context = False

    def evidence(self, references, parts):
        return tuple((self.docs[ref], ids) for ref, ids in zip(references, parts, strict=True))

    @lru_cache(maxsize=20_000)
    def prices(self, news, nparts, announcements, aparts, dated, detail=False, shared_values=False,
               *, compact_context=False):
        news = self.evidence(news, nparts)
        announcements = self.evidence(announcements, aparts)
        ann_keys = {material_keys(d)[i] for d, parts in announcements for i in fact_positions(d, parts)}
        combined_news = tuple((d, kept) for d, parts in news
                              if (kept := nonduplicate_news_parts(d, parts, ann_keys)) is not None)
        both = fuse_sections(combined_news, announcements, cross_day=dated, detail=detail,
                             shared_values=shared_values, compact_context=compact_context)
        sections = [section_text(mode, both[key]) for mode, key in (
            ("news", "news"), ("announcement", "announcements"),
        ) if both[key]]
        joint = self.budget.count("\n\n" + "\n\n".join(sections)) if sections else 0
        if dated:
            n = self.section("news", tuple(d["doc_version_id"] for d, _ in news), nparts,
                             detail=detail, shared_values=shared_values, compact_context=compact_context)
            a = self.section("announcement", tuple(d["doc_version_id"] for d, _ in announcements), aparts,
                             detail=detail, shared_values=shared_values, compact_context=compact_context)
        else:
            separate = (fuse_sections(news, (), compact_context=compact_context)["news"],
                        fuse_sections((), announcements, compact_context=compact_context)["announcements"])
            n, a = [self.budget.count(section_text(mode, blocks)) if blocks else 0
                    for mode, blocks in zip(("news", "announcement"), separate, strict=True)]
        return joint, n, a

    def prior_positions(self, antecedents, active):
        active = {d["doc_version_id"] for d in self.current_versions(active)}
        return {ref: parts for ref, parts in antecedents.items()
                if ref in active and all(self.docs[ref]["usable_facts"][i] for i in parts)}

    @staticmethod
    def fits(price, capacity):
        joint, news, announcements = price
        return joint <= capacity and max(news, announcements) <= BUDGET and news + announcements <= ENHANCED_JOINT_CAP

    def build(self, sample):
        ann_refs, news_refs, sid = self.applicable_context(sample)
        old_news = dict(zip(sample["previous_news"], map(tuple, sample["previous_news_parts"]), strict=True))
        old_ann = dict(zip(sample["previous_announcements"], map(tuple, sample["previous_ann_parts"]), strict=True))
        original = (*self.result_parts(old_news), *self.result_parts(old_ann))
        previous_dated = sample["previous_dated"]
        capacity = self.prices(*original, previous_dated, sample.get("previous_detail", False),
                               sample.get("previous_shared_values", False),
                               compact_context=self.previous_compact_context)[0]
        news = self.prior_positions(old_news, news_refs)
        ann = self.prior_positions(old_ann, ann_refs)
        current = (*self.result_parts(news), *self.result_parts(ann))
        detail = self.detail_fusion
        shared_values = self.share_financial_values
        dated = True
        price = self.prices(*current, dated, detail, shared_values, compact_context=self.compact_context)
        if shared_values and not self.fits(price, capacity):
            shared_values = False
            price = self.prices(*current, dated, detail, compact_context=self.compact_context)
        if detail and not self.fits(price, capacity):
            detail = False
            price = self.prices(*current, dated, compact_context=self.compact_context)
        if not self.fits(price, capacity):
            dated = False
            price = self.prices(*current, False, compact_context=self.compact_context)
        if not self.fits(price, capacity):
            raise ValueError(f"Current original evidence exceeds its earlier native budget at {sample['sample_id']}")
        quote = sample["quoted_close"]
        close = Decimal(format(quote, ".8g")) if quote is not None and math.isfinite(quote) else None
        day = sample["local_trade_date"]
        donors = self.background_donors(*self.result_parts(news))
        if capacity - price[0] >= 12 or donors:
            price = self.enrich(news, ann, news_refs, ann_refs, sid, day, close, price, capacity, dated, donors,
                                detail=detail, shared_values=shared_values)
        nrefs, nparts = self.result_parts(news)
        arefs, aparts = self.result_parts(ann)
        result = self.index_row(sample, nrefs, nparts, price[1], sum(map(len, nparts)),
                                arefs, aparts, price[2], sum(map(len, aparts)))
        if self.detail_fusion:
            result[EVENT_DETAIL_COLUMN] = detail
        if self.share_financial_values:
            result[SHARED_FINANCIAL_VALUES_COLUMN] = shared_values
        return result | {RETAIN_V1_COLUMN: not dated}

    @lru_cache(maxsize=24_000)
    def background_donors(self, references, parts):
        news = self.evidence(references, parts)
        scopes = Counter(doc["scope"] for doc, selected in news for _ in selected)
        topics = Counter((doc["scope"], doc["topic"]) for doc, _ in news)
        donors = []
        for doc, selected in news:
            scope = doc["scope"]
            if doc["is_update"] or scope not in {"market", "macro"} or scopes[scope] <= 1:
                continue
            heading = SOURCE_DATE.sub("", doc["input_heading"])
            repeated = topics[scope, doc["topic"]] > 1
            publisher = doc["provider"]
            primary = publisher in {"NBS", "PBC", "NDRC", "MOF-trade", "NDRC-industry", "NBS-industry-original"}
            for i in selected:
                text = doc["input_parts"][i]
                if (RELEVANT_DETAIL.search(text) or BACKGROUND_PROTECTION.search(text + heading)
                        or CONCRETE_DETAIL.search(SOURCE_DATE.sub("", text) + heading)):
                    continue
                comment = bool(BACKGROUND_VIEW.search(text))
                background = (not primary and doc["fact_scores"][i] <= 17 and (repeated or scopes[scope] >= 3))
                if comment or background:
                    returned = doc["fact_tokens"][i] + 2 + (doc["heading_tokens"] + 2 if len(selected) == 1 else 0)
                    donors.append((returned, doc["doc_version_id"], i, bool(comment)))
        return tuple(sorted(donors, key=lambda d: (d[3], d[0], d[1], d[2]), reverse=True)[:3])

    def enrich(self, news, ann, news_refs, ann_refs, sid, day, close, price, capacity, dated, donors, *,
               detail=False, shared_values=False):
        seen = {self.docs[ref]["semantic_keys"][i] for kept in (news, ann) for ref, parts in kept.items() for i in parts}
        events = {self.docs[ref]["event_keys"][i] for kept in (news, ann) for ref, parts in kept.items() for i in parts}
        scopes = {self.docs[ref]["scope"] for ref in news}
        ordered = []
        slack = capacity - price[0]
        donor_cost = max((donor[0] for donor in donors), default=0)
        for candidate in (*self.ranked("news", news_refs, ordinal=day.toordinal()),
                          *self.ranked("announcement", ann_refs, snapshot_id=sid)):
            rank, ref, i, cost, event, key, scope = candidate
            d = self.docs[ref]
            if key in seen or cost > slack + donor_cost + 45:
                continue
            if (close is not None and d.get("exact_close") and d["published_local_day"] == day
                    and d["exact_close"][i] == close):
                continue
            fills_scope = d["kind"] == "news" and scope not in scopes
            is_detail = scope == "company" and (i in d["core_table"] or RELEVANT_DETAIL.search(d["input_parts"][i]))
            pertinent = (fills_scope and scope in {"industry", "other", "company"}
                         and CONCRETE_DETAIL.search(d["input_parts"][i]))
            if rank < 12 and not pertinent:
                continue
            can_exchange = bool(donors and (pertinent or is_detail))
            if not can_exchange and cost > slack + 28:
                continue
            if fills_scope:
                rank += 10
            if pertinent:
                rank += 6
            if event in events and is_detail:
                rank += 6
            ordered.append((rank, ref, i, key, cost, bool(can_exchange), scope if pertinent else None))
        ordered.sort(reverse=True)
        if self.share_financial_values:
            # Let the strongest candidates for otherwise empty scopes try the real encoder cost.
            choices = Counter()
            priority = []
            for item in ordered:
                if (gap := item[-1]) is not None and choices[gap] < 2:
                    priority.append(item)
                    choices[gap] += 1
            excluded = set(priority)
            trials = priority + [item for item in ordered if item not in excluded][:10]
        else:
            trials = ordered[:10]
        accepted = 0
        exchanged = False
        for _, ref, i, key, cost, can_exchange, _ in trials:
            if key in seen:
                continue
            trial_news, trial_ann = dict(news), dict(ann)
            document = self.docs[ref]
            positions = trial_news if document["kind"] == "news" else trial_ann
            positions[ref] = tuple(sorted((*positions.get(ref, ()), i)))
            trial = (self.prices(*self.result_parts(trial_news), *self.result_parts(trial_ann), dated, detail,
                                 shared_values, compact_context=self.compact_context)
                     if cost <= capacity - price[0] + 45 else None)
            if (trial is None or not self.fits(trial, capacity)) and can_exchange and not exchanged:
                for _, donor, part, commentary in donors:
                    if not commentary and not (document["kind"] == "news" and document["scope"] not in scopes):
                        continue
                    alternate = dict(trial_news)
                    affected = alternate[donor]
                    if len(affected) > 1:
                        alternate[donor] = tuple(p for p in affected if p != part)
                    else:
                        del alternate[donor]
                    proposed = self.prices(*self.result_parts(alternate), *self.result_parts(trial_ann),
                                           dated, detail, shared_values, compact_context=self.compact_context)
                    if self.fits(proposed, capacity):
                        trial_news, trial = alternate, proposed
                        exchanged = True
                        break
            if trial is None or not self.fits(trial, capacity):
                continue
            news.clear()
            news.update(trial_news)
            ann.clear()
            ann.update(trial_ann)
            price = trial
            seen.add(key)
            accepted += 1
            if self.share_financial_values and document["kind"] == "news":
                scopes.add(document["scope"])
            if accepted == 3:
                break
        return price


def input_paths(numeric, year):
    return sorted((numeric / "samples" / "market_id=CN" / f"year={year}").glob("*.parquet"))


def compact_paths(root, year):
    return (root / f"year={year-1}" / "part.parquet", root / f"year={year}" / "part.parquet")


def year_job(task):
    (numeric, catalog, output, tokenizer, legacy, year, months, anchors,
     event_fusion, observed, cross_day, detail, shared_values, compact_context) = task
    con = duckdb.connect(config={"threads": "2", "memory_limit": "1GB", "temp_directory": str(output / ".spill" / str(year))})
    fact_paths = [p for p in compact_paths(catalog, year) if p.is_file()]
    if not fact_paths:
        raise ValueError(f"Missing M3 shared financial facts: {year}")
    inputs = input_paths(numeric, year)
    if not inputs:
        raise ValueError(f"Missing numeric anchor partition: {year}")
    dependency = hashlib.sha256(json.dumps([
        file_hash(Path(__file__)), file_hash(Path(__file__).with_name("text_input.py")),
        file_hash(numeric / "manifest.json"), file_hash(legacy / "manifest.json"), *[file_hash(p) for p in fact_paths],
        file_hash(anchors) if anchors else None, event_fusion, cross_day, detail, shared_values, compact_context,
        file_hash(Path(__file__).with_name("cn_m3_context.py")) if compact_context else None,
        file_hash(Path(__file__).with_name("cn_m3_event_fusion.py")) if event_fusion else None,
        file_hash(observed) if observed else None,
        file_hash(Path(__file__).with_name("cn_m3_industry.py")) if observed else None,
    ]).encode()).hexdigest()
    remaining = []
    for month in months:
        part = output / "sample_text_index" / f"month={month}" / "part.parquet"
        proof = output / ".index-progress" / (month + ".json")
        if proof.is_file():
            saved = read_json(proof)
            if not part.is_file() or saved["dependency"] != dependency or saved["sha256"] != file_hash(part):
                raise ValueError(f"Previous compact index belongs to another revision: {month}")
            print(f"{month} resumed from verified compact index", flush=True)
            continue
        remaining.append(month)
    if not remaining:
        con.close()
        return
    con.read_parquet([str(p) for p in inputs]).create_view("year_samples")
    filter_ids = ""
    if anchors:
        con.read_parquet(str(anchors)).project("sample_id").create_view("pilot_anchors")
        filter_ids = "SEMI JOIN pilot_anchors USING(sample_id)"
    enhanced = "semantic_keys" in pq.ParquetFile(fact_paths[-1]).schema_arrow.names
    quoted = "NULL::DOUBLE"
    market_join = ""
    observed_column = ""
    schema = INDEX
    if enhanced or observed:
        stock_dir = numeric / "stock_daily" / "market_id=CN" / f"year={year}"
        columns = "instrument_id,issuer_id,local_trade_date,quote_valid,currency,close_raw"
        if observed:
            columns += ",symbol_asof"
        con.read_parquet(str(stock_dir / "*.parquet")).project(
            columns
        ).create_view("visible_quotes")
        quoted = "CASE WHEN q.quote_valid AND q.currency='CNY' THEN q.close_raw END"
        market_join = "LEFT JOIN visible_quotes q USING(instrument_id,issuer_id,local_trade_date)"
    if observed:
        load_csrc_members(con, observed)
        market_join += OBSERVED_INDUSTRY_JOIN
        observed_column = f",{OBSERVED_INDUSTRY_KEY} AS {OBSERVED_INDUSTRY_COLUMN}"
        schema = INDEX.append(pa.field(OBSERVED_INDUSTRY_COLUMN, pa.string()))
    con.execute(f"""
        CREATE VIEW sample_projection AS SELECT y.sample_id, y.local_trade_date, y.asof_utc, y.instrument_id,
              y.issuer_id, y.classification_version || '|' || y.industry_code_asof AS industry_key,
              y.split, y.fundamental_snapshot_id,{quoted} AS quoted_close{observed_column}
        FROM year_samples y {filter_ids} {market_join}
    """)
    fundamentals_path = (numeric / "stock_fundamental_asof/**/*.parquet").as_posix()
    fundamentals = con.execute(f"""
        SELECT {", ".join(SNAPSHOT_COLUMNS)} FROM read_parquet(?) f
        SEMI JOIN (SELECT DISTINCT fundamental_snapshot_id FROM sample_projection) s USING (fundamental_snapshot_id)
    """, [fundamentals_path]).to_arrow_table().to_pylist()
    snapshots = {row["fundamental_snapshot_id"]: row for row in fundamentals}
    if len(snapshots) != len(fundamentals):
        raise ValueError("Ambiguous available financial snapshot")
    dates = [date.fromisoformat(f"{month}-01") for month in remaining]
    first_ordinal = min(dates).toordinal() - 179
    documents = (row for p in fact_paths for b in pq.ParquetFile(p).iter_batches(batch_size=2048)
                 for row in b.to_pylist() if row["published_local_day"].toordinal() >= first_ordinal)
    old_docs = [p for p in compact_paths(legacy / "documents", year) if p.is_file()]
    old_keys = {
        row["doc_version_id"]: tuple(row["evidence_keys"])
        for p in old_docs
        for batch in pq.ParquetFile(p).iter_batches(batch_size=4096, columns=["doc_version_id", "evidence_keys"])
        for row in batch.to_pylist() if row["evidence_keys"]
    }
    cls = DatedSelection if cross_day else EnhancedSelection if enhanced else M3Selection
    selector = cls(EvidenceTimeline(documents), NativeBudget(tokenizer), snapshots, old_keys)
    if event_fusion:
        if not enhanced:
            raise ValueError("Event fusion requires the semantic evidence catalog")
        selector.event_fusion = True
        selector.cross_day_fusion = cross_day
        selector.detail_fusion = detail
        selector.share_financial_values = shared_values
        selector.compact_context = compact_context
    previous_dated = False
    if cross_day:
        previous_config = read_json(legacy / "manifest.json")["config"]
        previous_selection = previous_config.get("selection")
        selector.previous_compact_context = previous_config.get("context_format") == CONTEXT_FORMAT
        if previous_selection not in EVENT_FUSION_SELECTIONS:
            raise ValueError("Dated event enrichment requires an earlier event-fusion release to price")
        previous_dated = previous_selection in DATED_EVENT_FUSION_SELECTIONS
        schema = schema.append(pa.field(RETAIN_V1_COLUMN, pa.bool_(), nullable=False))
    if detail:
        schema = schema.append(pa.field(EVENT_DETAIL_COLUMN, pa.bool_(), nullable=False))
    if shared_values:
        schema = schema.append(pa.field(SHARED_FINANCIAL_VALUES_COLUMN, pa.bool_(), nullable=False))
    for first in dates:
        month = first.strftime("%Y-%m")
        old_part = legacy / "sample_text_index" / f"month={month}" / "part.parquet"
        previous = con.read_parquet(str(old_part))
        revised = f"NOT {RETAIN_V1_COLUMN}" if previous_dated and RETAIN_V1_COLUMN in previous.columns else (
            "true" if previous_dated else "false"
        )
        previous_detail = EVENT_DETAIL_COLUMN if EVENT_DETAIL_COLUMN in previous.columns else "false"
        previous_shared = SHARED_FINANCIAL_VALUES_COLUMN if SHARED_FINANCIAL_VALUES_COLUMN in previous.columns else "false"
        previous.project(
            "sample_id,news_refs AS previous_news,announcement_refs AS previous_announcements,"
            "news_parts AS previous_news_parts,announcement_parts AS previous_ann_parts,"
            f"news_tokens+announcement_tokens AS previous_budget,{revised} AS previous_dated,"
            f"{previous_detail} AS previous_detail,{previous_shared} AS previous_shared_values"
        ).create_view("previous_context", replace=True)
        directory = output / "sample_text_index" / f"month={month}"
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / "part.parquet"
        temp = path.with_suffix(".tmp")
        counts = Counter()
        query = con.execute("""
            SELECT n.*,coalesce(p.previous_news,[]) AS previous_news,
                   coalesce(p.previous_announcements,[]) AS previous_announcements,
                   coalesce(p.previous_news_parts,[]) AS previous_news_parts,
                   coalesce(p.previous_ann_parts,[]) AS previous_ann_parts, p.previous_budget,
                   coalesce(p.previous_dated, false) AS previous_dated,
                   coalesce(p.previous_detail, false) AS previous_detail,
                   coalesce(p.previous_shared_values, false) AS previous_shared_values
            FROM sample_projection n LEFT JOIN previous_context p USING(sample_id)
            WHERE local_trade_date >= ? AND local_trade_date < DATE_TRUNC('month', ?::DATE + INTERVAL 1 MONTH)
            ORDER BY local_trade_date, sample_id
        """, [first, first])
        with pq.ParquetWriter(temp, schema, compression="zstd", compression_level=8) as writer:
            for batch in query.to_arrow_reader(4096):
                selected = []
                for row in batch.to_pylist():
                    result = selector.build(row)
                    selected.append(result)
                    counts["samples"] += 1
                    counts["news"] += bool(result["news_refs"])
                    counts["announcement"] += bool(result["announcement_refs"])
                writer.write_table(pa.Table.from_pylist(selected, schema=schema))
        temp.replace(path)
        write_json(output / ".index-progress" / (month + ".json"),
                   {"dependency": dependency, "sha256": file_hash(path), "counts": counts})
        print(month, dict(counts), flush=True)
    con.close()


def build_index(numeric, catalog, tokenizer, legacy, output, months, workers, *, anchors=None, event_fusion=False,
                observed=None, cross_day=False, detail=False, shared_values=False, compact_context=False):
    output.mkdir(parents=True, exist_ok=True)
    calendar = defaultdict(list)
    for month in sorted(set(months)):
        calendar[int(month[:4])].append(month)
    task_list = [
        (numeric, catalog, output, tokenizer, legacy, year, use, anchors,
         event_fusion, observed, cross_day, detail, shared_values, compact_context)
        for year, use in sorted(calendar.items())
    ]
    with ProcessPoolExecutor(max_workers=workers) as pool:
        for result in as_completed([pool.submit(year_job, item) for item in task_list]):
            result.result()
    return sorted((output / "sample_text_index").glob("month=*/part.parquet"))


def release_manifest(numeric, documents, output, tokenizer, index_paths, legacy, *, event_fusion=False, observed=None,
                     cross_day=False, detail=False, shared_values=False, compact_context=False):
    old = read_json(legacy / "manifest.json")
    num_sha = file_hash(numeric / "manifest.json")
    if num_sha != old["numeric_manifest_sha256"]:
        raise ValueError("Numeric release changed during the M3 build")
    partitions = sorted(documents.glob("year=*/part.parquet"))
    enhanced = "semantic_keys" in pq.ParquetFile(partitions[0]).schema_arrow.names
    support = [observed] if observed else []
    files = {
        str(p.relative_to(output)).replace("\\", "/"): {"bytes": p.stat().st_size, "sha256": file_hash(p)}
        for p in [*index_paths, *partitions, *support]
    }
    count = sum(pq.ParquetFile(p).metadata.num_rows for p in index_paths)
    h = hashlib.sha256()
    for file in files.values():
        h.update(bytes.fromhex(file["sha256"]))
    if compact_context:
        if not (cross_day and detail and shared_values):
            raise ValueError("Compact context requires dated shared financial evidence")
        h.update(CONTEXT_FORMAT.encode())
    payload = dict(
        format=FORMAT, dataset_status="candidate", text_version="cn-m3-" + h.hexdigest()[:24],
        numeric_version=old["numeric_version"], numeric_manifest_sha256=num_sha,
        sample_manifest_sha256=old["sample_manifest_sha256"], sample_count=count,
        legacy_manifest_sha256=file_hash(legacy / "manifest.json"),
        config=dict(industry_profile="strict", tokenizer=NativeBudget(tokenizer).revision,
                    encoder=KARPO_CODE_REVISION, modality_caps=CAPS if not enhanced else
                    {mode: BUDGET for mode in CAPS}, joint_text_cap=ENHANCED_JOINT_CAP if enhanced else JOINT_CAP,
                    selection=EVENT_FUSION_SELECTION if event_fusion else
                    "cn-m3-joint-events.v2" if enhanced else "cn-m3-shared-evidence.v1"),
        max_native_tokens_per_modality=BUDGET, train_text_condition=TRAIN_CONDITIONS,
        inference_text_condition="both", files=files,
    )
    if observed:
        payload["config"]["observed_industry"] = OBSERVED_INDUSTRY_CONTRACT
    if cross_day:
        payload["config"]["selection"] = DETAIL_EVENT_FUSION_SELECTION if detail else DATED_EVENT_FUSION_SELECTION
    if shared_values:
        payload["config"]["selection"] = SHARED_FINANCIAL_VALUES_SELECTION
    if compact_context:
        payload["config"]["context_format"] = CONTEXT_FORMAT
    write_json(output / "manifest.json", payload)
    return payload


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for k in ("numeric", "legacy", "tokenizer", "output"):
        parser.add_argument("--" + k, type=Path, required=True)
    parser.add_argument("--months", nargs="+")
    parser.add_argument("--pilot-anchors", type=Path)
    parser.add_argument("--workers", type=int, default=4)
    parser.add_argument("--event-fusion", action="store_true")
    parser.add_argument("--dated-event-fusion", action="store_true")
    parser.add_argument("--detail-event-fusion", action="store_true")
    parser.add_argument("--shared-financial-values", action="store_true")
    parser.add_argument("--compact-context", action="store_true")
    parser.add_argument("--observed-industries", type=Path)
    args = parser.parse_args()
    if args.months is None and args.pilot_anchors is None:
        checked_anchor(args.numeric)
    months = args.months or [f"{year}-{month:02}" for year in range(2015, 2027)
                             for month in range(1, (7 if year == 2026 else 13))]
    documents = args.output / "documents"
    observed = None
    if args.observed_industries:
        observed = args.output / OBSERVED_INDUSTRY_FILE
        if observed.exists():
            if file_hash(observed) != file_hash(args.observed_industries):
                raise ValueError("Previously staged industry membership file differs")
        else:
            shutil.copyfile(args.observed_industries, observed)
    shared_values = args.shared_financial_values or args.compact_context
    detail = args.detail_event_fusion or shared_values
    cross_day = args.dated_event_fusion or detail
    event_fusion = args.event_fusion or cross_day
    index = build_index(args.numeric, documents, args.tokenizer, args.legacy, args.output, months, args.workers,
                        anchors=args.pilot_anchors, event_fusion=event_fusion, observed=observed,
                        cross_day=cross_day, detail=detail, shared_values=shared_values,
                        compact_context=args.compact_context)
    release_manifest(args.numeric, documents, args.output, args.tokenizer, index, args.legacy,
                     event_fusion=event_fusion, observed=observed, cross_day=cross_day, detail=detail,
                     shared_values=shared_values, compact_context=args.compact_context)


if __name__ == "__main__":
    main()
