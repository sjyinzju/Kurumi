"""Read official dated NBS news releases with industrial sector evidence."""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime
from pathlib import Path
from urllib.parse import urljoin, urlsplit

import requests
from bs4 import BeautifulSoup

ROOT = "https://www.stats.gov.cn/sj/zxfb/"
ARTICLE = re.compile(r"^/sj/zxfb/\d{6}/t\d+_\d+\.html$")
DAY = re.compile(r"20\d{2}-\d{2}-\d{2}")
CLOCK = re.compile(r"(20\d{2})[./年-](\d{1,2})[./月-](\d{1,2})(?:日)?\s+(\d{1,2}):(\d{2})(?::(\d{2}))?")
TITLE = re.compile(r"规模以上工业增加值|规模以上工业企业.*(?:利润|效益)|房地产开发.*(?:销售|投资)")
PRODUCER_PRICE_TITLE = re.compile(r"工业生产者(?:出厂)?价格(?:同比|环比|变动|下降|上涨|增长|持平)")
REPORT_ID = re.compile(r"_(\d+)\.html$")
MIN_DAY = date(2015, 1, 1)
MAX_DAY = date(2026, 6, 30)
HEADERS = {"User-Agent": "Mozilla/5.0", "Accept-Language": "zh-CN"}


def content(url):
    if urlsplit(url).hostname != "www.stats.gov.cn":
        raise ValueError("Not a national statistics release URL")
    for attempt in range(2):
        try:
            response = requests.get(url, headers=HEADERS, timeout=20)
            response.raise_for_status()
            if urlsplit(response.url).hostname != "www.stats.gov.cn":
                raise ValueError("Redirect left the original publisher")
            return response.content
        except (requests.ConnectionError, requests.Timeout, requests.HTTPError) as err:
            if attempt or isinstance(err, requests.HTTPError) and err.response.status_code < 500:
                raise
            time.sleep(1)
    raise AssertionError("Unexpected request state")


def index_rows(name, title_pattern):
    url = urljoin(ROOT, name + ".html")
    try:
        raw = content(url)
    except requests.HTTPError as err:
        if err.response.status_code == 404:
            return {"name": name, "url": url, "status": "archive_end", "rows": [], "listing_dates": []}
        raise
    soup = BeautifulSoup(raw, "html.parser")
    rows, dates = {}, set()
    for a in soup.select("a[href]"):
        ul = urljoin(url, a["href"])
        parsed = urlsplit(ul)
        if parsed.hostname != "www.stats.gov.cn" or not ARTICLE.fullmatch(parsed.path):
            continue
        if not (d := DAY.search(a.parent.get_text(" ", strip=True))):
            continue
        day = date.fromisoformat(d[0])
        dates.add(day.isoformat())
        title = a.get("title", "").strip() or a.get_text(" ", strip=True)
        if MIN_DAY <= day <= MAX_DAY and title_pattern.search(title):
            record = {"url": ul, "listing": url, "published_date": day.isoformat(), "listing_title": title}
            if ul not in rows or len(rows[ul]["listing_title"]) < len(title):
                rows[ul] = record
    return {"name": name, "url": url, "status": "ok", "rows": list(rows.values()),
            "listing_dates": sorted(dates), "sha256": hashlib.sha256(raw).hexdigest()}


def check_leaf(row, destination, title_pattern):
    url = row["url"]
    key = REPORT_ID.search(url)[1]
    try:
        body = content(url)
        soup = BeautifulSoup(body, "html.parser")
        title = soup.title.get_text(" ", strip=True).removesuffix(" - 国家统计局") if soup.title else ""
        if not title_pattern.search(title):
            raise ValueError("Original article title does not identify a target statistical release")
        days = set()
        for tag in soup.select("p,span,div"):
            raw = tag.get_text(" ", strip=True)
            if len(raw) > 34:
                continue
            if m := CLOCK.fullmatch(raw):
                numbers = [int(group or "0") for group in m.groups()]
                days.add(datetime(*numbers))
        dates = {v for v in days if v.date().isoformat() == row["published_date"]}
        if len(dates) != 1:
            raise ValueError(f"Printed date/time not uniquely matched to the listing: {sorted(map(str, dates))}")
        clock = next(iter(dates))
        if len(body) < 14_000:
            raise ValueError("Incomplete original HTML")
        path = destination / (key + ".html")
        temporary = path.with_suffix(".tmp")
        temporary.write_bytes(body)
        temporary.replace(path)
        return dict(row, status="verified", printed_clock=clock.isoformat(), title=title,
                    archive_file=path.name, bytes=len(body), sha256=hashlib.sha256(body).hexdigest())
    except (ValueError, requests.RequestException) as err:
        return dict(row, status="unresolved", error=str(err))


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("destination", type=Path)
    cli.add_argument("--archives", nargs="+", required=True, help="Observed index root followed by its last page, like index_2000:40")
    cli.add_argument("--producer-prices", action="store_true")
    args = cli.parse_args()
    args.destination.mkdir(parents=True, exist_ok=True)
    title_pattern = PRODUCER_PRICE_TITLE if args.producer_prices else TITLE
    body = args.destination / "html"
    body.mkdir(exist_ok=True)
    names = []
    for arg in args.archives:
        prefix, pages = arg.split(":")
        if not re.fullmatch(r"index(?:_\d{4})?", prefix):
            raise ValueError("Expected an observed archive prefix")
        names.extend(prefix if i == 0 else f"{prefix}_{i}" for i in range(int(pages) + 1))
    listing_path = args.destination / "index_receipts.jsonl"
    previous = {r["name"]: r for line in listing_path.read_text("utf-8").splitlines()
                if (r := json.loads(line))["status"] == "ok"} if listing_path.is_file() else {}
    with ThreadPoolExecutor(max_workers=4) as workers, listing_path.open("a", encoding="utf-8") as output:
        for report in workers.map(lambda name: index_rows(name, title_pattern), [name for name in names if name not in previous]):
            output.write(json.dumps(report, ensure_ascii=False) + "\n")
            output.flush()
            previous[report["name"]] = report
    rows = {}
    for report in previous.values():
        for row in report["rows"]:
            url = row["url"]
            if url in rows and rows[url]["published_date"] != row["published_date"]:
                raise ValueError(f"Source listing date conflict on {url}")
            rows.setdefault(url, row)
    print(f"Official lists checked: {len(previous)}, source reports: {len(rows)}", flush=True)
    receipts = args.destination / "articles.jsonl"
    seen = {r["url"] for line in receipts.read_text("utf-8").splitlines()
            if (r := json.loads(line))["status"] == "verified"} if receipts.is_file() else set()
    pending = sorted((r for key, r in rows.items() if key not in seen), key=lambda r: r["published_date"])
    counts = {"verified": 0, "unresolved": 0}
    with ThreadPoolExecutor(max_workers=4) as workers, receipts.open("a", encoding="utf-8") as output:
        for n, row in enumerate(workers.map(lambda r: check_leaf(r, body, title_pattern), pending), 1):
            output.write(json.dumps(row, ensure_ascii=False) + "\n")
            output.flush()
            counts[row["status"]] += 1
            if n % 25 == 0:
                print(f"{n}/{len(pending)} checked {counts}", flush=True)
    print(f"Previously verified {len(seen)}, checked this run {counts}", flush=True)


if __name__ == "__main__":
    main()
