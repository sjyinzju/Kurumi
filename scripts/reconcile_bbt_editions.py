"""Confirm licensed Beijing Business Today records in the original print indexes."""

from __future__ import annotations

import argparse
import json
import re
import time
import unicodedata
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import date
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urljoin, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

from lxml.html import fromstring

ROOT = "https://epaper.bbtnews.com.cn/site1/bjsb/html/"
SECTION = re.compile(r"^\s*(?:第\s*)?([A-Z]?\d{1,3})(?:版)?\s*[:：]")
NODE = re.compile(r"^(?:\./)?node_\d+\.htm$")
ARTICLE = re.compile(r"^(?:\./)?content_\d+\.htm(?:\?div=-?\d+)?$")


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def normal(title):
    return "".join(c for c in unicodedata.normalize("NFKC", title).casefold() if c.isalnum())


def page_number(label):
    match = SECTION.search(unicodedata.normalize("NFKC", label).strip())
    if match:
        return match[1].lstrip("0") or "0"


def paper_page(url, issue_date):
    time.sleep(.22)
    opener = build_opener(NoRedirect)
    try:
        with opener.open(Request(url, headers={"User-Agent": "Mozilla/5.0"}), timeout=13) as response:
            raw = response.read(2 ** 20)
    except HTTPError as error:
        if error.code == 429:
            raise RuntimeError("The publisher limited edition lookups") from None
        return None
    except (URLError, TimeoutError):
        return None
    try:
        page = fromstring(raw)
    except (ValueError, TypeError):
        return None
    y, m, d = issue_date.split("-")
    timestamp = f"{y}年{m}月{d}日"
    if timestamp not in page.text_content() and issue_date not in page.text_content():
        return None
    return [(str(a.get("href", "")), " ".join(a.text_content().split())) for a in page.xpath("//a[@href]")]


def issue(rows):
    issue_date, entries = rows
    root = f"{ROOT}{issue_date[:7]}/{issue_date[-2:]}/"
    first = paper_page(root + "node_205.htm", issue_date)
    if first is None:
        return issue_date, len(entries), 0, []
    nodes = defaultdict(set)
    for href, name in first:
        if NODE.fullmatch(href) and (letter := page_number(name)):
            nodes[letter].add(href.rsplit("/", 1)[-1])
    relevant = defaultdict(list)
    for item in entries:
        if section := page_number(item["section"]):
            relevant[section].append(item)
    matches = []
    ok = 1
    for section, items in relevant.items():
        titles = defaultdict(set)
        for node in sorted(nodes.get(section, ())):
            links = first if node == "node_205.htm" else paper_page(root + node, issue_date)
            if links is None:
                continue
            ok += node != "node_205.htm"
            for href, name in links:
                if ARTICLE.fullmatch(href) and (heading := normal(name)):
                    clean = urlsplit(urljoin(root + node, href))
                    titles[heading].add(clean.scheme + "://" + clean.netloc + clean.path)
        for item in items:
            if len(found := titles.get(normal(item["title"]), ())) == 1:
                matches.append({"pinned_archive_record": item["source_url"], "original_url": next(iter(found)),
                                "published_day": issue_date, "section": section})
    return issue_date, len(entries), ok, matches


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--overlay", required=True, type=Path)
    p.add_argument("--output", required=True, type=Path)
    p.add_argument("--limit", type=int)
    p.add_argument("--workers", type=int, choices=range(1, 6), default=4)
    args = p.parse_args()
    days = defaultdict(list)
    for path in sorted(args.overlay.glob("*.jsonl")):
        with path.open(encoding="utf-8") as f:
            for line in f:
                row = json.loads(line)
                if row.get("provider") == "CnOpenData-BBT":
                    key = date.fromisoformat(row["published_raw"]).isoformat()
                    days[key].append(row)
    pending = sorted(days.items())[:args.limit]
    totals = Counter()
    with args.output.open("w", encoding="utf-8") as stream, ThreadPoolExecutor(max_workers=args.workers) as pool:
        for index, (day, total, pages, matches) in enumerate(pool.map(issue, pending), start=1):
            totals.update(days=1, issues_accessible=int(bool(pages)), pages=pages, checked=total, matched=len(matches))
            for match in matches:
                stream.write(json.dumps(match, ensure_ascii=False) + "\n")
            if index % 12 == 0:
                print(day, dict(totals), flush=True)
    args.output.with_suffix(".json").write_text(json.dumps(totals), encoding="utf-8")
    print(dict(totals))


if __name__ == "__main__":
    main()
