"""Collect issuer-specific decisions and inquiry letters from the SSE public archive."""

from __future__ import annotations

import argparse
import json
import re
import threading
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime
from hashlib import sha256
from itertools import chain, count
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlsplit

import requests
from bs4 import BeautifulSoup

from acquire_cn_text_gaps import PRIORITY_YEARS, SSE_REGULATORY as SOURCE
from kurumi.cn_disclosures import _failure, _session
from kurumi.cn_text_corpus import article_title, article_title_key, parsed_html
from kurumi.cn_text_sources import Capture, now, read_json, record_key, scope_row, write_json


SITE = "https://www.sse.com.cn"
DIRECTORY = "/disclosure/credibility/supervision/"
QUERY = "https://query.sse.com.cn/commonSoaQuery.do"
CHANNELS = {"inquiries": "10743,10744,10012", "measures": "10007,10008,10009,10010"}
DATE_FILTERS = {"inquiries": {"extGGDL": ""}, "measures": {"extWTFL": "", "extTeacher": ""}}
HTML_IDENTITY = "sse-title-and-date.v1"
WRAPPED_PDF = re.compile(
    rb"(?P<legacy>\xe2\x80\x93)?(?P<boundary>-{9,35}[A-Za-z0-9]{12,48})\r\n"
    rb"Content-Disposition:[ \t]*form-data;[^\r\n]*\.pdf\"[^\r\n]*\r\n"
    rb"Content-Type:[ \t]*(?:multipart/form-data|application/(?:octet-stream|pdf))\r\n\r\n(?=%PDF-)",
    re.IGNORECASE,
)
TRANSPORT_ERRORS = {"HTTP_401", "HTTP_403", "HTTP_502", "HTTP_503", "HTTP_504", "ConnectTimeout",
                    "ConnectionError", "ReadTimeout", "ProxyError", "SSLError", "ChunkedEncodingError"}


def publisher_record(item, group, minimum, maximum, receipt):
    identifier = item.get("docId") or ""
    title = (item.get("docTitle") or "").strip()
    symbol = item.get("stockcode") or ""
    native_code = item.get("extSECURITY_CODE") or symbol
    channel = item.get("channelId")
    if (not identifier or not title or not re.fullmatch(r"\d{6}", symbol) or native_code != symbol
            or channel not in CHANNELS[group].split(",") or not identifier.endswith(f"_28_{channel}")):
        return None
    try:
        opened = datetime.fromisoformat(item.get("createTime") or "").date()
        revised = datetime.fromisoformat(item.get("cmsOpDate") or "").date()
    except ValueError:
        return None
    if not minimum <= opened <= maximum:
        return None
    address = item.get("docURL") or ""
    url = "https://" + address if address.startswith("www.sse.com.cn/") else address
    path = urlsplit(url)
    expected = rf"{DIRECTORY}{group}/[a-z]+/c/(?:\d+/files/[a-f\d]+\.(?:pdf|docx?)|c_(\d{{8}})_\d+\.shtml)"
    match = re.fullmatch(expected, path.path, re.IGNORECASE)
    if path.scheme != "https" or path.netloc != "www.sse.com.cn" or path.query or path.fragment or not match:
        return None
    try:
        archived = datetime.strptime(match[1], "%Y%m%d").date() if match[1] else opened
    except ValueError:
        return None
    # The application labels createTime as the letter or decision date. The same edition may appear later.
    published = max(opened, revised, archived).isoformat()
    return dict(kind="announcement", provider=SOURCE, publisher="上海证券交易所", exchange="SSE", symbol=symbol,
                source_doc_id=identifier, source_url=url, title=title, published_raw=published,
                provider_time=item["createTime"],
                time_evidence="SSE public archive, no earlier than the dated record, CMS update and dated HTML URL",
                index_ref=receipt["raw_ref"], index_hash=receipt["raw_hash"], retrieved_at=receipt["retrieved_at"])


