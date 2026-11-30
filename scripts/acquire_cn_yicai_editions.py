"""Recover public First Financial Daily articles from dated editions."""

from __future__ import annotations

import argparse
import re
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta
from pathlib import Path
from threading import Event
from urllib.parse import urlsplit
from urllib.robotparser import RobotFileParser

import requests
from bs4 import BeautifulSoup

from kurumi.cn_disclosures import _failure, _session
from kurumi.cn_text_sources import (
    YICAI_ARTICLE,
    YICAI_SOURCE,
    Capture,
    body_receipt,
    now,
    read_json,
    scope_row,
    sha,
    write_json,
)

HOST = "www.yicai.com"
BASE = f"https://{HOST}"
NAVIGATION = re.compile(r"javascript:navigate\('([^']+)','([A-Z]\d{2})'\)")
BOARD = re.compile(r"([A-Z]\d{2})\s+(.+)")
PRIORITY = (2024, 2025, 2026, 2023, 2022, 2021, 2020, 2019, 2018, 2017, 2016, 2015)
PRIORITY_SECTIONS = {"公司密钥", "资本", "产业纵深", "金融观察"}
STOP = {"HTTP_401", "HTTP_403", "HTTP_429"}
TRANSIENT = {"HTTP_500", "HTTP_502", "HTTP_503", "HTTP_504", "timeout", "network_error"}


def published_catalogue(payload, day, receipt):
    page = BeautifulSoup(payload, "html.parser", from_encoding="utf-8")
    catalogue = page.select("#catelog dl.cateloglist")
    if not catalogue:
        raise ValueError("unrecognised_edition_catalogue")
    active = None
    records = {}
    for node in (item for section in catalogue for item in section.find_all(("dt", "dd"), recursive=False)):
        title = node.get_text(" ", strip=True)
        if node.name == "dd":
            active = BOARD.fullmatch(title)
            continue
        anchor = node.select_one("a[href]")
        navigation = NAVIGATION.fullmatch(anchor["href"]) if anchor else None
        if not active or not navigation or active[1] != navigation[2]:
            raise ValueError("unverified_edition_link")
        address = urlsplit(navigation[1])
        original = YICAI_ARTICLE.fullmatch(address.path)
        if (not original or address.netloc != HOST or address.scheme != "https" or address.query or address.fragment
                or original[1] != f"{day:%Y%m}/{day:%d}"):
            raise ValueError("out_of_edition_article")
        if active[2] == "广告" or re.match(r"^AD[.．\s]", title, re.I):
            continue
        url = navigation[1]
        record = dict(kind="news", provider=YICAI_SOURCE, publisher="第一财经日报",
                      source_doc_id=original[2], source_url=url, title=title, section=f"{active[1]}：{active[2]}",
                      published_raw=day.isoformat(), provider_time=None,
                      time_evidence="dated original edition and printed article dateline",
                      index_ref=None, index_hash=receipt["raw_hash"], retrieved_at=receipt["retrieved_at"])
        if url in records and record != records[url]:
            raise ValueError("conflicting_edition_link")
        records[url] = record
    if not records:
        raise ValueError("empty_edition_catalogue")
    return list(records.values())


