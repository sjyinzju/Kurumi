"""Restore dated periodic disclosures from Sina's public issuer archive."""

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
PERIODIC_SOURCE = "Sina-periodic-reports"
HOST = "vip.stock.finance.sina.com.cn"
CATALOG = f"https://{HOST}/corp/view/vCB_BulletinGather.php"
DETAIL = "/corp/view/vCB_AllBulletinDetail.php"
TERMS = {"ndbg": "年度", "zqbg": "(?:半年度|中期)",
         "yjdbg": "第?[一1]季度", "sjdbg": "第?[三3]季度"}
REPORTS = {category: re.compile(r"(?<!\d)(20\d{2})年" + term + r"报告(?:全文)?(\([^)]{1,32}\))?$")
           for category, term in TERMS.items()}
ARCHIVE_DATE = re.compile(r"/(20\d{2}-\d{2}-\d{2})/(\d+)\.pdf$", re.I)
COVER_CODE = re.compile(r"(?:公司|证券|股票)代码\s*[:：]\s*(\d{6})")
LAYOUT = "sina-annual-archive.v2"
PERIODIC_LAYOUT = "sina-periodic-archive.v1"


def report_identity(title, category):
    match = REPORTS[category].search(re.sub(r"\s+", "", unicodedata.normalize("NFKC", title)))
    return (match[1], match[2] or "") if match else None


def catalogue_entries(root, category):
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
        yield (dated[1], report_identity(title, category)), identifier, detail.geturl()


def archive_row(official, release_day, identifier, url, page, category):
    source = SOURCE if category == "ndbg" else PERIODIC_SOURCE
    return dict(kind="announcement", provider=source, publisher=official.get("publisher"), title=official["title"],
                source_doc_id=identifier, source_url=url, symbol=official["symbol"], exchange=official["exchange"],
                published_raw=release_day, report_category=category,
                time_evidence="Sina dated original link and matching CNINFO listing: " + official["source_url"],
                index_ref=page["raw_ref"], index_hash=page["raw_hash"], retrieved_at=page["retrieved_at"])


def next_catalogue_page(root, symbol, current, category):
    for link in root.select("a[href]"):
        if link.get_text(strip=True) != "下一页":
            continue
        address = urlsplit(urljoin(CATALOG, link["href"]))
        params = parse_qs(address.query)
        page = params.get("page_index", [""])[0]
        if (address.hostname == HOST and address.scheme == "https" and address.path == urlsplit(CATALOG).path
                and params.get("stock_str") == [symbol] and params.get("ftype") == [category]
                and page.isdecimal() and int(page) > current):
            return int(page)
    return None


def valid_periodic_body(row, text, category):
    cover = re.sub(r"\s+", "", unicodedata.normalize("NFKC", text[:3_000]))
    codes = COVER_CODE.findall(cover)
    if codes:
        identity = row["symbol"] in codes
    else:
        issuer = re.sub(r"\s+", "", unicodedata.normalize("NFKC", row.get("publisher") or ""))
        identity = bool(len(issuer) >= 3 and re.search(re.escape(issuer) + r"[\u3400-\u9fff]{0,18}股份有限公司", cover))
    year, _ = report_identity(row["title"], category)
    return (identity and bool(re.search(year + r"年" + TERMS[category] + r"报告", cover))
            and all(field in text for field in ("资产负债表", "利润表", "现金流量表")))


def fetch_report(capture, row, stopped):
    source = row["provider"]
    category = row.get("report_category", "ndbg")
    layout = LAYOUT if category == "ndbg" else PERIODIC_LAYOUT
    path = capture.root / "bodies" / source / f"{record_key(row)}.json"
    if path.is_file():
        saved = read_json(path)
        if capture.reusable(saved, row["title"]):
            return "reused"
        if saved.get("layout") == layout and not capture.retry_failed and saved.get("failure_reason") in {
            "archive_stub", "archive_body_identity_or_structure_mismatch",
        }:
            return saved["failure_reason"]
    if stopped.is_set():
        return "deferred_rate_limit"
    url = row["source_url"]
    capture._pace(url)
    if stopped.is_set():
        return "deferred_rate_limit"
    receipt = dict(source=source, url=url, raw_ref=None, retrieved_at=now(), layout=layout)
    try:
        with _session().get(url, timeout=(8, 22)) as response:
            response.raise_for_status()
            address = urlsplit(response.url)
            if (address.hostname != HOST or address.path != DETAIL
                    or parse_qs(address.query).get("id") != [row["source_doc_id"]]):
                raise ValueError("archive_redirect")
            raw = response.content
            receipt.update(raw_hash=sha(raw), raw_bytes=len(raw), raw_media="html", response_url=response.url)
        contents = BeautifulSoup(raw, "html.parser").select_one("#content")
        text = contents.get_text(" ", strip=True) if contents else ""
        if not text or text == "公告内容详见附件":
            raise ValueError("archive_stub")
        if category == "ndbg":
            cover = text[:1500]
            code = COVER_CODE.search(cover)
            year, _ = report_identity(row["title"], category)
            valid = bool(code and code[1] == row["symbol"]
                         and re.search(year + r"年(?:年)?度报告", re.sub(r"\s+", "", cover))
                         and "财务报告" in text and "财务报表" in text)
        else:
            valid = valid_periodic_body(row, text, category)
        if not valid:
            raise ValueError("archive_body_identity_or_structure_mismatch")
        if contents.find("table"):
            contents["id"] = "content_article"
            parsed = parsed_html(row, capture, receipt, payload=b'<meta charset="utf-8">' + contents.encode())
            state = parsed["parse_status"]
        elif plain := contents.find("pre"):
            body = body_normalize(plain.get_text())
            state = text_quality(body, row["title"])
            capture.texts.register_html(receipt["raw_hash"], body, state, layout, {}, raw_file_state="not_retained")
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