def publisher_scope(capture, group, start, end):
    key = f"public-catalog-{group}-{start}-{end}"
    path = capture.scope(SOURCE, key)
    if path.is_file() and (previous := read_json(path))["pagination_complete"]:
        return previous
    receipts, records, seen = [], [], set()
    total = None
    for page in count(1):
        params = {"isPagination": "true", "pageHelp.pageSize": 25, "pageHelp.pageNo": page,
                  "pageHelp.beginPage": page, "pageHelp.endPage": page, "pageHelp.cacheSize": 1,
                  "sqlId": "BS_KCB_GGLL_NEW", "siteId": 28, "channelId": CHANNELS[group],
                  "createTime": f"{start} 00:00:00", "createTimeEnd": f"{end} 23:59:59",
                  "order": "createTime|desc,stockcode|asc", "stockcode": "", "type": ""} | DATE_FILTERS[group]
        receipt = capture.fetch(SOURCE, QUERY, "json", params=params, referer=f"{SITE}{DIRECTORY}{group}/")
        receipts.append(receipt)
        if receipt["query_status"] != "ok":
            reason = receipt.get("failure_reason", "directory_failed")
            break
        payload = json.loads(capture.read(receipt))
        info = payload.get("pageHelp") or {}
        rows = payload.get("result") or []
        current_total = info.get("total")
        if (payload.get("actionErrors") or payload.get("fieldErrors") or not isinstance(rows, list)
                or type(current_total) is not int or current_total < 0 or info.get("pageNo") != page):
            reason = "unexpected_public_directory_schema"
            break
        if total is not None and total != current_total:
            reason = "changing_pagination_total"
            break
        total = current_total
        before = len(seen)
        for item in rows:
            identifier = item.get("docId") if isinstance(item, dict) else None
            if not identifier or identifier in seen:
                continue
            seen.add(identifier)
            if row := publisher_record(item, group, start, end, receipt):
                records.append(row)
        if len(seen) == total:
            reason = None
            break
        if len(seen) <= before or len(seen) > total:
            reason = "pagination_reset_or_count_mismatch"
            break
    status = ("ok" if records else "empty") if reason is None else ("partial" if records else "failed")
    scope = scope_row(SOURCE, "announcement", key, start, end, status, receipts, records,
                      complete=reason is None, reason=reason)
    scope.update(observed_distinct=len(seen), provider_total=total)
    write_json(path, scope)
    return scope


def unwrap_pdf(first, chunks, header):
    boundary = header["boundary"]
    closing = b"?" + boundary + b"?" if header["legacy"] else boundary + b"--"
    pending = first[header.end():]
    for chunk in chunks:
        if len(pending) > 1024:
            yield pending[:-1024]
            pending = pending[-1024:]
        pending += chunk
    end = re.search(rb"%%EOF[ \t]*\r?\n(?P<separator>[\r\n]*)" + re.escape(closing) + rb"\r?\n\Z", pending)
    if not end:
        raise ValueError("invalid_wrapped_pdf_boundary")
    yield pending[:end.start("separator")]


def receive_pdf(capture, response):
    downloaded = sha256()
    received_bytes = 0

    def transport_chunks():
        nonlocal received_bytes
        for chunk in response.iter_content(chunk_size=1024 * 1024):
            downloaded.update(chunk)
            received_bytes += len(chunk)
            yield chunk

    chunks = iter(transport_chunks())
    first = next(chunks, b"")
    header = WRAPPED_PDF.match(first)
    pdf = unwrap_pdf(first, chunks, header) if header else chain((first,), chunks)
    result = capture.pdf_response(SimpleNamespace(iter_content=lambda chunk_size: pdf))
    if header:
        result.update(transport_sha256=downloaded.hexdigest(), transport_bytes=received_bytes,
                      transport_wrapper="SSE public archive multipart export")
    return result


def receive_html(capture, row, receipt, data):
    page = BeautifulSoup(data, "html.parser")
    stamp = page.select_one(".article_opt")
    heading = stamp.find_previous_sibling("h2") if stamp else None
    body = page.select_one(".allZoom")
    headline = heading.get_text(" ", strip=True) if heading else ""
    if (not article_title(headline) or article_title_key(headline) != article_title_key(row["title"])
            or not (day := re.search(r"20\d{2}-\d{2}-\d{2}", stamp.get_text(" ", strip=True)))
            or day[0] > row["published_raw"]):
        raise ValueError("archive_html_identity_or_date_mismatch")
    if not body or not body.get_text(" ", strip=True):
        raise ValueError("archive_html_without_full_text")
    body["id"] = "content_article"
    receipt.update(raw_hash=sha256(data).hexdigest(), raw_bytes=len(data), raw_media="html")
    return parsed_html(row, capture, receipt, payload=b'<meta charset="utf-8">' + body.encode())["parse_status"]


