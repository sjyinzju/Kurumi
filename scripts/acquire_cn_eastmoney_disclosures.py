"""Recover missing issuer originals from the public Eastmoney announcement mirror."""

from __future__ import annotations

import argparse
import html
import json
import re
import unicodedata
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import date
from itertools import count
from pathlib import Path
from threading import Event
from urllib.parse import urlencode, urlsplit

import requests

from acquire_cn_text_gaps import HIGH_VALUE, PRIORITY_YEARS, REPORT_TITLE, prioritized
from kurumi.cn_disclosures import _failure, _session
from kurumi.cn_text_corpus import body_normalize, document_class
from kurumi.cn_text_sources import Capture, now, read_json, record_key, scope_row, sha, write_json
from kurumi.cn_text_store import text_quality


SOURCE = "Eastmoney-disclosures"
CATALOGUE = "https://np-anotice-stock.eastmoney.com/api/security/ann"
BODY = "https://np-cnotice-stock.eastmoney.com/api/content/ann"
REFERER = "https://data.eastmoney.com/"
ARCHIVE_ID = re.compile(r"AN\d{14,24}\Z")
EXCHANGES = {"SHA": "SSE", "SZA": "SZSE", "BJA": "BSE"}
LAYOUT = "eastmoney-paginated-disclosure.v1"
DEFER_RESPONSES = {429, 567}
DEFER_REASONS = {f"HTTP_{status}" for status in DEFER_RESPONSES}


def title_key(title, symbol, publisher):
    title = re.sub(r"\s+", "", unicodedata.normalize("NFKC", html.unescape(title or "")))
    title = title.removeprefix(symbol + ":")
    issuer = re.sub(r"\s+", "", unicodedata.normalize("NFKC", publisher or ""))
    if issuer and (title.startswith(issuer + ":") or re.match(re.escape(issuer) + r"20\d{2}年", title)):
        title = title.removeprefix(issuer).lstrip(":")
    return title


def directory_record(item, day, index_receipt, expected):
    key = item.get("art_code", "")
    codes = item.get("codes") or ()
    stamp = item.get("notice_date") or ""
    if not ARCHIVE_ID.fullmatch(key) or len(codes) != 1 or stamp[:10] != day.isoformat():
        return None
    label = codes[0]
    exchange = EXCHANGES.get((label.get("ann_type") or "").split(",")[-1])
    symbol = label.get("stock_code") or ""
    name = label.get("short_name")
    matches = expected.get((exchange, symbol, title_key(item.get("title_ch"), symbol, name)), {})
    if len(matches) != 1:
        return None
    official = next(iter(matches.values()))
    params = {"art_code": key, "client_source": "web", "page_index": 1}
    return dict(provider=SOURCE, kind="announcement", publisher=official.get("publisher"), title=official["title"],
                exchange=exchange, symbol=symbol, source_doc_id=key, source_url=f"{BODY}?{urlencode(params)}",
                published_raw=day.isoformat(), provider_time=stamp,
                time_evidence="Dated mirror and matching CNINFO original: " + official["source_url"],
                index_ref=index_receipt["raw_ref"], index_hash=index_receipt["raw_hash"],
                retrieved_at=index_receipt["retrieved_at"])