def edition_scope(capture, day, allowed, agent):
    key = f"publisher-edition-{day}"
    output = capture.scope(YICAI_SOURCE, key)
    if output.is_file() and ((saved := read_json(output))["pagination_complete"]
                             or saved["failure_reason"] == "HTTP_404"):
        return saved
    url = f"{BASE}/epaper/m/{day:%Y%m}/{day:%d}/index.html"
    if not allowed.can_fetch(agent, url):
        return scope_row(YICAI_SOURCE, "news", key, day, day, "permission_denied", [], [], reason="robots_disallowed")
    receipt = dict(source=YICAI_SOURCE, url=url, retrieved_at=now(), raw_ref=None)
    records = []
    status = None
    capture._pace(url)
    try:
        with _session().get(url, timeout=(8, 22), allow_redirects=False) as response:
            response.raise_for_status()
            if response.is_redirect:
                raise ValueError("publisher_edition_redirect")
            payload = response.content
        receipt.update(query_status="ok", raw_hash=sha(payload), raw_bytes=len(payload), raw_media="edition_catalogue")
        records = published_catalogue(payload, day, receipt)
    except requests.RequestException as error:
        status = _failure(error)
    except ValueError as error:
        status = str(error)
    if status:
        query_status = "permission_denied" if status in STOP else "failed"
        receipt.update(query_status=query_status, failure_reason=status)
    else:
        query_status = "ok"
    result = scope_row(YICAI_SOURCE, "news", key, day, day, query_status, [receipt], records,
                       complete=status is None, reason=status)
    write_json(output, result)
    return result


def capture_edition(capture, scope, pool, allowed, agent, stop):
    rows = sorted(scope["records"], key=lambda row: (
        row["section"].partition("：")[2] not in PRIORITY_SECTIONS, row["section"], row["source_url"]))

    def fetch(row):
        if stop.is_set():
            return "deferred"
        if not allowed.can_fetch(agent, row["source_url"]):
            return "robots_disallowed"
        receipt = body_receipt(capture, row, YICAI_SOURCE)
        if receipt["query_status"] != "ok":
            return receipt["failure_reason"]
        original = capture.texts.original(receipt["raw_hash"])
        return original["parse_status"] if original else "missing_original_receipt"

    counts = Counter()
    failed = 0
    for state in pool.map(fetch, rows):
        counts[state] += 1
        failed = failed + 1 if state in TRANSIENT else 0
        if state in STOP or failed >= 10:
            stop.set()
    return counts


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--capture", type=Path, required=True)
    parser.add_argument("--prior-capture", type=Path)
    parser.add_argument("--start", type=date.fromisoformat, required=True)
    parser.add_argument("--end", type=date.fromisoformat, required=True)
    parser.add_argument("--interval", type=float, default=.55)
    parser.add_argument("--workers", type=int, choices=range(1, 7), default=4)
    args = parser.parse_args()
    if args.start > args.end or args.interval < .15:
        parser.error("use a valid interval and nonempty date range")
    capture = Capture(args.capture.resolve(), args.interval, args.prior_capture)
    agent = _session().headers["User-Agent"]
    allowed = RobotFileParser(f"{BASE}/robots.txt")
    with _session().get(allowed.url, timeout=(8, 22)) as response:
        if response.status_code == 404:
            allowed.parse([])
        else:
            response.raise_for_status()
            if response.url != allowed.url:
                raise ValueError("unexpected_robots_redirect")
            allowed.parse(response.text.splitlines())
    days = (args.start + timedelta(days=n) for n in range((args.end - args.start).days + 1))
    rank = {year: position for position, year in enumerate(PRIORITY)}
    queue = sorted(days, key=lambda day: (rank.get(day.year, len(rank)), -day.toordinal()))
    print("Dated publisher archive", len(queue), args.start, args.end, flush=True)
    stop = Event()
    progress = Counter()
    failed_scopes = 0
    with ThreadPoolExecutor(max_workers=args.workers) as pool:
        for day in queue:
            if stop.is_set():
                break
            scope = edition_scope(capture, day, allowed, agent)
            status = scope["failure_reason"]
            if status in STOP or status == "robots_disallowed":
                print(day, status, flush=True)
                break
            if status:
                progress[status] += 1
                failed_scopes = failed_scopes + 1 if status in TRANSIENT else 0
                if failed_scopes >= 5:
                    break
                print(day, status, flush=True)
                continue
            failed_scopes = 0
            progress["verified_editions"] += 1
            counts = capture_edition(capture, scope, pool, allowed, agent, stop)
            progress.update(counts)
            print(day, scope["returned_count"], dict(counts), flush=True)
    print(dict(progress), flush=True)


if __name__ == "__main__":
    main()
