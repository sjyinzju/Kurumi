"""Build the current semantic catalog from the sealed M3 evidence and new dated text."""

from __future__ import annotations

import argparse
import hashlib
from collections import Counter, defaultdict
from concurrent.futures import ProcessPoolExecutor, as_completed
from pathlib import Path

import pyarrow as pa
import pyarrow.parquet as pq

from .cn_m3_facts import FACTS, catalog_row, clean_candidates
from .cn_m3_qualify import industry_dictionary
from .cn_m3_semantics import (
    compact_language,
    compressed_heading,
    eligible_language,
    event_identity,
    material_identity,
    numeric_marks,
)
from .cn_news_relevance import NUMERICAL, SECTOR_LEVEL, WINDOWS, fact_relation
from .cn_text_corpus import NativeBudget
from .cn_text_facts import fact_key
from .cn_text_sources import file_hash, read_json, write_json

SEMANTIC_FACTS = pa.schema([
    *FACTS, ("semantic_keys", pa.list_(pa.string())), ("event_keys", pa.list_(pa.string())),
    ("usable_facts", pa.list_(pa.bool_())),
])
SOURCE_IDENTITY = ("kind", "scope", "issuer_id", "instrument_id", "source_url", "published_local_day")


def rewrite_batch(rows, budget, counts):
    rewrites = {}
    for row_number, row in enumerate(rows):
        heading = compressed_heading(row)
        if heading != row["input_heading"]:
            rewrites[row_number, -1] = heading
        for ordinal, source in enumerate(row["input_parts"]):
            compressed = compact_language(source)
            if compressed and compressed != source and numeric_marks(compressed) == numeric_marks(source):
                rewrites[row_number, ordinal] = compressed
    costs = budget.counts(list(rewrites.values())) if rewrites else ()
    # Evidence positions and original keys stay fixed throughout the conversion.
    for (row_number, ordinal), new_cost in zip(rewrites, costs, strict=True):
        row = rows[row_number]
        original_cost = row["heading_tokens"] if ordinal == -1 else row["fact_tokens"][ordinal]
        if not 0 < new_cost < original_cost:
            continue
        compressed = rewrites[row_number, ordinal]
        if ordinal == -1:
            row["input_heading"], row["heading_tokens"] = compressed, new_cost
        else:
            row["input_parts"][ordinal], row["fact_tokens"][ordinal] = compressed, new_cost
        counts["rewritten_headings" if ordinal == -1 else "rewritten_facts"] += 1
        counts["catalog_tokens_saved"] += original_cost - new_cost
    for row in rows:
        source = row["input_parts"]
        row["semantic_keys"] = [material_identity(row, p, k)
                                for p, k in zip(source, row["evidence_keys"], strict=True)]
        row["event_keys"] = [event_identity(row, p) for p in source]
        row["usable_facts"] = [eligible_language(row, p) for p in source]
        counts["excluded_fragments_or_old_context"] += row["usable_facts"].count(False)
    return rows


def sourced_industry(row, industries, budget):
    # Only explicit aggregate industry facts in previously issuer-attributed material
    # are re-used for other firms. The original part, publisher and clock are retained.
    if (row["kind"], row["scope"]) != ("news", "company"):
        return
    groups = defaultdict(list)
    for text in row["input_parts"]:
        if not (NUMERICAL.search(text) and SECTOR_LEVEL.search(text)):
            continue
        relation = fact_relation(row["title"], text, row["provider"], industries, row["published_local_day"])
        if not relation or relation[0] != "industry":
            continue
        _, topic, targets, impact = relation
        age = WINDOWS[topic]
        groups[(topic, tuple(targets), age)].append((text, impact))
    day = row["published_local_day"]
    for (topic, targets, age), parts in sorted(groups.items()):
        mask = "|".join((row["source_url"], str(day), topic, ",".join(targets)))
        ref = f"{day.year}:" + hashlib.sha256(mask.encode()).hexdigest()[:32]
        evidence = [(text, fact_key("industry|" + topic, None, text)) for text, _ in parts]
        facts = clean_candidates(row, "news", (), evidence, budget, news_impact=max(v for _, v in parts))
        converted = catalog_row(
            row | {"version_group": ref, "event_thread": None, "duplicate_group": ref,
                   "correction_or_progress": row["is_update"]},
            None, None, facts, budget, scope="industry", topic=topic, targets=targets, age=age,
            heading=f"{row['title']} · {day}", new_ref=ref,
        )
        if converted:
            yield converted


def identities(row):
    return tuple(row[k] for k in SOURCE_IDENTITY) + (row["topic"], tuple(sorted(row["targets"])))