def collect_issuer(capture, expected, stopped, category="ndbg"):
    if stopped.is_set():
        return
    sample = next(iter(expected.values()))
    symbol, exchange = sample["symbol"], sample["exchange"]
    key = f"{'annual' if category == 'ndbg' else category}-{exchange}-{symbol}"
    source = SOURCE if category == "ndbg" else PERIODIC_SOURCE
    path = capture.scope(source, key)
    receipts, matches = [], defaultdict(dict)
    seen = set()
    reason = "cross_catalogue_matches_only"
    number = 1
    while number and not stopped.is_set():
        page = capture.fetch(source, CATALOG, params={"ftype": category, "page_index": number, "stock_str": symbol})
        receipts.append(page)
        if page["query_status"] != "ok":
            reason = page["failure_reason"]
            if page.get("failure_reason") == "HTTP_429":
                stopped.set()
            break
        root = soup(capture, page)
        records = list(catalogue_entries(root, category))
        identifiers = {identifier for _, identifier, _ in records}
        if not identifiers - seen:
            reason = "archive_empty_page" if not identifiers else "archive_repeated_page"
            break
        seen.update(identifiers)
        for identity, identifier, url in records:
            if identity in expected:
                matches[identity][identifier] = archive_row(expected[identity], identity[0], identifier, url, page, category)
        number = next_catalogue_page(root, symbol, number, category)
    rows = [next(iter(found.values())) for found in matches.values() if len(found) == 1]
    # The recorded scope is an exact matched subset of the unmodified source index.
    matched = Counter(fetch_report(capture, row, stopped) for row in rows)
    earlier = read_json(path)["records"] if path.is_file() else ()
    unique = {record_key(r): r for r in [*earlier, *rows]}
    dates = [k[0] for k in expected] + [r["published_raw"] for r in unique.values()]
    outcome = scope_row(source, "announcement", key, date.fromisoformat(min(dates)),
                        date.fromisoformat(max(dates)), "partial" if unique else "failed",
                        receipts, list(unique.values()), reason=reason)
    outcome.update(exchange=exchange, category="annual_mirror" if category == "ndbg" else category, symbol=symbol)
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
    parser.add_argument("--periods", nargs="+", choices=TERMS, default=("ndbg",))
    parser.add_argument("--symbol", action="append", default=[])
    parser.add_argument("--retry-failed", action="store_true")
    args = parser.parse_args()
    if args.interval < .15 or args.start > args.end:
        parser.error("invalid dates or request pace")
    capture = Capture(args.capture.resolve(), args.interval, args.prior_capture.resolve(), retry_failed=args.retry_failed)
    candidates = defaultdict(lambda: defaultdict(dict))
    for _, day, row in prioritized(capture, args.start, args.end, kind="announcement", provider="CNINFO"):
        if row["exchange"] not in {"SSE", "SZSE"} or args.symbol and row["symbol"] not in args.symbol:
            continue
        for category in args.periods:
            if identity := report_identity(row["title"], category):
                candidates[row["exchange"], row["symbol"], category][day, identity][row["source_doc_id"]] = row
    queues = [(issuer[2], {key: next(iter(rows.values())) for key, rows in candidates[issuer].items() if len(rows) == 1})
              for issuer in sorted(candidates, key=lambda k: (k[0] != "SSE", -len(candidates[k]), k))]
    pending = iter((category, expected) for category, expected in queues if expected)
    stopped = Event()
    print(f"Known periodic gaps in {len(queues):,} issuer-period queues", flush=True)
    with ThreadPoolExecutor(max_workers=args.workers) as pool:
        while not stopped.is_set() and (batch := list(islice(pending, args.workers * 2))):
            for _ in pool.map(lambda item: collect_issuer(capture, item[1], stopped, item[0]), batch):
                pass


if __name__ == "__main__":
    main()
