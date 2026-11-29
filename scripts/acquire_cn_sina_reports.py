"""Restore dated annual disclosures from Sina's public issuer archive."""

from __future__ import annotations

import argparse
import re
import unicodedata
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import date
from itertools import islice
from pathlib import Path
from threading import Event
from urllib.parse import parse_qs, urljoin, urlsplit

import requests
from bs4 import BeautifulSoup

from acquire_cn_text_gaps import prioritized
from kurumi.cn_disclosures import _failure, _session
from kurumi.cn_text_corpus import body_normalize, parsed_html
from kurumi.cn_text_sources import Capture, now, read_json, record_key, scope_row, sha, soup, write_json
from kurumi.cn_text_store import text_quality

SOURCE = "Sina-annual-reports"
HOST = "vip.stock.finance.sina.com.cn"
CATALOG = f"https://{HOST}/corp/view/vCB_BulletinGather.php"
DETAIL = "/corp/view/vCB_AllBulletinDetail.php"
ANNUAL = re.compile(r"(?<!\d)(20\d{2})年年度报告(?:全文)?(\([^)]{1,32}\))?$")
ARCHIVE_DATE = re.compile(r"/(20\d{2}-\d{2}-\d{2})/(\d+)\.pdf$", re.I)
COVER_CODE = re.compile(r"(?:公司|证券|股票)代码\s*[:：]\s*(\d{6})")
LAYOUT = "sina-annual-archive.v2"


def annual_identity(title):
    match = ANNUAL.search(re.sub(r"\s+", "", unicodedata.normalize("NFKC", title)))
    return (match[1], match[2] or "") if match else None


def catalogue_entries(root):
    for tr in root.select("tr"):
        links = tr.select("a[href]")
        if len(links) != 2:
            continue
        detail, pdf = [urlsplit(urljoin(CATALOG, a["href"])) for a in links]
        if (detail.hostname != HOST or detail.scheme != "https" or detail.path != DETAIL
                or pdf.hostname != "file.finance.sina.com.cn"):
            continue
        identifier = parse_qs(detail.query).get("id", [""])[0]
        dated = ARCHIVE_DATE.search(pdf.path)
        title = links[0].get_text(" ", strip=True)
        if not dated or dated[2] != identifier or dated[1] not in tr.get_text(" ", strip=True):
            continue
        yield (dated[1], annual_identity(title)), identifier, detail.geturl()


def archive_row(official, release_day, identifier, url, page):
    return dict(kind="announcement", provider=SOURCE, publisher=official.get("publisher"), title=official["title"],
                source_doc_id=identifier, source_url=url, symbol=official["symbol"], exchange=official["exchange"],
                published_raw=release_day,
                time_evidence="Sina dated original link and matching CNINFO listing: " + official["source_url"],
                index_ref=page["raw_ref"], index_hash=page["raw_hash"], retrieved_at=page["retrieved_at"])


def next_catalogue_page(root, symbol, current):
    for link in root.select("a[href]"):
        if link.get_text(strip=True) != "下一页":
            continue
        address = urlsplit(urljoin(CATALOG, link["href"]))
        params = parse_qs(address.query)
        page = params.get("page_index", [""])[0]
        if (address.hostname == HOST and address.scheme == "https" and address.path == urlsplit(CATALOG).path
                and params.get("stock_str") == [symbol] and params.get("ftype") == ["ndbg"]
                and page.isdecimal() and int(page) > current):
            return int(page)
    return None


def fetch_report(capture, row, stopped):
    path = capture.root / "bodies" / SOURCE / f"{record_key(row)}.json"
    if path.is_file():
        saved = read_json(path)
        if capture.reusable(saved, row["title"]):
            return "reused"
        if saved.get("layout") == LAYOUT and not capture.retry_failed and saved.get("failure_reason") in {
            "archive_stub", "archive_body_identity_or_structure_mismatch",
        }:
            return saved["failure_reason"]
    if stopped.is_set():
        return "deferred_rate_limit"
    url = row["source_url"]
    capture._pace(url)
    if stopped.is_set():
        return "deferred_rate_limit"
    receipt = dict(source=SOURCE, url=url, raw_ref=None, retrieved_at=now(), layout=LAYOUT)
    try:
        with _session().get(url, timeout=(8, 22)) as response:
            response.raise_for_status()
            if urlsplit(response.url).hostname != HOST or urlsplit(response.url).path != DETAIL:
                raise ValueError("archive_redirect")
            raw = response.content
            receipt.update(raw_hash=sha(raw), raw_bytes=len(raw), raw_media="html", response_url=response.url)
        contents = BeautifulSoup(raw, "html.parser").select_one("#content")
        text = contents.get_text(" ", strip=True) if contents else ""
        if not text or text == "公告内容详见附件":
            raise ValueError("archive_stub")
        cover = text[:1500]
        code = COVER_CODE.search(cover)
        year, _ = annual_identity(row["title"])
        if (not code or code[1] != row["symbol"] or not re.search(year + r"年(?:年)?度报告", re.sub(r"\s+", "", cover))
                or "财务报告" not in text or "财务报表" not in text):
            raise ValueError("archive_body_identity_or_structure_mismatch")
        if contents.find("table"):
            contents["id"] = "content_article"
            parsed = parsed_html(row, capture, receipt, payload=b'<meta charset="utf-8">' + contents.encode())
            state = parsed["parse_status"]
        elif plain := contents.find("pre"):
            body = body_normalize(plain.get_text())
            state = text_quality(body, row["title"])
            capture.texts.register_html(receipt["raw_hash"], body, state, LAYOUT, {}, raw_file_state="not_retained")
        else:
            raise ValueError("archive_body_identity_or_structure_mismatch")
        receipt.update(query_status="ok")
    except (requests.RequestException, ValueError) as exc:
        state = _failure(exc) if isinstance(exc, requests.RequestException) else str(exc)
        if state == "HTTP_429":
            stopped.set()
        receipt.update(query_status="failed", failure_reason=state)
    write_json(path, receipt)
    return state