def acquire_record(capture, row, stopped):
    url = row["source_url"]
    suffix = Path(urlsplit(url).path).suffix.lower()
    if suffix in {".doc", ".docx"}:
        return "office_directory_export_unverified", False
    path = capture.root / "bodies" / SOURCE / f"{record_key(row)}.json"
    prior = read_json(path) if path.is_file() else None
    verified_identity = prior and (suffix == ".pdf" or prior.get("article_identity") == HTML_IDENTITY)
    if verified_identity and capture.reusable(prior, row["title"]):
        if original := capture.texts.original(prior["raw_hash"]):
            return original["parse_status"], False
    if verified_identity and not capture.retry_failed and prior.get("failure_reason") in {
        "archive_html_without_full_text", "archive_html_identity_or_date_mismatch", "invalid_wrapped_pdf_boundary",
    }:
        return prior["failure_reason"], False
    if stopped.is_set():
        return "deferred_transport", False
    capture._pace(url)
    if stopped.is_set():
        return "deferred_transport", False
    receipt = dict(source=SOURCE, url=url, raw_ref=None, retrieved_at=now())
    try:
        with _session().get(url, stream=suffix == ".pdf", timeout=(8, 22)) as response:
            response.raise_for_status()
            if response.url != url:
                raise ValueError("unexpected_archive_redirect")
            receipt["response_url"] = response.url
            if suffix == ".pdf":
                receipt.update(receive_pdf(capture, response))
                state = receipt["parse_status"]
            else:
                receipt["article_identity"] = HTML_IDENTITY
                state = receive_html(capture, row, receipt, response.content)
        receipt.update(query_status="ok", parse_status=state)
    except (requests.RequestException, ValueError) as exc:
        state = _failure(exc) if isinstance(exc, requests.RequestException) else str(exc)
        if state == "HTTP_429":
            stopped.set()
        receipt.update(query_status="failed", failure_reason=state)
    write_json(path, receipt)
    return state, True


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--capture", required=True, type=Path)
    parser.add_argument("--prior-capture", type=Path)
    parser.add_argument("--start", type=date.fromisoformat, default=date(2015, 1, 1))
    parser.add_argument("--end", type=date.fromisoformat, default=date(2026, 6, 30))
    parser.add_argument("--interval", type=float, default=.62)
    parser.add_argument("--workers", type=int, default=3)
    parser.add_argument("--catalog-only", action="store_true")
    parser.add_argument("--retry-failed", action="store_true")
    args = parser.parse_args()
    if args.start > args.end or args.interval < .15 or args.workers < 1:
        parser.error("invalid dates or request pace")
    capture = Capture(args.capture.resolve(), args.interval, args.prior_capture, retry_failed=args.retry_failed)
    stopped = threading.Event()
    years = range(args.start.year, args.end.year + 1)
    year_priority = {value: index for index, value in enumerate(PRIORITY_YEARS)}
    with ThreadPoolExecutor(max_workers=args.workers) as pool:
        for year in sorted(years, key=lambda y: year_priority.get(y, 99)):
            start, end = max(args.start, date(year, 1, 1)), min(args.end, date(year, 12, 31))
            for group in CHANNELS:
                scope = publisher_scope(capture, group, start, end)
                counts = Counter()
                consecutive = 0
                if not args.catalog_only:
                    rows = (row for row in scope["records"] if date.fromisoformat(row["published_raw"]) <= args.end)
                    results = pool.map(lambda row: acquire_record(capture, row, stopped), rows)
                    for processed, (state, fresh) in enumerate(results, 1):
                        counts[state] += 1
                        if fresh:
                            consecutive = consecutive + 1 if state in TRANSPORT_ERRORS else 0
                        if consecutive >= args.workers * 3:
                            stopped.set()
                        if processed % 120 == 0:
                            print(scope["scope_key"], processed, dict(counts), flush=True)
                print(scope["scope_key"], scope["query_status"], scope["observed_distinct"],
                      scope["returned_count"], dict(counts), flush=True)
                if stopped.is_set() or scope["failure_reason"] in {"HTTP_401", "HTTP_403", "HTTP_429"}:
                    return


if __name__ == "__main__":
    main()
