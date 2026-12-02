"""Validate dated, issuer-scoped first-party fact receipts and write M3 evidence."""

from __future__ import annotations

import argparse
import hashlib
import json
import re
from collections import Counter, defaultdict
from datetime import date, datetime
from pathlib import Path
from urllib.parse import urlsplit

import duckdb
import pyarrow as pa
import pyarrow.parquet as pq

from kurumi.cn_m3_facts import FACTS, catalog_row, fact_importance
from kurumi.cn_news_relevance import company_lifetime
from kurumi.cn_text_corpus import IdentityHistory, NativeBudget, publication
from kurumi.cn_text_facts import fact_key

VENUE = {"SH": "SSE", "SZ": "SZSE", "BJ": "BSE"}


def verified_row(record, code, identity, budget, first, last, *, verified_http_hosts=()):
    parsed_url = urlsplit(record["source_url"])
    raw_clock = record["published_raw"]
    day, _, availability, precision = publication(raw_clock)
    # Some issuer archives still publish over HTTP. Bind these to a verified host,
    # the original content hash, and an independently published HTTPS authority record.
    authority = urlsplit(record.get("authority_url") or "")
    verified_legacy = (parsed_url.scheme == "http" and parsed_url.netloc.casefold() in verified_http_hosts
                       and parsed_url.netloc.casefold() == parsed_url.hostname
                       and authority.scheme == "https" and authority.hostname
                       and re.fullmatch(r"[0-9a-f]{64}", record.get("source_sha256") or ""))
    if (not parsed_url.hostname or not (parsed_url.scheme == "https" or verified_legacy)
            or not day or not first <= day <= last):
        raise ValueError("A first-party receipt lacks a documented URL or a publication day in scope")
    if bound := record.get("available_at"):
        bound = datetime.fromisoformat(bound)
        if not bound.tzinfo or bound < availability:
            raise ValueError("Declared availability precedes the publication evidence")
        availability = bound
    symbol, venue = code.split(".")
    instrument = identity.from_code(symbol, VENUE[venue], day)
    if instrument is None:
        raise ValueError(f"No unique historical instrument for {code} on {day}")
    issuer = identity.issuers[instrument]
    name = identity.name_at(instrument, day) or record["publisher"]
    ref_key = f"{record['kind']}\x1f{record['source_url']}\x1f{instrument}\x1f{day}"
    ref = f"{day.year}:" + hashlib.sha256(ref_key.encode()).hexdigest()[:32]
    doc_class = "news" if record["kind"] == "news" else "event"
    row = record | dict(doc_version_id=ref, published_local_day=day, available_at=availability,
                        time_precision=precision, document_class=doc_class)
    evidence = {}
    for text in record["facts"]:
        evidence.setdefault(fact_key(issuer, name, text), text)
    costs = budget.counts(list(evidence.values()))
    if not evidence or any(not 0 < tokens <= 550 for tokens in costs):
        raise ValueError(f"A manually verified passage has no complete native fact window for {code} on {day}")
    parts = [(text, key, False, tokens, fact_importance(text, doc_class))
             for (key, text), tokens in zip(evidence.items(), costs, strict=True)]
    age = company_lifetime(record["title"] + " ".join(record["facts"])) if doc_class == "news" else 30
    return catalog_row(row, instrument, issuer, parts, budget, scope="company",
                       topic=record["topic"], targets=(), age=age)


def stage(receipts, output, numeric, tokenizer, first, last, *, verified_http_hosts=()):
    with duckdb.connect(config={"threads": "3", "memory_limit": "2GB"}) as connection:
        identity = IdentityHistory(connection, numeric)
    budget = NativeBudget(tokenizer)
    counts = Counter()
    documents = defaultdict(list)
    refs = set()
    for path in receipts:
        with path.open(encoding="utf-8-sig") as f:
            for line in f:
                record = json.loads(line)
                for code in dict.fromkeys(record["codes"]):
                    row = verified_row(record, code, identity, budget, first, last,
                                       verified_http_hosts=verified_http_hosts)
                    if row is None:
                        counts["no_substantive_fact"] += 1
                        continue
                    if row["doc_version_id"] in refs:
                        counts["repeated_source_version"] += 1
                        continue
                    refs.add(row["doc_version_id"])
                    documents[row["published_local_day"].year].append(row)
                    counts[f"documents/{row['kind']}"] += 1
                    counts[f"facts/{row['kind']}"] += len(row["input_parts"])
    for year, items in documents.items():
        path = output / f"year={year}" / "part.parquet"
        path.parent.mkdir(parents=True, exist_ok=True)
        pq.write_table(pa.Table.from_pylist(items, schema=FACTS), path, compression="zstd")
    (output / "stats.json").write_text(json.dumps(counts, ensure_ascii=False), encoding="utf-8")
    return counts


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("receipts", type=Path, nargs="+")
    for arg in ("output", "numeric", "tokenizer"):
        p.add_argument("--" + arg, type=Path, required=True)
    p.add_argument("--from", dest="first", type=date.fromisoformat, required=True)
    p.add_argument("--through", type=date.fromisoformat, required=True)
    p.add_argument("--verified-http-host", action="append", default=[], metavar="HOST",
                   help="Public legacy archive host verified against an HTTPS authority record")
    args = p.parse_args()
    args.output.mkdir(parents=True, exist_ok=True)
    print(stage(args.receipts, args.output, args.numeric, args.tokenizer, args.first, args.through,
                verified_http_hosts=frozenset(host.casefold() for host in args.verified_http_host)))


if __name__ == "__main__":
    main()
