"""Recheck staged broad evidence against the current financial relevance rules."""

from __future__ import annotations

import argparse
from collections import Counter, defaultdict
from pathlib import Path

import pyarrow.parquet as pq

from .cn_m3_facts import FACTS
from .cn_news_relevance import WINDOWS, fact_relation
from .cn_text_corpus import NativeBudget
from .cn_text_facts import fact_key
from .cn_text_index import PartitionWriter
from .cn_text_sources import file_hash, read_json, sha, write_json
from .text_input import COMPACT_TEXT_FORMAT


def industry_dictionary(numeric):
    industries = defaultdict(set)
    base = numeric / "reference"
    for path in (base / "industry_membership.parquet", base / "industry_training_intervals.parquet"):
        table = pq.read_table(path, columns=["classification_version", "industry_code", "industry_name"])
        for row in table.to_pylist():
            if all(row.values()):
                industries[row["industry_name"]].add(row["classification_version"] + "|" + row["industry_code"])
    return industries


def qualify(source, output, numeric, tokenizer, supplements=(), years=None, company_replay=None):
    industries = industry_dictionary(numeric)
    budget = NativeBudget(tokenizer)
    total = Counter()
    rules = [file_hash(Path(__file__)), file_hash(Path(__file__).with_name("cn_news_relevance.py")), budget.revision]
    final_manifest = source.parent / "manifest.json"
    sealed = read_json(final_manifest) if final_manifest.is_file() else {}
    audited_facts = sealed["files"] if sealed.get("format") == COMPACT_TEXT_FORMAT else {}
    for p in sorted(source.glob("year=*/part.parquet")):
        year = int(p.parent.name.split("=")[-1])
        if years is not None and year not in years:
            continue
        paths = (p, *(root / p.relative_to(source) for root in supplements))
        inputs = []
        for path in paths:
            receipt = path.with_name("_build.json")
            if path.is_file() and receipt.is_file():
                inputs.append(read_json(receipt)["sha256"])
            elif path == p and (proof := audited_facts.get(p.relative_to(source.parent).as_posix())) and (
                path.is_file() and file_hash(path) == proof["sha256"]
            ):
                inputs.append(proof["sha256"])
            else:
                raise ValueError(f"Cannot qualify an incomplete fact input: {path}")
        if company_replay is not None:
            replay = company_replay / p.relative_to(source)
            inputs.append(read_json(replay.with_name("_build.json"))["sha256"])
        final = output / f"year={year}"
        proof = final / "_qualify.json"
        if proof.is_file():
            saved = read_json(proof)
            if saved["rules"] != rules or saved["inputs"] != inputs or saved["sha256"] != file_hash(final / "part.parquet"):
                raise ValueError(f"Previous qualification has differing rules or evidence: {final}")
            total.update(saved["counts"])
            continue
        if final.exists():
            raise FileExistsError(final)
        pending = output / f".qualify-{year}"
        if pending.exists():
            raise FileExistsError(pending)
        writer = PartitionWriter(pending, FACTS)
        ids = set()
        records = Counter()
        corrections = ({r["doc_version_id"]: r for r in pq.ParquetFile(replay).read().to_pylist()}
                       if company_replay is not None else {})
        for batch in (batch for path in paths for batch in pq.ParquetFile(path).iter_batches(batch_size=2048)):
            rows = batch.to_pylist()
            for i, doc in enumerate(rows):
                if candidate := corrections.pop(doc["doc_version_id"], None):
                    if (any(candidate[key] != doc[key] for key in ("kind", "issuer_id", "instrument_id", "available_at"))
                            or not set(doc["evidence_keys"]).issubset(candidate["evidence_keys"])):
                        raise ValueError(f"Incompatible new company evidence {doc['doc_version_id']}")
                    records["additional_company_news_facts"] += len(candidate["evidence_keys"]) - len(doc["evidence_keys"])
                    rows[i] = candidate
            heads = []
            for doc in rows:
                caption = (doc["input_heading"].split(" · ", 1)[0]
                           if doc["kind"] == "news" and doc["scope"] == "company" else doc["title"])
                heads.append(f"{caption} · {doc['published_local_day']}")
            costs = budget.counts(heads)
            for doc, heading, cost in zip(rows, heads, costs, strict=True):
                doc["input_heading"] = heading
                doc["heading_tokens"] = cost
                if doc["scope"] == "company":
                    if doc["doc_version_id"] in ids:
                        raise ValueError(f"Duplicate company evidence {doc['doc_version_id']}")
                    ids.add(doc["doc_version_id"])
                    writer.write(year, doc)
                    records["direct_records"] += 1
                    continue
                groups = defaultdict(list)
                for i, part in enumerate(doc["input_parts"]):
                    if result := fact_relation(doc["title"], part, doc["provider"], industries, doc["published_local_day"]):
                        group = result[:3]
                        groups[group].append(i)
                    else:
                        records["background_facts_rejected"] += 1
                for (scope, topic, targets), keep in groups.items():
                    if (scope, topic, targets) == (doc["scope"], doc["topic"], tuple(doc["targets"])):
                        ref = doc["doc_version_id"]
                    else:
                        ref = f"{year}:" + sha((doc["doc_version_id"] + topic + "|".join(targets)).encode())[:32]
                    if ref in ids:
                        raise ValueError(f"Requalified duplicate {ref}")
                    ids.add(ref)
                    reduced = doc | {"scope": scope, "topic": topic, "targets": list(targets), "doc_version_id": ref,
                                     "lifetime_days": WINDOWS[topic], "version_group": ref, "duplicate_group": ref}
                    for k in ("input_parts", "evidence_keys", "fact_tokens", "fact_scores", "same_fact_as_v9"):
                        reduced[k] = [doc[k][i] for i in keep]
                    reduced["evidence_keys"] = [fact_key(scope + "|" + topic, None, part) for part in reduced["input_parts"]]
                    writer.write(year, reduced)
                    records[f"kept/{scope}"] += len(keep)
        if corrections:
            raise ValueError(f"Company-news replay lacks the original verified release row: {min(corrections)}")
        writer.close()
        fresh = pending / f"year={year}"
        write_json(fresh / "_qualify.json", dict(rules=rules, inputs=inputs,
                                                sha256=file_hash(fresh / "part.parquet"), counts=records))
        fresh.replace(final)
        pending.rmdir()
        print(f"{year}: accepted compact records in {final}", flush=True)
        total.update(records)
    write_json(output / "_qualification.json", dict(total))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for key in ("source", "output", "numeric", "tokenizer"):
        parser.add_argument("--" + key, type=Path, required=True)
    parser.add_argument("--supplement", type=Path, action="append", default=[])
    parser.add_argument("--company-news-replay", type=Path)
    parser.add_argument("--years", nargs="+", type=int)
    args = parser.parse_args()
    args.output.mkdir(parents=True, exist_ok=True)
    qualify(args.source, args.output, args.numeric, args.tokenizer, args.supplement, args.years, args.company_news_replay)


if __name__ == "__main__":
    main()
