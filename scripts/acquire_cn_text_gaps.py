"""Acquire prioritized known gaps and bounded dated scopes from the official archives."""

from __future__ import annotations

import argparse
import re
from collections import Counter, defaultdict, deque
from concurrent.futures import ThreadPoolExecutor
from datetime import date
from pathlib import Path
from urllib.parse import urljoin, urlsplit

from kurumi.cn_text_corpus import initial_document
from kurumi.cn_text_index import collected_rows
from kurumi.cn_text_sources import (
    SIGNIFICANT_ANNOUNCEMENT,
    Capture,
    body_receipt,
    cninfo_scope,
    paper_scope,
    read_json,
    scope_row,
    soup,
    write_json,
)

PRIORITY_YEARS = (2026, 2025, 2024, 2018, 2019, 2017, 2021, 2020, 2022, 2023, 2016, 2015)
HIGH_VALUE = re.compile(r"合同|中标|业绩.*(?:预告|快报|修正)|投产|风险|担保|违约|诉讼|处罚|终止|停产|重组|更正")
ADMINISTRATIVE = re.compile(r"(?:摘要|英文版|会议决议|股东大会通知|法律意见书|独立董事|制度)$")
SSE_REGULATORY = "SSE-regulatory"
SSE_LISTS = (
    "https://www.sse.com.cn/regulation/listing/disposition/",
    "https://www.sse.com.cn/regulation/listing/measures/",
    "https://www.sse.com.cn/disclosure/credibility/supervision/measures/ident/",
)


def prioritized(capture, minimum, maximum):
    snapshot = [(p, read_json(p), "") for root in (capture.prior, capture.root) if root
                for p in sorted(root.glob("scopes/*/*.json"))]
    rows = collected_rows(snapshot, capture, None, None, minimum)
    sort_index = {year: rank for rank, year in enumerate(PRIORITY_YEARS)}
    for row in rows:
        raw_date = (row.get("published_raw") or "")[:10]
        if not row["source_url"] or not str(minimum) <= raw_date <= str(maximum):
            continue
        if row["kind"] == "announcement" and (not SIGNIFICANT_ANNOUNCEMENT.search(row["title"])
                or ADMINISTRATIVE.search(row["title"]) or int(row.get("declared_size_kib") or 0) > 4_096):
            continue
        if row.get("_body_receipt") and capture.reusable(row["_body_receipt"], row["title"]):
            continue
        yield sort_index.get(int(raw_date[:4]), 99), raw_date, row


def draw(rows, limits):
    groups = defaultdict(list)
    for rank, day, row in rows:
        bucket = row["kind"], rank, row.get("exchange") or row["provider"], day[:7]
        groups[bucket].append((HIGH_VALUE.search(row["title"]) is None, day, row))
    queues = [deque(sorted(rows, key=lambda item: (item[0], item[1], item[2]["source_url"])))
              for _, rows in sorted(groups.items())]
    seen = set()
    while queues and any(limits.values()):
        left = []
        for queue in queues:
            while queue:
                row = queue.popleft()[-1]
                mode = row["kind"]
                if not limits[mode]:
                    break
                if row["source_url"] in seen:
                    continue
                seen.add(row["source_url"])
                yield row
                limits[mode] -= 1
                if queue and limits[mode]:
                    left.append(queue)
                break
        queues = left


def acquire(capture, rows, cache, workers, previous_hashes):
    counts = Counter()
    new = set()
    failed = Counter()

    def fetch(row):
        receipt = body_receipt(capture, row, row["provider"])
        if receipt["query_status"] != "ok":
            return row["provider"], receipt.get("failure_reason") or receipt["query_status"], None
        body = initial_document(row | {k: receipt[k] for k in ("raw_ref", "raw_hash", "retrieved_at")}
                                | {"_body_receipt": receipt}, capture, {}, cache)
        return row["provider"], body["parse_status"], receipt["raw_hash"]

    with ThreadPoolExecutor(max_workers=workers) as pool:
        pending = iter(rows)
        while batch := [r for _, r in zip(range(workers * 3), pending)]:
            active = [r for r in batch if failed[r["provider"]] < workers * 3]
            for source, status, digest in pool.map(fetch, active):
                counts[(source, status)] += 1
                if status == "ok":
                    failed[source] = 0
                    if digest not in previous_hashes:
                        new.add(digest)
                elif not digest:
                    failed[source] += 1
            if sum(counts.values()) % 120 < workers * 3:
                print(f"Processed {sum(counts.values()):,}, new valid originals {len(new):,}", flush=True)
    return counts, new


