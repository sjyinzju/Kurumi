"""Resume the known body gap queue from the official archives."""

from __future__ import annotations

import argparse
import re
from array import array
from bisect import bisect_right
from collections import Counter, defaultdict, deque
from concurrent.futures import FIRST_COMPLETED, ProcessPoolExecutor, ThreadPoolExecutor, wait
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from urllib.parse import urljoin, urlsplit

from kurumi.cn_text_corpus import document_class, initial_document
from kurumi.cn_text_index import LOOKBACK
from kurumi.cn_text_sources import (
    SIGNIFICANT_ANNOUNCEMENT,
    Capture,
    body_receipt,
    cninfo_scope,
    paper_scope,
    read_json,
    record_key,
    scope_row,
    soup,
    write_json,
)

PRIORITY_YEARS = (2026, 2025, 2024, 2018, 2019, 2017, 2021, 2020, 2022, 2023, 2016, 2015)
HIGH_VALUE = re.compile(r"合同|中标|业绩.*(?:预告|快报|修正)|投产|风险|担保|违约|诉讼|处罚|终止|停产|重组|更正")
ADMINISTRATIVE = re.compile(r"(?:摘要|英文版|会议决议|股东大会通知|法律意见书|独立董事|制度)$")
REPORT_TITLE = re.compile(r"(?:年度报告|半年度报告|(?:第)?[一三]季(?:度)?报(?:告)?)"
                          r"(?:全文)?(?:[（(](?:修订|更正|更新)[^）)]*[）)])?$")
SSE_REGULATORY = "SSE-regulatory"
SSE_LISTS = (
    "https://www.sse.com.cn/regulation/listing/disposition/",
    "https://www.sse.com.cn/regulation/listing/measures/",
    "https://www.sse.com.cn/disclosure/credibility/supervision/measures/ident/",
)


def prioritized(capture, minimum, maximum, *, kind=None, provider=None, already_verified=()):
    roots = tuple(root for root in (capture.root, capture.prior) if root)
    receipts = {root: {(p.parent.name, p.stem) for p in root.glob("bodies/*/*.json")} for root in roots}
    sort_index = {year: rank for rank, year in enumerate(PRIORITY_YEARS)}
    first_day, last_day = str(minimum), str(maximum)
    seen = set()

    def usable(row, key):
        for root, names in receipts.items():
            if (row["provider"], key) not in names:
                continue
            receipt = read_json(root / "bodies" / row["provider"] / f"{key}.json")
            if receipt.get("raw_hash") in already_verified:
                return True
            if receipt.get("raw_ref") and root != capture.root:
                receipt["raw_ref"] = (root / receipt["raw_ref"]).as_posix()
            if capture.reusable(receipt, row["title"]):
                return True
        return row.get("raw_hash") in already_verified

    for root in roots:
        for path in sorted(root.glob("scopes/*/*.json")):
            if path.parent.name == "SSE-disclosure" or (provider and path.parent.name != provider):
                # The exchange attachment host serves an interactive JavaScript page.
                continue
            scope = read_json(path)
            if kind and scope["kind"] != kind:
                continue
            for row in scope["records"]:
                raw_date = (row.get("published_raw") or "")[:10]
                if not row["source_url"] or not first_day <= raw_date <= last_day:
                    continue
                key = record_key(row)
                if key in seen:
                    continue
                seen.add(key)
                if not usable(row, key):
                    yield sort_index.get(int(raw_date[:4]), 99), raw_date, row


def draw(rows, limits, priority_days=None, uncovered_days=None):
    groups = defaultdict(list)
    for rank, day, row in rows:
        issuer = row.get("exchange"), row.get("symbol")
        dates = (priority_days or {}).get(issuer, ())
        periodic = bool(REPORT_TITLE.search(row["title"]))
        window = "company_news" if row["kind"] == "news" else document_class(row)
        lookback = LOOKBACK[window]
        observed = date.fromisoformat(day)
        frozen = bisect_right(dates, observed + timedelta(days=lookback - 1)) - bisect_right(dates, observed)
        missing = (uncovered_days or {}).get(issuer, ())
        stamp = observed.toordinal()
        opportunity = (bisect_right(missing, stamp + lookback - 1) - bisect_right(missing, stamp))
        title_rank = (-1 if periodic else 0 if HIGH_VALUE.search(row["title"]) or
                      SIGNIFICANT_ANNOUNCEMENT.search(row["title"])
                      else 2 if ADMINISTRATIVE.search(row["title"]) else 1)
        bucket = row["kind"], title_rank, rank, row.get("exchange") or row["provider"], day[:7]
        cost = row.get("declared_size_kib")
        known_cost = cost if isinstance(cost, (int, float)) and cost > 0 else float("inf")
        groups[bucket].append((-frozen, -opportunity, known_cost, day, row))
    # Interleave full reports and significant events across years before processing ordinary filings.
    queues = defaultdict(list)
    for (_, tier, *_), rows in sorted(groups.items()):
        queues[max(0, tier)].append(deque(sorted(rows, key=lambda item: (*item[:-1], item[-1]["source_url"]))))
    groups.clear()
    del priority_days, uncovered_days
    seen = set()
    for band in sorted(queues):
        active = queues[band]
        while active:
            left = []
            for queue in active:
                while queue:
                    row = queue.popleft()[-1]
                    mode = row["kind"]
                    if limits[mode] == 0:
                        break
                    key = record_key(row)
                    if key in seen:
                        continue
                    seen.add(key)
                    yield row
                    if limits[mode] is not None:
                        limits[mode] -= 1
                    if queue and limits[mode] != 0:
                        left.append(queue)
                    break
            active = left


