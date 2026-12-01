"""Freeze source-qualified industry, company and external-event evidence."""

from __future__ import annotations

import argparse
import hashlib
import json
from collections import Counter, defaultdict
from datetime import date, datetime, time, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pyarrow as pa
import pyarrow.parquet as pq
from stage_first_party_evidence import stage

from kurumi.cn_m3_facts import FACTS, catalog_row, fact_importance
from kurumi.cn_text_corpus import NativeBudget
from kurumi.cn_text_facts import fact_key
from kurumi.cn_text_sources import file_hash, read_json, write_json

TRADE_SOURCE_ZONES = {
    "US-Federal-Register-trade": "America/New_York",
    "EU-Official-Journal-trade": "Europe/Brussels",
    "Indonesia-Cabinet-trade": "Asia/Jakarta",
    "ESDM-coal-supply": "Asia/Jakarta",
    "Panama-Canal-operations": "America/Panama",
}


def company_receipts(inputs, output):
    names = []
    for line in inputs.read_text("utf-8").splitlines():
        item = json.loads(line)
        candidate = {
            "kind": "news", "provider": item["provider"], "publisher": "中国新闻网",
            "source_url": item["source_url"], "title": item["title"],
            "codes": [item["instrument_id"].removeprefix("CN-")],
            "published_raw": item["published_at_local"], "available_at": item["available_at_utc"],
            "topic": "company_event", "facts": [item["fact_text"]],
        }
        names.append(json.dumps(candidate, ensure_ascii=False))
    output.write_text("\n".join(names) + "\n", encoding="utf-8")


def industry_facts(path, output, tokenizer):
    documents = defaultdict(list)
    budget = NativeBudget(tokenizer)
    rows = pq.read_table(path).to_pylist()
    for item, cost in zip(rows, budget.counts([r["fact"] for r in rows]), strict=True):
        available = item["available_at"]
        day = item["published_local_day"]
        text = item["fact"]
        target = "CSRC2012|" + item["csrc_industry_code"]
        topic = item["topic"]
        basis = "\x1f".join((item["source_url"], target, topic))
        ref = f"{day.year}:" + hashlib.sha256(basis.encode()).hexdigest()[:32]
        title = f"{item['industry_name']} · {item['original_title']}"
        record = dict(doc_version_id=ref, kind="news", published_local_day=day, available_at=available,
                      source_url=item["source_url"], provider="NBS-industry-original", publisher="国家统计局",
                      title=title, time_precision="minute", document_class="news")
        heading = f"{item['industry_name']} · 国家统计局 · {day}"
        evidence = [(text, fact_key(target, item["industry_name"], text), False, cost, fact_importance(text, "news"))]
        result = catalog_row(record, None, None, evidence, budget, scope="industry", topic=topic, targets=(target,),
                             age=12, heading=heading)
        if result is None or not 0 < cost <= 550:
            raise ValueError(f"Original sector fact could not be represented: {ref}")
        documents[day.year].append(result)
    for year, items in documents.items():
        path = output / f"year={year}" / "part.parquet"
        path.parent.mkdir(parents=True, exist_ok=True)
        pq.write_table(pa.Table.from_pylist(items, schema=FACTS), path, compression="zstd")


def inventory(root, directory):
    totals = Counter()
    parts = []
    for path in sorted(directory.glob("year=*/part.parquet")):
        for row in pq.read_table(path, columns=["scope", "evidence_keys"]).to_pylist():
            totals["documents/" + row["scope"]] += 1
            totals["facts/" + row["scope"]] += len(row["evidence_keys"])
        parts.append(dict(path=path.relative_to(root).as_posix(), bytes=path.stat().st_size, sha256=file_hash(path)))
    if not parts:
        raise ValueError(f"Acquisition has no staged source partitions: {directory}")
    return {"counts": dict(totals), "index": parts}


def stage_trade(source, output):
    for path in sorted(source.glob("year=*/part.parquet")):
        rows = pq.read_table(path).to_pylist()
        for row in rows:
            zone = TRADE_SOURCE_ZONES.get(row["provider"], "Asia/Shanghai")
            if row["time_precision"] == "date":
                nextday = row["published_local_day"] + timedelta(days=1)
                original_day_end = datetime.combine(nextday, time.min, ZoneInfo(zone))
                if row["available_at"] != original_day_end:
                    raise ValueError(f"Incorrect conservative foreign availability for {row['doc_version_id']}")
                if zone != "Asia/Shanghai":
                    row["time_precision"] = f"date@{zone}"
        target = output / path.parent.name / path.name
        target.parent.mkdir(parents=True, exist_ok=True)
        pq.write_table(pa.Table.from_pylist(rows, schema=FACTS), target, compression="zstd")


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    for arg in ("root", "legacy", "numeric", "tokenizer", "industry-memberships", "industry-audit",
                "nbs-facts", "nbs-audit", "trade-catalog"):
        cli.add_argument("--" + arg, type=Path, required=True)
    cli.add_argument("--company-receipts", type=Path, nargs="+", required=True)
    cli.add_argument("--chinanews-reviewed", type=Path)
    args = cli.parse_args()
    root = args.root
    company_stage = root / "qualified/company"
    company_stage.mkdir(parents=True, exist_ok=True)
    receipts = list(args.company_receipts)
    if args.chinanews_reviewed:
        normalized = root / "qualified" / "chinanews.jsonl"
        company_receipts(args.chinanews_reviewed, normalized)
        receipts.insert(0, normalized)
    stage(receipts, company_stage, args.numeric, args.tokenizer, date(2015, 1, 1), date(2026, 6, 30))
    industry_stage = root / "qualified/nbs"
    industry_facts(args.nbs_facts, industry_stage, args.tokenizer)
    trade_stage = root / "qualified/trade"
    stage_trade(args.trade_catalog, trade_stage)
    directories = {"company": company_stage, "industry": industry_stage, "other": trade_stage}
    issued = {k: inventory(root, path) for k, path in directories.items()}
    manifest = args.legacy / "manifest.json"
    seal = {
        "baseline_version": read_json(manifest)["text_version"],
        "baseline_manifest_sha256": file_hash(manifest),
        "freeze_acquisition_before_selection": True, "sealed_at": datetime.now().astimezone().isoformat(),
        "issued_source_candidates": issued,
        "dated_industry_memberships": {"name": args.industry_memberships.name,
                                       "sha256": file_hash(args.industry_memberships),
                                       "observed": read_json(args.industry_audit)},
        "nbs_originals": read_json(args.nbs_audit),
    }
    write_json(root / "acquisition_complete_followup.json", seal)
    print(json.dumps({k: v["counts"] for k, v in issued.items()}, ensure_ascii=False), flush=True)


if __name__ == "__main__":
    main()
