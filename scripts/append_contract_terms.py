"""Restore complete payment chains to the same publicly dated announcement versions."""

import argparse
from collections import Counter, defaultdict
from datetime import date, datetime
import json
from pathlib import Path

import pyarrow as pa
import pyarrow.parquet as pq

from kurumi.cn_m3_enhance import SEMANTIC_FACTS, rewrite_batch
from kurumi.cn_m3_facts import fact_importance
from kurumi.cn_text_corpus import NativeBudget
from kurumi.cn_text_facts import fact_key
from kurumi.cn_text_sources import file_hash, read_json, write_json


FACT_COLUMNS = (
    "input_parts", "evidence_keys", "fact_tokens", "fact_scores", "same_fact_as_v9",
    "semantic_keys", "event_keys", "usable_facts",
)


def append_facts(document, proof, native):
    checks = (
        document["kind"] == "announcement" and document["scope"] == "company",
        document["issuer_id"] == proof["issuer_id"],
        document["instrument_id"] == proof["instrument_id"],
        document["source_url"] == proof["source_url"],
        document["published_local_day"] == date.fromisoformat(proof["published_local_day"]),
        document["available_at"] == datetime.fromisoformat(proof["available_at_utc"]),
        len(proof["original_pdf_sha256"]) == 64 and len(proof["original_clause_locations"]) > 0,
    )
    if not all(checks):
        raise ValueError(f"Original contract provenance differs for {proof['doc_version_id']}")
    new = [f["text"] for f in proof["facts"] if f["kind"] == "contract_cashflow"]
    keys = [fact_key("announcement", document["issuer_id"], text) for text in new]
    if not keys or set(document["evidence_keys"]).intersection(keys) or len(keys) != len(set(keys)):
        raise ValueError(f"Repeated or missing original contract fact for {proof['doc_version_id']}")
    one = document | {
        "input_parts": new, "evidence_keys": keys, "fact_tokens": native.counts(new),
        "fact_scores": [fact_importance(text, "announcement") + 10 for text in new],
        "same_fact_as_v9": [False] * len(new),
    }
    rewritten, = rewrite_batch([one], native, Counter())
    if not all(rewritten["usable_facts"]):
        raise ValueError(f"Contract facts failed the shared quality filter for {proof['doc_version_id']}")
    before = len(document["input_parts"])
    combined = document | {key: document[key] + rewritten[key] for key in FACT_COLUMNS}
    return combined, {
        "doc_version_id": proof["doc_version_id"], "source_url": document["source_url"],
        "published_local_day": proof["published_local_day"], "available_at_utc": proof["available_at_utc"],
        "issuer_id": document["issuer_id"], "instrument_id": document["instrument_id"],
        "sample_id": proof["sample_id"], "original_sha256": proof["original_pdf_sha256"],
        "source_locations": proof["original_clause_locations"], "transaction_stage": proof["transaction_stage"],
        "contract_subject": proof["contract_subject"], "issuer_role": proof["issuer_role"],
        "counterparty": proof["counterparty"], "fact_roles": proof["facts"],
        "positions": list(range(before, before + len(keys))), "evidence_keys": keys,
    }


def append(catalog, source, tokenizer, output):
    expectation = read_json(source.with_name("batch-verification.json"))
    digest = file_hash(source)
    if digest != expectation["staged_jsonl_sha256"]:
        raise ValueError("The closed original-contract receipt changed")
    records = [json.loads(line) for line in source.read_text(encoding="utf-8").splitlines()]
    work = defaultdict(dict)
    for item in records:
        identity = item["doc_version_id"]
        work[identity[:4]][identity] = item
    if sum(map(len, work.values())) != len(records):
        raise ValueError("Contract sources must be independently identified")
    receipts = []
    native = NativeBudget(tokenizer)
    parts = []
    for year, affected in sorted(work.items()):
        file = catalog / "documents" / f"year={year}" / "part.parquet"
        old_sha = file_hash(file)
        temp = file.with_suffix(".contract-review.tmp")
        with pq.ParquetWriter(temp, SEMANTIC_FACTS, compression="zstd", compression_level=8) as writer:
            for batch in pq.ParquetFile(file).iter_batches(batch_size=2048):
                ids = batch.column("doc_version_id").to_pylist()
                if not any(identity in affected for identity in ids):
                    writer.write_batch(batch)
                    continue
                revised = []
                for document in batch.to_pylist():
                    original = affected.pop(document["doc_version_id"], None)
                    if original:
                        document, record = append_facts(document, original, native)
                        receipts.append(record)
                    revised.append(document)
                writer.write_table(pa.Table.from_pylist(revised, schema=SEMANTIC_FACTS))
        if affected or pq.ParquetFile(temp).metadata.num_rows != pq.ParquetFile(file).metadata.num_rows:
            raise ValueError(f"Contract source positions did not bind for {year}")
        temp.replace(file)
        parts.append({"year": year, "prior_sha256": old_sha, "sha256": file_hash(file)})
    result = {"records": receipts, "append_only": True, "source_receipt_sha256": digest,
              "affected_document_versions": len(receipts), "year_partitions": parts}
    write_json(output, result)
    print({"restored_contracts": len(receipts), "years": len(parts)}, flush=True)


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    for name in ("catalog", "source", "tokenizer", "output"):
        p.add_argument("--" + name, type=Path, required=True)
    append(**vars(p.parse_args()))
