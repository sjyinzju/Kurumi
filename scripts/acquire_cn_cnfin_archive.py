"""Capture dated public stock-market and industry articles from the CNFIN sitemap."""

from __future__ import annotations

import argparse
import re
from calendar import monthrange
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import date
from pathlib import Path
from threading import Event
from urllib.parse import urlsplit
from xml.etree import ElementTree

import requests

from kurumi.cn_disclosures import _failure, _session
from kurumi.cn_text_sources import (
    CNFIN_ARTICLE,
    CNFIN_SOURCE,
    Capture,
    body_receipt,
    now,
    read_json,
    scope_row,
    sha,
    write_json,
)

HOST = "www.cnfin.com"
BASE = f"https://{HOST}"
INDEX = f"{BASE}/sitemap/xml/sitemap-index.xml"
PARTITION = re.compile(r"/sitemap/xml/sitemap-(\d{4}-\d{2})\.xml")
NAMESPACE = "{http://www.sitemaps.org/schemas/sitemap/0.9}"
SECTIONS = {"gs-lb": "股市", "cy-lb": "产业"}


def sitemap_entries(payload, root_name, entry_name):
    root = ElementTree.fromstring(payload)
    if root.tag != NAMESPACE + root_name:
        raise ValueError("unexpected_sitemap_root")
    for entry in root.findall(NAMESPACE + entry_name):
        url = entry.findtext(NAMESPACE + "loc", "").strip()
        if url:
            yield url, entry.findtext(NAMESPACE + "lastmod", "").strip()


def fetch_xml(capture, url):
    capture._pace(url)
    with _session().get(url, allow_redirects=False, timeout=(8, 25)) as response:
        response.raise_for_status()
        if response.is_redirect or response.url != url:
            raise ValueError("unexpected_sitemap_redirect")
        raw = response.content
    return raw, dict(source=CNFIN_SOURCE, url=url, retrieved_at=now(), query_status="ok",
                     raw_hash=sha(raw), raw_bytes=len(raw), raw_ref=None)


def parse_month(payload, month, receipt):
    records = {}
    for url, modified in sitemap_entries(payload, "urlset", "url"):
        address = urlsplit(url)
        match = CNFIN_ARTICLE.fullmatch(address.path)
        if address.netloc != HOST or address.scheme not in ("http", "https") or address.query or not match:
            continue
        section, digits, native = match.groups()
        if section not in SECTIONS:
            continue
        day = date(int(digits[:4]), int(digits[4:6]), int(digits[6:]))
        if day.strftime("%Y-%m") != month:
            raise ValueError("out_of_month_article")
        article_url = BASE + address.path
        row = dict(kind="news", provider=CNFIN_SOURCE, publisher="新华财经",
                   source_doc_id=native, source_url=article_url, title="", section=SECTIONS[section],
                   published_raw=day.isoformat(), provider_time=modified or None,
                   time_evidence="dated CNFIN publisher sitemap", index_ref=None, index_hash=receipt["raw_hash"],
                   retrieved_at=receipt["retrieved_at"])
        if article_url in records and row != records[article_url]:
            raise ValueError("conflicting_sitemap_article")
        records[article_url] = row
    if not records:
        raise ValueError("missing_stock_and_industry_entries")
    return list(records.values())


def month_scope(capture, month, url, index_receipt):
    key = f"publisher-sitemap-{month}"
    output = capture.scope(CNFIN_SOURCE, key)
    if output.is_file() and (saved := read_json(output))["pagination_complete"]:
        return saved
    start = date.fromisoformat(month + "-01")
    end = start.replace(day=monthrange(start.year, start.month)[1])
    receipts = [index_receipt]
    try:
        payload, receipt = fetch_xml(capture, url)
        receipts.append(receipt)
        records = parse_month(payload, month, receipt)
        result = scope_row(CNFIN_SOURCE, "news", key, start, end, "ok", receipts, records, complete=True)
    except (requests.RequestException, ValueError, ElementTree.ParseError) as error:
        reason = _failure(error) if isinstance(error, requests.RequestException) else str(error)
        result = scope_row(CNFIN_SOURCE, "news", key, start, end, "failed", receipts, [], reason=reason)
    write_json(output, result)
    return result


def capture_month(capture, scope, start, end, workers, stopped):
    rows = sorted((r for r in scope["records"] if start.isoformat() <= r["published_raw"] <= end.isoformat()),
                  key=lambda r: (r["section"] == "股市", r["published_raw"]), reverse=True)
    counts = Counter()

    def article(row):
        if stopped.is_set():
            return "deferred"
        receipt = body_receipt(capture, row, CNFIN_SOURCE)
        if receipt["query_status"] != "ok":
            return receipt["failure_reason"]
        original = capture.texts.original(receipt["raw_hash"])
        return original["parse_status"] if original else "missing_original_receipt"

    failed = 0
    with ThreadPoolExecutor(max_workers=workers) as pool:
        for number, state in enumerate(pool.map(article, rows), start=1):
            counts[state] += 1
            failed = failed + 1 if state in {"HTTP_401", "HTTP_403", "HTTP_502", "timeout", "network_error"} else 0
            if state == "HTTP_429" or failed >= 12:
                stopped.set()
            if number % 120 == 0 and not stopped.is_set():
                print(scope["scope_key"], number, len(rows), dict(counts), flush=True)
    print(scope["scope_key"], len(rows), dict(counts), flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--capture", required=True, type=Path)
    parser.add_argument("--prior-capture", type=Path)
    parser.add_argument("--start", type=date.fromisoformat, default=date.min)
    parser.add_argument("--end", type=date.fromisoformat, default=date.max)
    parser.add_argument("--workers", type=int, choices=range(1, 9), default=4)
    parser.add_argument("--interval", type=float, default=.50)
    parser.add_argument("--skip-bodies", action="store_true")
    args = parser.parse_args()
    if args.start > args.end or args.interval < .15:
        parser.error("use a valid interval and nonempty date range")
    capture = Capture(args.capture.resolve(), args.interval, args.prior_capture)
    raw, witness = fetch_xml(capture, INDEX)
    months = {}
    for url, _ in sitemap_entries(raw, "sitemapindex", "sitemap"):
        address = urlsplit(url)
        match = PARTITION.fullmatch(address.path)
        if address.netloc == HOST and address.scheme == "https" and not address.query and match:
            months[match[1]] = url
    if not months:
        raise ValueError("publisher sitemap has no monthly partitions")
    selected = [month for month in sorted(months, reverse=True)
                if args.start.isoformat()[:7] <= month <= args.end.isoformat()[:7]]
    print("Publisher sitemap", min(months), max(months), len(months), "selected", len(selected), witness["raw_hash"],
          flush=True)
    scopes = []
    for month in selected:
        scope = month_scope(capture, month, months[month], witness)
        print(scope["scope_key"], scope["query_status"], scope["returned_count"], scope["failure_reason"], flush=True)
        if scope["failure_reason"] in {"HTTP_401", "HTTP_403", "HTTP_429"}:
            break
        scopes.append(scope)
    if not args.skip_bodies:
        stopped = Event()
        for scope in scopes:
            if stopped.is_set():
                break
            capture_month(capture, scope, args.start, args.end, args.workers, stopped)


if __name__ == "__main__":
    main()