def convert_partition(source, target, tokenizer, industries, reuse_industry):
    budget = NativeBudget(tokenizer)
    counts = Counter()
    target.parent.mkdir(parents=True, exist_ok=True)
    temp = target.with_suffix(".tmp")
    additions = {}
    already = set()
    with pq.ParquetWriter(temp, SEMANTIC_FACTS, compression="zstd", compression_level=8) as writer:
        for batch in pq.ParquetFile(source).iter_batches(batch_size=768):
            rows = batch.to_pylist()
            for row in rows:
                already.add(row["doc_version_id"])
                if reuse_industry:
                    for generated in sourced_industry(row, industries, budget):
                        additions.setdefault(generated["doc_version_id"], generated)
            writer.write_table(pa.Table.from_pylist(rewrite_batch(rows, budget, counts), schema=SEMANTIC_FACTS))
            counts["base_documents"] += len(rows)
            counts["base_facts"] += sum(len(row["evidence_keys"]) for row in rows)
        values = list(d for ref, d in additions.items() if ref not in already)
        for start in range(0, len(values), 768):
            block = rewrite_batch(values[start:start + 768], budget, counts)
            writer.write_table(pa.Table.from_pylist(block, schema=SEMANTIC_FACTS))
        counts["derived_industry_documents"] = len(values)
        counts["derived_industry_facts"] = sum(len(row["evidence_keys"]) for row in values)
    temp.replace(target)
    return dict(counts)


def merge_partition(path, sources, tokenizer):
    budget = NativeBudget(tokenizer)
    counts = Counter()
    # Read identity once, and keep the compressed main file streaming for the merge.
    keys = ("doc_version_id", *SOURCE_IDENTITY, "topic", "targets")
    existing = set()
    refs = set()
    for batch in pq.ParquetFile(path).iter_batches(batch_size=2048, columns=keys):
        for row in batch.to_pylist():
            refs.add(row["doc_version_id"])
            existing.add(identities(row))
    additions = []
    for source in sources:
        if not source.is_file():
            continue
        for batch in pq.ParquetFile(source).iter_batches(batch_size=512):
            for row in batch.to_pylist():
                key = identities(row)
                if row["doc_version_id"] in refs or key in existing:
                    counts["already_present"] += 1
                    continue
                if not any(eligible_language(row, part) for part in row["input_parts"]):
                    counts["no_usable_fact"] += 1
                    continue
                refs.add(row["doc_version_id"])
                existing.add(key)
                additions.append(row)
    if additions:
        tmp = path.with_suffix(".tmp")
        with pq.ParquetWriter(tmp, SEMANTIC_FACTS, compression="zstd", compression_level=8) as writer:
            for batch in pq.ParquetFile(path).iter_batches(batch_size=2048):
                writer.write_batch(batch)
            for start in range(0, len(additions), 768):
                rows = rewrite_batch(additions[start:start + 768], budget, counts)
                writer.write_table(pa.Table.from_pylist(rows, schema=SEMANTIC_FACTS))
                for row in rows:
                    counts["documents/" + row["provider"] + "/" + row["scope"]] += 1
                    counts["facts/" + row["provider"] + "/" + row["scope"]] += sum(row["usable_facts"])
        tmp.replace(path)
    return dict(counts)


def build(baseline, output, numeric, tokenizer, workers, *, supplements=(), reuse_industry=True):
    paths = sorted((baseline / "documents").glob("year=*/part.parquet"))
    if not paths:
        raise ValueError("No sealed M3 catalog to enhance")
    base_stamp = [file_hash(baseline / "manifest.json"), reuse_industry,
                  file_hash(Path(__file__)), file_hash(Path(__file__).with_name("cn_m3_semantics.py"))]
    industries = industry_dictionary(numeric) if reuse_industry else {}
    receipts = {}
    with ProcessPoolExecutor(max_workers=workers) as pool:
        jobs = {}
        for path in paths:
            year = path.parent.name
            target = output / year / "part.parquet"
            check = target.with_name("_semantic.json")
            if check.is_file():
                saved = read_json(check)
                if saved["base"] != base_stamp or file_hash(target) != saved["sha256"]:
                    raise ValueError(f"Semantic catalog dependency changed for {year}")
                receipts[year] = saved
            else:
                task = pool.submit(convert_partition, path, target, tokenizer, industries, reuse_industry)
                jobs[task] = (year, target, check)
        for task in as_completed(jobs):
            year, target, check = jobs[task]
            counts = task.result()
            stored = dict(base=base_stamp, sha256=file_hash(target), counts=counts)
            write_json(check, stored)
            receipts[year] = stored
            print(year, stored["counts"], flush=True)
    if supplements:
        with ProcessPoolExecutor(max_workers=workers) as pool:
            jobs = {}
            for year, saved in sorted(receipts.items()):
                target = output / year / "part.parquet"
                inputs = [k / year / "part.parquet" for k in supplements]
                digest = [file_hash(p) for p in inputs if p.is_file()]
                if saved.get("supplements"):
                    if digest != saved["supplements"]:
                        raise ValueError(f"Supplement dependencies changed for {year}")
                    continue
                jobs[pool.submit(merge_partition, target, inputs, tokenizer)] = (year, target, digest)
            for task in as_completed(jobs):
                year, target, digest = jobs[task]
                saved = receipts[year]
                counts = task.result()
                saved.update(sha256=file_hash(target), supplements=digest, additions=counts)
                write_json(target.with_name("_semantic.json"), saved)
                print(year, "sources", saved["additions"], flush=True)
    return receipts


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("baseline", "output", "numeric", "tokenizer"):
        parser.add_argument("--" + name, type=Path, required=True)
    parser.add_argument("--supplement", action="append", type=Path, default=[])
    parser.add_argument("--workers", type=int, default=5)
    args = parser.parse_args()
    build(args.baseline, args.output, args.numeric, args.tokenizer, args.workers, supplements=args.supplement)


if __name__ == "__main__":
    main()
