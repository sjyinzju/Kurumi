"""Collect paginated issuer disclosures from the exchange's public dated catalog."""

from __future__ import annotations

import argparse
import html
import json
import re
from datetime import date, datetime
from itertools import count
from pathlib import Path
from urllib.parse import urljoin, urlsplit

from acquire_cn_text_gaps import PRIORITY_YEARS, REPORT_TITLE, acquire
from kurumi.cn_pit import LOCAL
from kurumi.cn_text_sources import Capture, days, read_json, scope_row, write_json

CATALOGS = {
    "SSE": ("https://query.sse.com.cn/security/stock/queryCompanyBulletin.do",
            "https://www.sse.com.cn/disclosure/listedinfo/announcement/"),
    "SZSE": ("https://www.szse.cn/api/disc/announcement/annList",
             "https://www.szse.cn/disclosure/listed/notice/index.html"),
}
DAY_IN_PDF = re.compile(r"/(20\d{2}-\d{2}-\d{2})/[^/]+\.pdf$", re.I)


def query(capture, exchange, start, end, page):
    provider = exchange + "-disclosure"
    url, referer = CATALOGS[exchange]
    if exchange == "SSE":
        params = {"isPagination": "true", "securityType": "0101", "reportType2": "DQBG", "reportType": "ALL",
                  "beginDate": str(start), "endDate": str(end), "pageHelp.pageSize": 25,
                  "pageHelp.pageNo": page, "pageHelp.beginPage": page, "pageHelp.endPage": page,
                  "pageHelp.cacheSize": 1}
        receipt = capture.fetch(provider, url, "json", params=params, referer=referer)
    else:
        params = {"seDate": [str(start), str(end)], "channelCode": ["listedNotice_disc"],
                  "pageSize": 50, "pageNum": page, "stock": [], "bigCategoryId": []}
        receipt = capture.fetch(provider, url, "json", json_data=params, referer=referer)
    return receipt


def record(exchange, item, receipt, start, end):
    if exchange == "SSE":
        path, title, stamp = item.get("URL"), item.get("TITLE"), item.get("SSEDATE")
        symbols, issuer, identifier = [item.get("SECURITY_CODE")], None, path
        base = "https://www.sse.com.cn/"
    else:
        path, title, stamp = item.get("attachPath"), item.get("title"), item.get("publishTime")
        symbols, names, identifier = item.get("secCode") or (), item.get("secName") or (), item.get("annId")
        issuer = names[0] if len(names) == 1 else None
        base = "https://disc.static.szse.cn/"
    if (not path or not title or not stamp or not identifier or len(symbols) != 1
            or not re.fullmatch(r"\d{6}", symbols[0] or "")):
        return None
    target = urljoin(base, path)
    location = urlsplit(target)
    original_day = DAY_IN_PDF.search(location.path)
    try:
        published = datetime.fromisoformat(stamp)
    except (TypeError, ValueError):
        return None
    if (not original_day or location.scheme != "https" or location.hostname != urlsplit(base).hostname
            or str(published.date()) != original_day[1] or not start <= published.date() <= end):
        return None
    earliest = published.date().isoformat() if exchange == "SSE" else published.replace(tzinfo=LOCAL).isoformat()
    return dict(kind="announcement", provider=exchange + "-disclosure", publisher=issuer,
                symbol=symbols[0], exchange=exchange, source_doc_id=str(identifier), source_url=target,
                title=html.unescape(re.sub(r"<[^>]+>", "", title)), published_raw=earliest,
                provider_time=stamp,
                time_evidence="dated original release in exchange disclosure directory",
                index_ref=receipt["raw_ref"], index_hash=receipt["raw_hash"], retrieved_at=receipt["retrieved_at"])


