"""Build the M3 point-in-time index using shared financial evidence and numeric anchors."""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import re
import unicodedata
from bisect import bisect_right
from collections import Counter, defaultdict
from concurrent.futures import ProcessPoolExecutor, as_completed
from datetime import date
from functools import lru_cache
from pathlib import Path

import duckdb
import pyarrow as pa
import pyarrow.parquet as pq

from .cn_m3_facts import FORMAT
from .cn_news_relevance import SCOPE_ORDER
from .cn_text_corpus import NativeBudget, reporting_period
from .cn_text_index import PARTS, REFS, UTC_TS, checked_anchor
from .cn_text_sources import file_hash, read_json, write_json
from .karpo_numeric import KARPO_CODE_REVISION
from .text_input import (BUDGET, TRAIN_CONDITIONS, compact_evidence_applicable, fact_positions,
                         nonduplicate_news_parts, render_evidence, section_text)

CAPS = {"news": (235, 860), "announcement": (580, 1000)}
JOINT_CAP = 1600
SCOPE_BITS = {scope: 1 << i for i, scope in enumerate(SCOPE_ORDER)}
RECURRING = {"national_output", "prices", "pmi", "employment", "external_trade", "national_credit"}
ACCOUNTING_TABLE = re.compile(r"营业总?收入|归母净利润|股东的净利润|每股收益|经营活动现金流|非经常性损益|总资产")
COLUMN_PERIOD = re.compile(r"上年同期|上年末|第一季度.*第四季度|本报告期|本期金额|报告期末|20\d{2}年")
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
SNAPSHOT_COLUMNS = (
    "fundamental_snapshot_id", "issuer_id", "available_at", "fiscal_period_end", "reporting_currency",
    "revenue_ttm", "net_income_parent_ttm", "operating_cashflow_ttm", "assets", "liabilities",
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
            doc["exact_numeric"] = [disclosed_number(doc, part) for part in doc["input_parts"]]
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
    def background(self, day, cutoff, industry):
        row = {"local_trade_date": day, "asof_utc": cutoff, "industry_key": industry, "instrument_id": "CN-market"}
        common = self.eligible("CN", "news", row)
        if industry is not None:
            common += self.eligible(industry, "news", row)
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
        news, nparts, ncost, n_facts = self.news(tuple(company), self.timeline.background(day, cutoff, industry),
                                                day.toordinal(), prior_news, hard_news)
        ann_facts = {self.docs[ref]["evidence_keys"][i] for ref, parts in zip(ann, aparts, strict=True)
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
        return dict(
            sample_id=sample["sample_id"], local_trade_date=day, asof_utc=cutoff, instrument_id=symbol,
            issuer_id=sample["issuer_id"], industry_key=industry, split=sample["split"],
            news_refs=news, announcement_refs=ann, news_parts=nparts, announcement_parts=aparts,
            news_tokens=ncost, announcement_tokens=acost, news_status="present" if news else "unavailable",
            announcement_status="present" if ann else "unavailable", news_scope_bits=flags,
            combined_news_scope_bits=combined, company_news_7d=old_style, facts_news=n_facts, facts_announcement=a_facts,
        )


def input_paths(numeric, year):
    return sorted((numeric / "samples" / "market_id=CN" / f"year={year}").glob("*.parquet"))


def compact_paths(root, year):
    return (root / f"year={year-1}" / "part.parquet", root / f"year={year}" / "part.parquet")


def year_job(task):
    numeric, catalog, output, tokenizer, legacy, year, months = task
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
    con.execute("""
        CREATE VIEW sample_projection AS SELECT sample_id, local_trade_date, asof_utc, instrument_id, issuer_id,
              classification_version || '|' || industry_code_asof AS industry_key, split, fundamental_snapshot_id
        FROM year_samples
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
    selector = M3Selection(EvidenceTimeline(documents), NativeBudget(tokenizer), snapshots, old_keys)
    for first in dates:
        month = first.strftime("%Y-%m")
        old_part = legacy / "sample_text_index" / f"month={month}" / "part.parquet"
        con.read_parquet(str(old_part)).project(
            "sample_id,news_refs AS previous_news,announcement_refs AS previous_announcements,"
            "news_parts AS previous_news_parts,announcement_parts AS previous_ann_parts"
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
                   coalesce(p.previous_ann_parts,[]) AS previous_ann_parts
            FROM sample_projection n LEFT JOIN previous_context p USING(sample_id)
            WHERE local_trade_date >= ? AND local_trade_date < DATE_TRUNC('month', ?::DATE + INTERVAL 1 MONTH)
            ORDER BY local_trade_date, sample_id
        """, [first, first])
        with pq.ParquetWriter(temp, INDEX, compression="zstd", compression_level=8) as writer:
            for batch in query.to_arrow_reader(4096):
                selected = []
                for row in batch.to_pylist():
                    result = selector.build(row)
                    selected.append(result)
                    counts["samples"] += 1
                    counts["news"] += bool(result["news_refs"])
                    counts["announcement"] += bool(result["announcement_refs"])
                writer.write_table(pa.Table.from_pylist(selected, schema=INDEX))
        temp.replace(path)
        write_json(output / ".index-progress" / (month + ".json"),
                   {"dependency": dependency, "sha256": file_hash(path), "counts": counts})
        print(month, dict(counts), flush=True)
    con.close()


def build_index(numeric, catalog, tokenizer, legacy, output, months, workers):
    output.mkdir(parents=True, exist_ok=True)
    calendar = defaultdict(list)
    for month in sorted(set(months)):
        calendar[int(month[:4])].append(month)
    task_list = [
        (numeric, catalog, output, tokenizer, legacy, year, use) for year, use in sorted(calendar.items())
    ]
    with ProcessPoolExecutor(max_workers=workers) as pool:
        for result in as_completed([pool.submit(year_job, item) for item in task_list]):
            result.result()
    return sorted((output / "sample_text_index").glob("month=*/part.parquet"))


def release_manifest(numeric, documents, output, tokenizer, index_paths, legacy):
    old = read_json(legacy / "manifest.json")
    num_sha = file_hash(numeric / "manifest.json")
    if num_sha != old["numeric_manifest_sha256"]:
        raise ValueError("Numeric release changed during the M3 build")
    partitions = sorted(documents.glob("year=*/part.parquet"))
    files = {
        str(p.relative_to(output)).replace("\\", "/"): {"bytes": p.stat().st_size, "sha256": file_hash(p)}
        for p in [*index_paths, *partitions]
    }
    count = sum(pq.ParquetFile(p).metadata.num_rows for p in index_paths)
    h = hashlib.sha256()
    for file in files.values():
        h.update(bytes.fromhex(file["sha256"]))
    payload = dict(
        format=FORMAT, dataset_status="candidate", text_version="cn-m3-" + h.hexdigest()[:24],
        numeric_version=old["numeric_version"], numeric_manifest_sha256=num_sha,
        sample_manifest_sha256=old["sample_manifest_sha256"], sample_count=count,
        legacy_manifest_sha256=file_hash(legacy / "manifest.json"),
        config=dict(industry_profile="strict", tokenizer=NativeBudget(tokenizer).revision,
                    encoder=KARPO_CODE_REVISION, modality_caps=CAPS, joint_text_cap=JOINT_CAP,
                    selection="cn-m3-shared-evidence.v1"),
        max_native_tokens_per_modality=BUDGET, train_text_condition=TRAIN_CONDITIONS,
        inference_text_condition="both", files=files,
    )
    write_json(output / "manifest.json", payload)
    return payload


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for k in ("numeric", "legacy", "tokenizer", "output"):
        parser.add_argument("--" + k, type=Path, required=True)
    parser.add_argument("--months", nargs="+")
    parser.add_argument("--workers", type=int, default=4)
    args = parser.parse_args()
    if args.months is None:
        checked_anchor(args.numeric)
    months = args.months or [f"{year}-{month:02}" for year in range(2015, 2027)
                             for month in range(1, (7 if year == 2026 else 13))]
    documents = args.output / "documents"
    index = build_index(args.numeric, documents, args.tokenizer, args.legacy, args.output, months, args.workers)
    release_manifest(args.numeric, documents, args.output, args.tokenizer, index, args.legacy)


if __name__ == "__main__":
    main()