def collect_issuer(capture, expected, stopped):
    if stopped.is_set():
        return
    sample = next(iter(expected.values()))
    symbol, exchange = sample["symbol"], sample["exchange"]
    key = f"annual-{exchange}-{symbol}"
    path = capture.scope(SOURCE, key)
    receipts, matches = [], defaultdict(dict)
    seen = set()
    reason = "cross_catalogue_matches_only"
    number = 1
    while number and not stopped.is_set():
        page = capture.fetch(SOURCE, CATALOG, params={"ftype": "ndbg", "page_index": number, "stock_str": symbol})
        receipts.append(page)
        if page["query_status"] != "ok":
            reason = page["failure_reason"]
            if page.get("failure_reason") == "HTTP_429":
                stopped.set()
            break
        root = soup(capture, page)
        records = list(catalogue_entries(root))
        identifiers = {identifier for _, identifier, _ in records}
        if not identifiers - seen:
            reason = "archive_empty_page" if not identifiers else "archive_repeated_page"
            break
        seen.update(identifiers)
        for identity, identifier, url in records:
            if identity in expected:
                matches[identity][identifier] = archive_row(expected[identity], identity[0], identifier, url, page)
        number = next_catalogue_page(root, symbol, number)
    rows = [next(iter(found.values())) for found in matches.values() if len(found) == 1]
    # The recorded scope is an exact matched subset of the unmodified source index.
    matched = Counter(fetch_report(capture, row, stopped) for row in rows)
    earlier = read_json(path)["records"] if path.is_file() else ()
    unique = {record_key(r): r for r in [*earlier, *rows]}
    dates = [k[0] for k in expected] + [r["published_raw"] for r in unique.values()]
    outcome = scope_row(SOURCE, "announcement", key, date.fromisoformat(min(dates)),
                        date.fromisoformat(max(dates)), "partial" if unique else "failed",
                        receipts, list(unique.values()), reason=reason)
    outcome.update(exchange=exchange, category="annual_mirror", symbol=symbol)
    write_json(path, outcome)
    print(key, len(expected), len(rows), dict(matched), flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("capture", "prior-capture"):
        parser.add_argument("--" + name, required=True, type=Path)
    parser.add_argument("--start", type=date.fromisoformat, default=date(2018, 1, 1))
    parser.add_argument("--end", type=date.fromisoformat, default=date(2026, 6, 30))
    parser.add_argument("--interval", type=float, default=.40)
    parser.add_argument("--workers", type=int, choices=range(1, 7), default=4)
    parser.add_argument("--retry-failed", action="store_true")
    args = parser.parse_args()
    if args.interval < .15 or args.start > args.end:
        parser.error("invalid dates or request pace")
    capture = Capture(args.capture.resolve(), args.interval, args.prior_capture.resolve(), retry_failed=args.retry_failed)
    candidates = defaultdict(lambda: defaultdict(dict))
    for _, day, row in prioritized(capture, args.start, args.end, kind="announcement", provider="CNINFO"):
        if row["exchange"] in {"SSE", "SZSE"} and (identity := annual_identity(row["title"])):
            candidates[row["exchange"], row["symbol"]][day, identity][row["source_doc_id"]] = row
    queues = [{key: next(iter(rows.values())) for key, rows in candidates[issuer].items() if len(rows) == 1}
              for issuer in sorted(candidates, key=lambda k: (k[0] != "SSE", -len(candidates[k]), k))]
    pending = iter(expected for expected in queues if expected)
    stopped = Event()
    print(f"Known annual gaps for {len(queues):,} issuers", flush=True)
    with ThreadPoolExecutor(max_workers=args.workers) as pool:
        while not stopped.is_set() and (batch := list(islice(pending, args.workers * 2))):
            for _ in pool.map(lambda expected: collect_issuer(capture, expected, stopped), batch):
                pass


if __name__ == "__main__":
    main()