def directory(capture, day, expected, stopped):
    params = dict(sr=-1, st="notice_date", page_size=100, ann_type="A,BJA", client_source="web",
                  f_node=0, s_node=0, stock_list="", begin_time=str(day), end_time=str(day))
    receipts, seen, matches = [], set(), defaultdict(dict)
    total = None
    complete = False
    reason = "cross_catalogue_matches_only"
    for page in count(1):
        if stopped.is_set():
            reason = "deferred_rate_limit"
            break
        receipt = capture.fetch(SOURCE, CATALOGUE, "json", params=params | {"page_index": page}, referer=REFERER)
        receipts.append(receipt)
        if receipt["query_status"] != "ok":
            reason = receipt["failure_reason"]
            if reason in DEFER_REASONS:
                stopped.set()
            break
        payload = (json.loads(capture.read(receipt)).get("data") or {})
        size, items = payload.get("total_hits"), payload.get("list")
        if type(size) is not int or size < 0 or not (isinstance(items, list) or size == 0 and items is None):
            reason = "unexpected_catalogue_schema"
            break
        if total is not None and size != total:
            reason = "changing_catalogue_total"
            break
        total = size
        old = len(seen)
        for item in items or ():
            if not (key := item.get("art_code")):
                continue
            seen.add(key)
            if row := directory_record(item, day, receipt, expected):
                matches[row["time_evidence"]][key] = row
        if len(seen) == total:
            complete = True
            break
        if old == len(seen) or len(seen) > total:
            reason = "catalogue_repeat_or_count_mismatch"
            break
    rows = [next(iter(unique.values())) for unique in matches.values() if len(unique) == 1]
    return rows, receipts, total, len(seen), complete, reason


def body_page(payload, row, count_expected):
    fields = payload.get("data") or {}
    if fields.get("is_ai_summary") not in (None, False, 0, "0"):
        raise ValueError("mirror_summary_not_original")
    stamp = fields.get("notice_date") or ""
    expected_title = title_key(row["title"], row["symbol"], row.get("publisher"))
    observed_title = title_key(fields.get("notice_title"), row["symbol"], row.get("publisher"))
    size = fields.get("page_size")
    body = fields.get("notice_content")
    if (fields.get("art_code") != row["source_doc_id"] or stamp[:10] != row["published_raw"]
            or not any(security.get("stock") == row["symbol"] for security in fields.get("security") or ())
            or observed_title != expected_title
            or type(size) is not int or size < 1 or (count_expected and size != count_expected)
            or not isinstance(body, str) or not body.strip()):
        raise ValueError("mirror_page_identity_or_structure_mismatch")
    return size, body


def fetch_body(capture, row, stopped):
    target = capture.root / "bodies" / SOURCE / (record_key(row) + ".json")
    if target.is_file():
        saved = read_json(target)
        if capture.reusable(saved, row["title"]):
            return "reused"
        if saved.get("layout") == LAYOUT and not capture.retry_failed and saved.get("failure_reason") in {
            "mirror_page_identity_or_structure_mismatch", "mirror_repeated_text_page",
            "mirror_financial_section_missing", "mirror_response_redirect", "mirror_summary_not_original",
        }:
            return saved["failure_reason"]
    receipt = dict(source=SOURCE, url=row["source_url"], raw_ref=None, retrieved_at=now(), layout=LAYOUT)
    texts, page_hashes, distinct = [], [], set()
    expected = None
    try:
        for page in count(1):
            if stopped.is_set():
                return "deferred_rate_limit"
            capture._pace(BODY)
            params = {"art_code": row["source_doc_id"], "client_source": "web", "page_index": page}
            with _session().get(BODY, params=params, headers={"Referer": REFERER}, timeout=(8, 22)) as reply:
                reply.raise_for_status()
                address = urlsplit(reply.url)
                if (address.scheme, address.hostname, address.path) != ("https", urlsplit(BODY).hostname, "/api/content/ann"):
                    raise ValueError("mirror_response_redirect")
                expected, text = body_page(reply.json(), row, expected)
                page_hashes.append(sha(reply.content))
            fingerprint = sha(text.encode())
            if fingerprint in distinct:
                raise ValueError("mirror_repeated_text_page")
            distinct.add(fingerprint)
            texts.append(text)
            if page == expected:
                break
        body = body_normalize("".join(texts))
        if document_class(row) == "periodic" and not re.search(r"财务报[告表]|合并资产负债表", body):
            raise ValueError("mirror_financial_section_missing")
        digest = sha(bytes.fromhex("".join(page_hashes)))
        status = text_quality(body, row["title"])
        capture.texts.register_html(digest, body, status, LAYOUT, {"ordered_source_page_hashes": page_hashes},
                                    raw_file_state="not_retained", raw_media="paginated_json")
        receipt.update(query_status="ok", raw_hash=digest, raw_media="paginated_json", page_hashes=page_hashes)
    except (ValueError, requests.RequestException) as error:
        status = _failure(error) if isinstance(error, requests.RequestException) else str(error)
        if isinstance(error, requests.HTTPError) and error.response.status_code in DEFER_RESPONSES:
            stopped.set()
        receipt.update(query_status="failed", failure_reason=status, verified_pages=len(page_hashes),
                       page_hashes=page_hashes)
    write_json(target, receipt)
    return status