def acquire(capture, rows, cache, workers, previous_hashes, *, checkpoint=None):
    counts = Counter()
    new = set()
    failed = Counter()
    blocked = set()
    started = datetime.now(UTC)

    def fetch(row):
        receipt = body_receipt(capture, row, row["provider"])
        fresh = datetime.fromisoformat(receipt["retrieved_at"]) >= started
        if receipt["query_status"] != "ok":
            return row["provider"], receipt.get("failure_reason") or receipt["query_status"], None, fresh
        body = initial_document(row | {k: receipt[k] for k in ("raw_ref", "raw_hash", "retrieved_at")}
                                | {"_body_receipt": receipt}, capture, {}, cache)
        return row["provider"], body["parse_status"], receipt["raw_hash"], fresh

    with ThreadPoolExecutor(max_workers=workers) as pool:
        pending = iter(rows)
        active = set()
        checkpoint_at = 120
        while True:
            while len(active) < workers * 2 and (row := next(pending, None)) is not None:
                source = row["provider"]
                if source in blocked:
                    counts[(source, "deferred_after_repeated_transport_failure")] += 1
                else:
                    active.add(pool.submit(fetch, row))
            if not active:
                break
            finished, active = wait(active, return_when=FIRST_COMPLETED)
            for result in finished:
                source, status, digest, fresh = result.result()
                counts[(source, status)] += 1
                if fresh:
                    transport_failure = status in {
                        "HTTP_401", "HTTP_403", "HTTP_429", "HTTP_502", "HTTP_503", "HTTP_504",
                        "ConnectTimeout", "ConnectionError", "ReadTimeout", "ProxyError", "SSLError",
                        "ChunkedEncodingError", "publisher_javascript_gate",
                    }
                    failed[source] = failed[source] + 1 if transport_failure else 0
                    if failed[source] >= workers * 3:
                        blocked.add(source)
                if status == "ok":
                    if digest not in previous_hashes:
                        new.add(digest)
            processed = sum(counts.values())
            if processed >= checkpoint_at:
                print(f"Processed {processed:,}, new valid originals {len(new):,}, deferred sources {sorted(blocked)}",
                      flush=True)
                if checkpoint:
                    checkpoint(counts, new)
                checkpoint_at = processed + 120
    return counts, new


def frozen_dates(paths, previous=None, kind=None):
    if not paths:
        return {}
    import pyarrow as pa
    import pyarrow.parquet as pq

    venues = {"SH": "SSE", "SZ": "SZSE", "BJ": "BSE"}
    columns = ["sample_id", "security_id", "local_trade_date"]
    keys = pa.concat_tables([pq.read_table(path, columns=columns) for path in paths])
    if previous and kind:
        import duckdb

        with duckdb.connect(config={"threads": 2, "memory_limit": "1400MB"}) as con:
            con.register("selected", keys)
            con.read_parquet(str(previous / "sample_text_index/**/*.parquet")).create_view("indexed")
            if kind == "news":
                con.read_parquet(str(previous / "documents/**/*.parquet")).create_view("docs")
                absent = """NOT EXISTS (
                    SELECT 1 FROM unnest(i.news_refs) AS n(ref)
                    JOIN docs d ON d.doc_version_id=n.ref AND d.evidence_issuer_id=i.issuer_id
                )"""
            else:
                absent = "coalesce(len(i.announcement_refs),0)=0"
            keys = con.execute(f"""
                SELECT s.* FROM selected s LEFT JOIN indexed i USING(sample_id,local_trade_date)
                WHERE {absent}
            """).to_arrow_table()
    grouped = defaultdict(set)
    for row in keys.to_pylist():
        code, suffix = row["security_id"].rsplit("-", 1)[-1].split(".", 1)
        if suffix in venues:
            grouped[venues[suffix], code].add(row["local_trade_date"])
    return {key: sorted(value) for key, value in grouped.items()}