def exchange_scope(capture, exchange, start, end):
    provider = exchange + "-disclosure"
    category = "periodic" if exchange == "SSE" else ""
    key = f"dated-{category or 'all'}-{start}-{end}"
    out = capture.scope(provider, key)
    if out.is_file():
        previous = read_json(out)
        if previous["pagination_complete"]:
            return previous
    receipts, records, seen = [], {}, set()
    expected = None
    complete = False
    failure = None
    for page in count(1):
        prior = len(seen)
        receipt = query(capture, exchange, start, end, page)
        receipts.append(receipt)
        if receipt["query_status"] != "ok":
            failure = receipt.get("failure_reason", "directory_failed")
            break
        payload = json.loads(capture.read(receipt))
        if exchange == "SSE":
            rows, total = payload.get("result"), payload.get("pageHelp", {}).get("total")
        else:
            rows, total = payload.get("data"), payload.get("announceCount")
        if not isinstance(rows, list) or type(total) is not int or total < 0:
            failure = "unexpected_directory_schema"
            break
        if expected is not None and total != expected:
            failure = "changing_pagination_total"
            break
        expected = total
        for item in rows:
            seen.add((item.get("URL"), item.get("TITLE")) if exchange == "SSE" else item.get("id"))
            row = record(exchange, item, receipt, start, end)
            if row:
                records[row["source_doc_id"], row["source_url"]] = row
        if len(seen) == total:
            complete = True
            break
        if len(seen) == prior or len(seen) > total:
            failure = "pagination_reset_or_count_mismatch"
            break
    status = ("ok" if records else "empty") if complete else ("partial" if records else "failed")
    payload = scope_row(provider, "announcement", key, start, end, status, receipts,
                        list(records.values()), complete=complete, reason=failure)
    payload.update(exchange=exchange, category=category, provider_total=expected, observed_distinct=len(seen))
    write_json(out, payload)
    return payload


def main():
    args = argparse.ArgumentParser(description=__doc__)
    args.add_argument("exchange", choices=CATALOGS)
    for name in ("capture", "prior-capture", "cache"):
        args.add_argument("--" + name, type=Path, required=True)
    args.add_argument("--start", type=date.fromisoformat, default=date(2018, 1, 1))
    args.add_argument("--end", type=date.fromisoformat, default=date(2026, 6, 30))
    args.add_argument("--interval", type=float, default=.32)
    args.add_argument("--workers", type=int, default=6)
    args.add_argument("--catalog-only", action="store_true", help="Keep original link and publication metadata")
    config = args.parse_args()
    if config.start > config.end or config.interval < .15 or config.workers < 1:
        args.error("invalid dates or request pace")
    capture = Capture(config.capture.resolve(), config.interval, config.prior_capture.resolve())
    existing = {path.stem for path in capture.texts.root.glob("originals/*/*.json")}
    shards = [(day, day) for day in days(config.start, config.end)]
    month_order = {m: i for i, m in enumerate((4, 8, 10, 3, 5, 9, 11, 2, 6, 7, 12, 1))}
    year_order = {y: i for i, y in enumerate(PRIORITY_YEARS)}
    for lo, hi in sorted(shards, key=lambda span: (month_order[span[0].month], span[0].day,
                                                    year_order.get(span[0].year, 99))):
        scope = exchange_scope(capture, config.exchange, lo, hi)
        if config.catalog_only:
            print(scope["scope_key"], scope["query_status"], scope["returned_count"], "catalog_only", flush=True)
            continue
        rows = sorted(scope["records"], key=lambda r: (
            not REPORT_TITLE.search(r["title"]), r["published_raw"], r["source_url"]))
        counts, new = acquire(capture, rows, config.cache, config.workers, existing)
        existing.update(new)
        print(scope["scope_key"], scope["query_status"], scope["returned_count"],
              {state: n for (_, state), n in counts.items()}, flush=True)
        source = config.exchange + "-disclosure"
        if (counts.get((source, "deferred_after_repeated_transport_failure")) or counts.get((source, "HTTP_429"))
                or counts.get((source, "publisher_javascript_gate"), 0) >= config.workers * 3):
            print(f"Attachment acquisition deferred for {source}; dated directory receipts retained", flush=True)
            break


if __name__ == "__main__":
    main()