def collect_day(capture, day, expected, stopped, workers):
    path = capture.scope(SOURCE, f"dated-matches-{day}")
    prior = read_json(path) if path.is_file() else {}
    expected_hash = sha(json.dumps(sorted((key, sorted(rows)) for key, rows in expected.items()),
                                   ensure_ascii=False).encode())
    if prior.get("catalogue_pages_complete") and prior.get("expected_manifest") == expected_hash:
        index = prior
    else:
        records, receipts, total, observed, complete, reason = directory(capture, day, expected, stopped)
        combined = {record_key(r): r for r in [*prior.get("records", ()), *records]}
        index = scope_row(SOURCE, "announcement", f"dated-matches-{day}", day, day,
                          "partial" if combined else "empty" if complete else "failed",
                          receipts, list(combined.values()), reason=reason)
        index.update(category="independently_matched_mirror", catalogue_pages_complete=complete,
                     provider_total=total, observed_distinct=observed, expected_manifest=expected_hash)
        write_json(path, index)
    rows = sorted(index["records"], key=lambda row: (not bool(HIGH_VALUE.search(row["title"])),
                  not bool(REPORT_TITLE.search(row["title"])), row["title"]))
    with ThreadPoolExecutor(max_workers=workers) as pool:
        outcomes = Counter(pool.map(lambda row: fetch_body(capture, row, stopped), rows))
    print(day, index["provider_total"], len(rows), dict(outcomes), flush=True)
    return index["failure_reason"]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("capture", "prior-capture"):
        parser.add_argument("--" + name, required=True, type=Path)
    parser.add_argument("--start", type=date.fromisoformat, default=date(2015, 1, 1))
    parser.add_argument("--end", type=date.fromisoformat, default=date(2026, 6, 30))
    parser.add_argument("--interval", type=float, default=.48)
    parser.add_argument("--workers", type=int, choices=range(1, 7), default=4)
    parser.add_argument("--retry-failed", action="store_true")
    args = parser.parse_args()
    if args.interval < .25 or args.start > args.end:
        parser.error("invalid date range or mirror request pace")
    capture = Capture(args.capture.resolve(), args.interval, args.prior_capture.resolve(), retry_failed=args.retry_failed)
    expected = defaultdict(lambda: defaultdict(dict))
    for _, day, row in prioritized(capture, args.start, args.end, kind="announcement", provider="CNINFO"):
        symbol = row.get("symbol") or ""
        identity = (row.get("exchange"), symbol, title_key(row["title"], symbol, row.get("publisher")))
        if identity[0] in EXCHANGES.values() and symbol and identity[-1]:
            expected[date.fromisoformat(day)][identity][row["source_url"]] = row
    print(f"Known announcement gaps on {len(expected):,} dates", flush=True)
    yearly = {year: rank for rank, year in enumerate(PRIORITY_YEARS)}
    stopped = Event()
    directory_failures = 0
    for day in sorted(expected, key=lambda d: (d.month, d.day, yearly.get(d.year, 99))):
        reason = collect_day(capture, day, expected[day], stopped, args.workers)
        if stopped.is_set():
            break
        directory_failures = directory_failures + 1 if reason in {
            "ProxyError", "ConnectTimeout", "ConnectionError", "ReadTimeout", "HTTP_403", "HTTP_502", "HTTP_503",
        } else 0
        if directory_failures >= 4:
            print("Deferred remaining dates after repeated current transport failures", flush=True)
            break


if __name__ == "__main__":
    main()