def uncovered_announcement_days(previous, anchor):
    if not previous or not anchor:
        return {}
    import duckdb

    from kurumi.cn_text_index import checked_anchor

    numeric, _, _ = checked_anchor(anchor)
    with duckdb.connect(config={"threads": 2, "memory_limit": "900MB"}) as con:
        con.execute("SET enable_progress_bar=false")
        con.read_parquet(str(previous / "sample_text_index/**/*.parquet")).create_view("indexed")
        con.read_parquet(str(numeric / "reports/training_samples.parquet")).create_view("eligible")
        cursor = con.execute("""
            SELECT i.instrument_id, list(epoch(i.local_trade_date)::BIGINT // 86400 + 719163
                                        ORDER BY i.local_trade_date)
            FROM indexed i SEMI JOIN eligible e USING(sample_id,local_trade_date,split)
            WHERE len(i.announcement_refs)=0 GROUP BY i.instrument_id
        """)
        venues = {"SH": "SSE", "SZ": "SZSE", "BJ": "BSE"}
        days = {}
        while rows := cursor.fetchmany(128):
            for instrument, dates in rows:
                code, suffix = instrument.rsplit("-", 1)[-1].split(".", 1)
                if suffix in venues:
                    days[venues[suffix], code] = array("i", dates)
    return days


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
    parser.add_argument("--news", type=int, help="Optional bound for one explicit trial")
    parser.add_argument("--announcements", type=int, help="Optional bound for one explicit trial")
    parser.add_argument("--workers", type=int, default=6, choices=range(1, 13))
    parser.add_argument("--pdf-workers", type=int, default=1, choices=range(1, 7))
    parser.add_argument("--interval", type=float, default=.30)
    parser.add_argument("--kind", choices=("news", "announcement"))
    parser.add_argument("--provider", help="One source in the existing receipt inventory")
    parser.add_argument("--previous", type=Path, help="Previously validated formal release")
    parser.add_argument("--numeric", type=Path, help="Pinned supervised mother set for historical acquisition priority")
    parser.add_argument("--priority-samples", type=Path, action="append")
    parser.add_argument("--extra-dates", type=Path, help="Optional dated official archive queues, one date per line")
    parser.add_argument("--retry-failed", action="store_true", help="Retry recent failures after transport recovery")
    parser.add_argument("--sse-numeric", type=Path, help="Read the official SSE regulatory attachments using frozen identity")
    args = parser.parse_args()
    if args.interval < .15 or any(n is not None and n < 0 for n in (args.news, args.announcements)):
        parser.error("invalid request pace or optional trial bound")
    capture = Capture(args.capture.resolve(), interval=args.interval, prior=args.prior_capture.resolve(),
                      retry_failed=args.retry_failed)
    if args.pdf_workers == 1:
        run_queue(args, capture)
    else:
        with ProcessPoolExecutor(args.pdf_workers) as pool:
            capture.pdf_executor = pool
            run_queue(args, capture)


def run_queue(args, capture):
    baseline = args.output.with_suffix(".originals.json")
    if not baseline.is_file():
        write_json(baseline, sorted(path.stem for path in capture.texts.root.glob("originals/*/*.json")))
    existing = set(read_json(baseline))
    already_verified = set()
    if args.previous:
        import pyarrow.dataset as ds

        documents = ds.dataset(args.previous / "documents", format="parquet")
        statuses = ["ok"] if args.retry_failed else ["ok", "partial"]
        verified = documents.to_table(columns=["raw_hash", "body_hash"], filter=ds.field("parse_status").isin(statuses))
        already_verified = {r["raw_hash"] for r in verified.to_pylist()
                            if r["raw_hash"] and capture.texts.body_path(r["body_hash"]).is_file()}
    limits = {"news": args.news, "announcement": args.announcements}
    previous = read_json(args.output) if args.output.is_file() else {}
    counts = Counter({(r["source"], r["status"]): r["count"] for r in previous.get("attempts", ())})
    new = set(previous.get("new_raw_hashes", ()))
    scopes = previous.get("scopes", [])

    def save_more(attempts=None, digests=()):
        merged = counts + (attempts or Counter())
        originals = new | set(digests)
        write_json(args.output, {"new_raw_hashes": sorted(originals), "new_valid_originals": len(originals),
                                 "scopes": scopes, "attempts": [
                                     dict(source=s, status=k, count=n) for (s, k), n in sorted(merged.items())]})

    if any(n != 0 for n in limits.values()):
        candidates = prioritized(capture, date(2014, 7, 9), date(2026, 6, 30), kind=args.kind,
                                 provider=args.provider, already_verified=already_verified)
        priority = frozen_dates(args.priority_samples, args.previous, args.kind)
        population = uncovered_announcement_days(args.previous, args.numeric) if args.kind != "news" else {}
        if population:
            print(f"Prioritizing {sum(map(len, population.values())):,} uncovered supervised announcement days", flush=True)
        queued = draw(candidates, limits.copy(), priority, population)
        del priority, population
        acquired, digests = acquire(capture, queued, args.cache, args.workers, existing, checkpoint=save_more)
        counts.update(acquired)
        new.update(digests)
    if args.extra_dates:
        text = args.extra_dates.read_text(encoding="utf-8-sig")
        dates = [date.fromisoformat(line.strip()) for line in text.splitlines() if line.strip()]
        candidates = []
        for day in dates:
            for scope in (paper_scope(capture, day), cninfo_scope(capture, "SZSE", day, day)):
                scopes.append({k: scope[k] for k in ("source", "scope_key", "query_status", "pagination_complete",
                                                     "returned_count", "failure_reason")})
                for row in scope["records"]:
                    if row["source_url"] and (not args.kind or row["kind"] == args.kind):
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
    save_more()


if __name__ == "__main__":
    main()
