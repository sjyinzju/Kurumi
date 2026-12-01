"""Recover explicitly attributed counterpart facts from the existing shared news evidence."""

from __future__ import annotations

import argparse
import re
from collections import Counter, defaultdict
from concurrent.futures import ProcessPoolExecutor, as_completed
from pathlib import Path

import duckdb
import pyarrow as pa
import pyarrow.parquet as pq

from kurumi.cn_m3_facts import FACTS, catalog_row, clean_candidates
from kurumi.cn_news_relevance import company_lifetime
from kurumi.cn_text_corpus import IdentityHistory, NativeBudget
from kurumi.cn_text_facts import fact_key, news_actors, news_units, substantive
from kurumi.cn_text_sources import sha, write_json

RELATION = re.compile(r"与.{2,60}(?:签订|签署|合作|共同|组建)|联合体|联合中标|供应商|供应给|"
                      r"采购自|供货|收购|受让|转让|认购|合资|标的公司|实际控制人|承销|债权人")
NOTICE = re.compile(r"(?:股份有限公司|集团有限公司).{0,65}(?:的公告|公告)(?:[（(].*)?$")
BULLETIN = re.compile(r"早报|午报|晚报|速览|热点一览|新闻简报|财经早餐|早知道")
SEPARATORS = re.compile(r"[；;]+")
WORKER = {}


def setup(identity, checkpoint):
    WORKER.update(identity=identity, tokenizer=checkpoint)


def claims(text, title, day, identity):
    # Keep each issuer's complete clause from a wire roundup.
    if BULLETIN.search(title) and SEPARATORS.search(text):
        for phrase in SEPARATORS.split(text):
            phrase = phrase.strip()
            if not substantive(phrase):
                continue
            matched = {instrument for _, _, instrument, _ in identity.mentions(phrase, day)}
            if len(matched) == 1:
                yield phrase, news_actors(phrase, identity, day)
        return
    if not RELATION.search(text) or SEPARATORS.search(text):
        return
    for unit, actors, _ in news_units(text, (0, len(text), None, text), identity, day):
        claim = unit[-1]
        if substantive(claim) and RELATION.search(claim):
            yield claim, actors


def extract(path, output):
    identity = WORKER["identity"]
    budget = NativeBudget(WORKER["tokenizer"])
    phrases = defaultdict(dict)
    officials = {}
    counts = Counter()
    for batch in pq.ParquetFile(path).iter_batches(batch_size=768):
        for d in batch.to_pylist():
            if (d["kind"], d["scope"]) != ("news", "company") or NOTICE.search(d["title"]):
                continue
            day = d["published_local_day"]
            for text in d["input_parts"]:
                if not (RELATION.search(text) or BULLETIN.search(d["title"]) and SEPARATORS.search(text)):
                    continue
                mentioned = {inst for _, _, inst, _ in identity.mentions(text, day)}
                if len(mentioned) < 2 or d["instrument_id"] not in mentioned:
                    continue
                counts["verified_multi_company_passages"] += 1
                for claim, actors in claims(text, d["title"], day, identity):
                    for instrument, name in actors:
                        other = identity.issuers.get(instrument)
                        if not other or other == d["issuer_id"] or instrument not in mentioned:
                            continue
                        key = d["source_url"], day, d["available_at"], instrument
                        officials[key] = d, other, name
                        phrases[key].setdefault(fact_key(other, name, claim), claim)
    rows = []
    for key, vals in sorted(phrases.items()):
        d, issuer, name = officials[key]
        url, day, stamp, instrument = key
        ref = f"{day.year}:" + sha(f"{url}|{stamp}|{instrument}|explicit_counterpart".encode())[:32]
        edition_group = sha(f"{d['version_group']}|{instrument}|explicit_counterpart".encode())[:32]
        source = d | {"version_group": edition_group, "event_thread": None, "duplicate_group": ref,
                      "correction_or_progress": d["is_update"]}
        parts = clean_candidates(source, "news", (), [(text, fact) for fact, text in vals.items()], budget)
        row = catalog_row(source, instrument, issuer, parts, budget, scope="company", topic="news",
                          targets=(), age=company_lifetime(d["title"] + "".join(vals.values())), new_ref=ref,
                          heading=f"{identity.name_at(instrument, day) or name} · {day}")
        if row:
            rows.append(row)
    path = output / path.parent.name / "part.parquet"
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix(".tmp")
    pq.write_table(pa.Table.from_pylist(rows, schema=FACTS), temp, compression="zstd")
    temp.replace(path)
    counts.update(document_versions=len(rows), fact_blocks=sum(len(d["input_parts"]) for d in rows))
    return path.parent.name, dict(counts)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("baseline", "numeric", "tokenizer", "output"):
        parser.add_argument("--" + name, type=Path, required=True)
    parser.add_argument("--workers", type=int, default=4)
    args = parser.parse_args()
    con = duckdb.connect(config={"threads": "3", "memory_limit": "2GB"})
    identity = IdentityHistory(con, args.numeric)
    con.close()
    results = {}
    with ProcessPoolExecutor(max_workers=args.workers, initializer=setup, initargs=(identity, args.tokenizer)) as pool:
        tasks = [pool.submit(extract, path, args.output)
                 for path in sorted((args.baseline / "documents").glob("year=*/part.parquet"))]
        for task in as_completed(tasks):
            year, stats = task.result()
            results[year] = stats
            print(year, stats, flush=True)
    write_json(args.output / "actor_replay.json", results)


if __name__ == "__main__":
    main()