def sse_scope(capture, url, identity):
    end = date(2026, 6, 30)
    start = date(2014, 7, 9)
    receipt = capture.fetch(SSE_REGULATORY, url)
    records = {}
    dated_links = 0
    if receipt["query_status"] == "ok":
        for link in soup(capture, receipt).select("a[href$='.pdf']"):
            title = link.get_text(" ", strip=True)
            parent = link.find_parent("li") or link.parent
            stamp = re.search(r"20\d{2}-\d{2}-\d{2}", parent.get_text(" ", strip=True))
            if not stamp:
                continue
            dated_links += 1
            day = date.fromisoformat(stamp[0])
            if not start <= day <= end or "公司" not in title:
                continue
            candidates = {i for _, _, i, _ in identity.mentions(title, day) if i.endswith(".SH")}
            if len(candidates) != 1:
                continue
            instrument = next(iter(candidates))
            symbol = instrument.rsplit("-", 1)[-1].partition(".")[0]
            if identity.from_code(symbol, "SSE", day) != instrument:
                continue
            pdf_url = urljoin(url, link["href"])
            if urlsplit(pdf_url).netloc != "www.sse.com.cn":
                continue
            records[pdf_url] = dict(kind="announcement", provider=SSE_REGULATORY, publisher="上海证券交易所",
                                    source_doc_id=urlsplit(pdf_url).path, source_url=pdf_url, title=title,
                                    symbol=symbol, exchange="SSE", published_raw=day.isoformat(),
                                    time_evidence="dated SSE official list with matching issuer and attachment",
                                    index_ref=receipt.get("raw_ref"), index_hash=receipt.get("raw_hash"),
                                    retrieved_at=receipt["retrieved_at"])
    key = "dated-list-" + url.rstrip("/").rsplit("/", 1)[1]
    status = "partial" if records else "failed"
    scope = scope_row(SSE_REGULATORY, "announcement", key, start, end, status, [receipt], list(records.values()),
                      reason="partial_official_index" if dated_links else receipt.get("failure_reason", "no_dated_pdf_links"))
    scope["observed_dated_links"] = dated_links
    write_json(capture.scope(SSE_REGULATORY, key), scope)
    return scope


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for key in ("capture", "prior-capture", "output", "cache"):
        parser.add_argument("--" + key, required=True, type=Path)
    parser.add_argument("--news", type=int, default=160)
    parser.add_argument("--announcements", type=int, default=900)
    parser.add_argument("--workers", type=int, default=4, choices=range(1, 7))
    parser.add_argument("--interval", type=float, default=.30)
    parser.add_argument("--extra-dates", type=Path, help="Optional dated official archive queues, one date per line")
    parser.add_argument("--retry-failed", action="store_true", help="Retry recent failures after transport recovery")
    parser.add_argument("--sse-numeric", type=Path, help="Read the official SSE regulatory attachments using frozen identity")
    args = parser.parse_args()
    if args.interval < .2 or min(args.news, args.announcements) < 0:
        parser.error("invalid pace or body quota")
    capture = Capture(args.capture.resolve(), interval=args.interval, prior=args.prior_capture.resolve(),
                      retry_failed=args.retry_failed)
    existing = {path.stem for path in capture.texts.root.glob("originals/*/*.json")}
    limits = {"news": args.news, "announcement": args.announcements}
    counts, new = Counter(), set()
    if any(limits.values()):
        queued = draw(prioritized(capture, date(2014, 7, 9), date(2026, 6, 30)), limits.copy())
        counts, new = acquire(capture, queued, args.cache, args.workers, existing)
    scopes = []
    if args.extra_dates:
        text = args.extra_dates.read_text(encoding="utf-8-sig")
        dates = [date.fromisoformat(line.strip()) for line in text.splitlines() if line.strip()]
        candidates = []
        for day in dates:
            for scope in (paper_scope(capture, day), cninfo_scope(capture, "SZSE", day, day)):
                scopes.append({k: scope[k] for k in ("source", "scope_key", "query_status", "pagination_complete",
                                                     "returned_count", "failure_reason")})
                for row in scope["records"]:
                    if row["source_url"] and (row["kind"] == "news" or SIGNIFICANT_ANNOUNCEMENT.search(row["title"])):
                        candidates.append((0, day.isoformat(), row))
        extra, acquired = acquire(capture, draw(candidates, limits.copy()), args.cache, args.workers, existing | new)
        counts.update(extra)
        new.update(acquired)
    if args.sse_numeric:
        import duckdb

        from kurumi.cn_text_corpus import IdentityHistory
        from kurumi.cn_text_index import checked_anchor

        numeric, _, _ = checked_anchor(args.sse_numeric)
        with duckdb.connect(config={"threads": 2, "memory_limit": "1250MB"}) as con:
            identity = IdentityHistory(con, numeric)
        candidates = []
        for url in SSE_LISTS:
            scope = sse_scope(capture, url, identity)
            scopes.append({k: scope[k] for k in ("source", "scope_key", "query_status", "pagination_complete",
                                                 "returned_count", "failure_reason", "observed_dated_links")})
            candidates.extend(scope["records"])
        extra, acquired = acquire(capture, candidates, args.cache, args.workers, existing | new)
        counts.update(extra)
        new.update(acquired)
    write_json(args.output, {"new_raw_hashes": sorted(new), "new_valid_originals": len(new), "scopes": scopes,
                             "attempts": [dict(source=s, status=k, count=n) for (s, k), n in sorted(counts.items())]})


if __name__ == "__main__":
    main()
