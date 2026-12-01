"""Recover previously verified identity-bound evidence during migration into M3."""

from __future__ import annotations

import argparse
import os
from collections import Counter, defaultdict
from pathlib import Path

import duckdb
import pyarrow.parquet as pq

from kurumi.cn_m3_facts import FACTS, catalog_row, clean_candidates, compact_fact
from kurumi.cn_news_relevance import company_lifetime
from kurumi.cn_text_corpus import NativeBudget
from kurumi.cn_text_facts import normal_literal
from kurumi.cn_text_index import PartitionWriter
from kurumi.cn_text_sources import write_json


def reconcile(numeric, legacy, candidate, output, checkpoint, context_source=None):
    con = duckdb.connect(config={"threads": "4", "memory_limit": "3GB", "temp_directory": str(output / ".spill")})
    con.execute("SET enable_progress_bar=false")
    tables = {
        "previous": legacy / "documents/*/*.parquet",
        "compact": candidate / "documents/*/*.parquet",
        "links": legacy / "document_entities/*/*.parquet",
        "history": numeric / "reference/security_history.parquet",
    }
    for name, path in tables.items():
        con.read_parquet(str(path)).create_view(name)
    notes = con.execute("""
        WITH lacking AS (
            SELECT p.doc_version_id
            FROM previous p LEFT JOIN compact c USING(doc_version_id)
            WHERE p.evidence_issuer_id IS NOT NULL AND len(p.evidence_keys)>0
              AND (c.doc_version_id IS NULL
              OR len(list_filter(p.evidence_keys,k -> NOT list_contains(c.evidence_keys,k)))>0)
        ), actors AS (
            SELECT doc_version_id,min(entity_id) AS instrument
            FROM links SEMI JOIN lacking USING(doc_version_id)
            WHERE entity_type='instrument' GROUP BY 1 HAVING count(DISTINCT entity_id)=1
        )
        SELECT p.* EXCLUDE(body_text), c.doc_version_id IS NOT NULL AS present,
               c.input_parts AS current_text, a.instrument,
               h.issuer_id AS recorded_issuer,h.listing_date,h.delisting_date
        FROM previous p SEMI JOIN lacking USING(doc_version_id)
        LEFT JOIN actors a USING(doc_version_id) LEFT JOIN compact c USING(doc_version_id)
        LEFT JOIN history h ON h.instrument_id=a.instrument
   """).to_arrow_table().to_pylist()
    con.close()
    budget = NativeBudget(checkpoint)
    changes = defaultdict(dict)
    stats = Counter()
    for row in notes:
        ref = row["doc_version_id"]
        issuer = row["evidence_issuer_id"]
        instrument = row["instrument"]
        day = row["published_local_day"]
        if not (instrument and row["recorded_issuer"] == issuer and day and row["available_at"] and
                (row["listing_date"] is None or day >= row["listing_date"]) and
                (row["delisting_date"] is None or day <= row["delisting_date"])):
            raise ValueError(f"Prior issuer relation is not supported by the frozen historical registry: {ref}")
        existing = list(zip(row["input_parts"], row["evidence_keys"], strict=True))
        if not row["present"]:
            facts = clean_candidates(row, row["document_class"], existing, (), budget)
            if not facts:
                continue
            when = company_lifetime(row["title"] + "".join(text for text, _ in existing)) if row["kind"] == "news" else (
                180 if row["document_class"] == "periodic" else 30)
            caption = ((row["input_heading"] or "").splitlines()[0] if row["kind"] == "news" else row["title"])
            add = catalog_row(row, instrument, issuer, facts, budget, scope="company", topic=row["document_class"],
                              targets=(), age=when, heading=f"{caption} · {day}")
            changes[day.year][ref] = (add, None)
            stats["verified_historical_instruments_restored"] += 1
            stats["facts_restored"] += len(facts)
        else:
            current = {normal_literal(t) for t in row["current_text"]}
            after = []
            for old_text, key in existing:
                converted = compact_fact(old_text)
                if converted and (normalized := normal_literal(converted)) not in current:
                    after.append((converted, key))
                    current.add(normalized)
            if after:
                changes[day.year][ref] = (None, clean_candidates(row, row["document_class"], after, (), budget))
                stats["facts_restored"] += len(after)
    for path in sorted((candidate / "documents").glob("year=*/part.parquet")):
        year = int(path.parent.name.split("=")[1])
        context = {}
        if context_source is not None:
            overlay = context_source / path.relative_to(candidate / "documents")
            if not overlay.with_name("_build.json").is_file():
                raise ValueError(f"Context replay is incomplete for {year}")
            context = {d["doc_version_id"]: d for d in pq.ParquetFile(overlay).read().to_pylist()}
        folder = output / "documents"
        if year not in changes and not context:
            target = folder / path.relative_to(candidate / "documents")
            target.parent.mkdir(parents=True, exist_ok=True)
            os.link(path, target)
            continue
        remaining = changes.get(year, {})
        writer = PartitionWriter(folder, FACTS)
        for batch in pq.ParquetFile(path).iter_batches(batch_size=2048):
            for doc in batch.to_pylist():
                if amendment := remaining.pop(doc["doc_version_id"], None):
                    initial, extras = amendment
                    if initial is not None:
                        raise ValueError("Expected a new evidence version, got a duplicate")
                    for text, key, legacy, cost, score in extras:
                        if key not in doc["evidence_keys"]:
                            doc["input_parts"].append(text)
                            doc["evidence_keys"].append(key)
                            doc["fact_tokens"].append(cost)
                            doc["fact_scores"].append(score)
                            doc["same_fact_as_v9"].append(legacy)
                if addition := context.pop(doc["doc_version_id"], None):
                    for field in ("kind", "instrument_id", "issuer_id", "available_at"):
                        if doc[field] != addition[field]:
                            raise ValueError(f"Source context identity changed for {doc['doc_version_id']}")
                    current = {normal_literal(p) for p in doc["input_parts"]}
                    for i, (text, key, old) in enumerate(zip(addition["input_parts"], addition["evidence_keys"],
                                                              addition["same_fact_as_v9"], strict=True)):
                        normalized = normal_literal(text)
                        if old or key in doc["evidence_keys"] or normalized in current:
                            continue
                        for k in ("input_parts", "evidence_keys", "fact_tokens", "fact_scores", "same_fact_as_v9"):
                            doc[k].append(addition[k][i])
                        current.add(normalized)
                        stats["additional_context_facts"] += 1
                writer.write(year, doc)
        for document, extras in remaining.values():
            if extras is not None:
                raise ValueError("Previously present document vanished from the catalog during correction")
            writer.write(year, document)
        if context:
            raise ValueError(f"Verified financial context has no catalog document: {min(context)}")
        writer.close()
    write_json(output / "identity_migration.json", stats)
    return stats


def main():
    p = argparse.ArgumentParser(description=__doc__)
    for name in ("numeric", "legacy", "candidate", "output", "tokenizer"):
        p.add_argument("--" + name, type=Path, required=True)
    p.add_argument("--replayed-context", type=Path)
    args = p.parse_args()
    args.output.mkdir(parents=True, exist_ok=True)
    print(dict(reconcile(args.numeric, args.legacy, args.candidate, args.output, args.tokenizer,
                         args.replayed_context)), flush=True)


if __name__ == "__main__":
    main()
