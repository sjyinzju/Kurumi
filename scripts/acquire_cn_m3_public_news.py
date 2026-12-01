"""Acquire dated official news bodies in memory, with a single resumable output per archive."""

from __future__ import annotations

import argparse
import concurrent.futures
import json
import re
import time
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urljoin, urlsplit
from urllib.request import Request, urlopen

from bs4 import BeautifulSoup

from kurumi.cn_text_corpus import article_title_key, html_body
from kurumi.cn_text_sources import write_json
from kurumi.cn_text_store import text_quality


@dataclass(frozen=True)
class Archive:
    home: str
    provider: str
    article_path: str
    content_selector: str
    title_selector: str
    date_selector: str
    page_name: str = "index"
    extension: str = "html"


ARCHIVES = {
    "nbs-explanations": Archive(
        "https://www.stats.gov.cn/sj/sjjd/", "NBS-analysis", r"/sj/sjjd/\d{6}/t\d{8}_\d+\.html",
        ".detail-text-content .txt-content, .detail-text-content, .TRS_Editor",
        ".detail-content .detail-title, .detail-content h1, h1",
        ".detail-content .detail-time, .detail-content .time, .detail-content .source",
    ),
    "nbs-releases": Archive(
        "https://www.stats.gov.cn/sj/zxfb/", "NBS", r"/sj/zxfb/\d{6}/t\d{8}_\d+\.html",
        ".detail-text-content .txt-content, .detail-text-content, .TRS_Editor",
        ".detail-content .detail-title, .detail-content h1, h1",
        ".detail-content .detail-time, .detail-content .time, .detail-content .source",
    ),
    "ndrc-releases": Archive(
        "https://www.ndrc.gov.cn/xwdt/xwfb/", "NDRC", r"/xwdt/xwfb/\d{6}/t\d{8}_\d+\.html",
        ".article .TRS_Editor, .TRS_Editor", ".article h2, .article h1, h2", ".article",
    ),
    "ndrc-manufacturing": Archive(
        "https://www.ndrc.gov.cn/fggz/cyfz/zcyfz/", "NDRC-industry",
        r"/fggz/cyfz/zcyfz/\d{6}/t\d{8}_\d+(?:_ext)?\.html",
        ".article .TRS_Editor, .TRS_Editor", ".article h2, .article h1, h2", ".article",
    ),
    "ndrc-services": Archive(
        "https://www.ndrc.gov.cn/fggz/cyfz/fwyfz/", "NDRC-services",
        r"/fggz/cyfz/fwyfz/\d{6}/t\d{8}_\d+(?:_ext)?\.html",
        ".article .TRS_Editor, .TRS_Editor", ".article h2, .article h1, h2", ".article",
    ),
    "ndrc-logistics": Archive(
        "https://www.ndrc.gov.cn/fggz/jjmy/ltyfz/", "NDRC-logistics",
        r"/fggz/jjmy/ltyfz/\d{6}/t\d{8}_\d+(?:_ext)?\.html",
        ".article .TRS_Editor, .TRS_Editor", ".article h2, .article h1, h2", ".article",
    ),
    "csrc-briefings": Archive(
        "https://www.csrc.gov.cn/csrc/c100029/common_list.shtml", "CSRC",
        r"/csrc/c100029/c\d+/content\.shtml", ".detail .TRS_Editor, .TRS_Editor, #ContentBody",
        ".detail h1, .detail h2, h1", ".detail, .xxgk",
        page_name="common_list", extension="shtml",
    ),
    "csrc-market-news": Archive(
        "https://www.csrc.gov.cn/csrc/c100028/common_list.shtml", "CSRC",
        r"/csrc/c100028/c\d+/content\.shtml", ".detail .TRS_Editor, .TRS_Editor, #ContentBody",
        ".detail h1, .detail h2, h1", ".detail, .xxgk",
        page_name="common_list", extension="shtml",
    ),
    "pbc-news": Archive(
        "https://www.pbc.gov.cn/goutongjiaoliu/113456/113469/index.html", "PBC",
        r"/goutongjiaoliu/113456/113469/\d+/index\.html", "#zoom, .article-content",
        "#r_con h2, h2", "#r_con", page_name="11040",
    ),
}

DATE = re.compile(r"(20\d{2})[-/.年](\d{1,2})[-/.月](\d{1,2})(?!\d)")
TOPIC = re.compile(
    r"国民经济|经济运行|生产|价格|物价|CPI|PPI|PMI|采购经理|财政|金融|信贷|利率|降准|货币|"
    r"投资|营商|发行|交易|股|债|资本|期货|上市|消费|出口|进出口|贸易|关税|供应|需求|制造|"
    r"能源|工业|电力|地产|房地产|汽车|运输|就业|利润|预算|政策|监管|行业|产业|"
    r"增加值|零售|统计|经济|招标|产能|新闻发布会|问答|答记者问|市场运行", re.I
)


def extract_date(text):
    match = DATE.search(text or "")
    if match:
        try:
            return date(*map(int, match.groups()))
        except ValueError:
            pass
    return None


def fetch(url):
    for attempt in range(2):
        try:
            with urlopen(Request(url, headers={"User-Agent": "Mozilla/5.0", "Accept-Language": "zh-CN"}),
                         timeout=15) as response:
                if urlsplit(url).hostname != urlsplit(response.url).hostname:
                    raise ValueError("publisher redirect changed domain")
                body = response.read(3_000_001)
                if len(body) > 3_000_000:
                    raise ValueError("HTML exceeds article size limit")
                return body
        except HTTPError as exc:
            if exc.code < 500:
                raise
            if attempt:
                raise
        except URLError:
            if attempt:
                raise
        time.sleep(0.8)


def parse_listing(archive, url, payload):
    soup = BeautifulSoup(payload, "html.parser")
    listing = {}
    host = urlsplit(archive.home).hostname
    for tag in soup.select("a[href]"):
        article = urljoin(url, tag["href"])
        p = urlsplit(article)
        if p.hostname != host or not re.fullmatch(archive.article_path, p.path):
            continue
        title = (tag.get("title") or tag.get_text(" ", strip=True)).strip()
        if not TOPIC.search(title):
            continue
        for parent in (tag.parent, tag.parent.parent):
            text = parent.get_text(" ", strip=True)
            if len(text) < 400 and (published := extract_date(text[-40:])):
                url_key = p._replace(query="", fragment="").geturl()
                previous = listing.get(url_key)
                if previous is None or len(title) > len(previous[0]):
                    listing[url_key] = (title, published)
                break
    if archive.provider == "PBC":
        pages = re.search(rb'name="article_paging_list_hidden"\s+moduleid="11040"[^>]*totalpage="(\d+)"', payload)
    elif archive.page_name == "common_list":
        pages = re.search(rb"createPageHTML\(['\"]page_div['\"]\s*,\s*(\d+)\s*,", payload)
    else:
        pages = re.search(rb"createPageHTML\(\s*(\d+)\s*,\s*\d+\s*,\s*[\"']index", payload)
    return listing, int(pages[1]) if pages else None


def parse_article(archive, url, expected, archive_day, payload):
    soup = BeautifulSoup(payload, "html.parser")
    meta = {tag.get("name", "").lower(): tag.get("content") or "" for tag in soup.select("meta[name]")}
    heading = soup.select_one(archive.title_selector)
    title = meta.get("articletitle") or (heading.get_text(" ", strip=True) if heading else "")
    if "Please enable JavaScript" in title:
        return None, "interactive_verification_page"
    if not title or article_title_key(title) != article_title_key(expected):
        return None, "title_mismatch"
    body_element = soup.select_one(archive.content_selector)
    if body_element is None:
        return None, "article_body_missing"
    time_box = soup.select_one(archive.date_selector)
    visible = time_box.get_text(" ", strip=True)[:220] if time_box else ""
    # Restrict the visible date search to the publishing line where there is an explicit label.
    explicit = re.search(r"(?:发布时间|发布日期|时间)\s*[：: ]\s*(20\d{2}[-/.]\d{1,2}[-/.]\d{1,2})", visible)
    published = meta.get("pubdate") or (explicit[1] if explicit else visible)
    if not (page_day := extract_date(published)):
        return None, "publication_day_missing"
    if page_day != archive_day:
        return None, "archive_article_day_conflict"
    for attr in ("modifydate", "updatetime", "article:modified_time"):
        stamp = meta.get(attr)
        if stamp and (modified := extract_date(stamp)) and modified > page_day:
            return None, "later_article_version"
    handled = {"kind": "news", "provider": "government", "title": title, "published_raw": page_day.isoformat()}
    body = html_body(None, handled, None, payload=(
        '<article class="article-content">' + str(body_element) + "</article>"
    ))
    if text_quality(body, title) != "ok":
        return None, "insufficient_body"
    return {
        "provider": archive.provider, "source_url": url, "title": title, "published_raw": page_day.isoformat(),
        "time_precision": "date", "publication_evidence": "publisher archive and dated article",
        "body": body,
    }, None


def directory_url(archive, page):
    if not page:
        return archive.home
    if archive.provider == "PBC":
        return urljoin(archive.home, f"{archive.page_name}-{page + 1}.html")
    return urljoin(archive.home, f"{archive.page_name}_{page}.{archive.extension}")


def acquire(name, output, start, end, threads):
    archive = ARCHIVES[name]
    listing, pages = parse_listing(archive, archive.home, fetch(archive.home))
    if not pages:
        raise ValueError(f"Archive has no verified pagination: {archive.home}")
    def get_listing(page):
        url = directory_url(archive, page)
        try:
            content, count = parse_listing(archive, url, fetch(url))
            return page, content, None if count else "pagination_missing"
        except (OSError, ValueError) as exc:
            return page, {}, f"{type(exc).__name__}: {exc}"
    failures = {}
    with concurrent.futures.ThreadPoolExecutor(max_workers=threads) as executor:
        for page, content, failure in executor.map(get_listing, range(1, pages)):
            if failure:
                failures[page] = failure
            for url, fields in content.items():
                if url in listing and (listing[url] is None or listing[url][1] != fields[1]):
                    listing[url] = None
                else:
                    listing[url] = fields
    listing = {u: v for u, v in listing.items() if v is not None and start <= v[1] <= end}
    print(f"{name}: {len(listing):,} dated candidates, {pages} directory pages, {len(failures)} page failures", flush=True)
    completed = set()
    if output.is_file():
        with output.open(encoding="utf-8") as stream:
            completed = {json.loads(line)["source_url"] for line in stream if line.strip()}
    work = list((u, t, d) for u, (t, d) in listing.items() if u not in completed)
    def get_article(task):
        url, title, day = task
        try:
            row, failure = parse_article(archive, url, title, day, fetch(url))
            return url, row, failure
        except (OSError, ValueError) as exc:
            return url, None, f"{type(exc).__name__}: {exc}"
    article_failures = {}
    accepted = len(completed)
    with output.open("a", encoding="utf-8", newline="\n") as sink:
        with concurrent.futures.ThreadPoolExecutor(max_workers=threads) as executor:
            for count, (url, row, failure) in enumerate(executor.map(get_article, work), 1):
                if row:
                    sink.write(json.dumps(row, ensure_ascii=False, separators=(",", ":")) + "\n")
                    accepted += 1
                else:
                    article_failures[url] = failure
                if count % 100 == 0:
                    sink.flush()
                    print(f"{name}: {count:,}/{len(work):,} checked, {accepted:,} accepted", flush=True)
    write_json(output.with_suffix(".status.json"), {
        "archive": archive.home, "dated_candidates": len(listing), "directory_pages": pages,
        "directory_failures": failures, "body_failures": article_failures, "parsed_bodies": accepted,
        "first_listed": min((v[1].isoformat() for v in listing.values()), default=None),
        "last_listed": max((v[1].isoformat() for v in listing.values()), default=None),
    })
    print(f"{name}: complete, {accepted:,} verified publication dates and bodies", flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--archive", choices=ARCHIVES, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--start", type=date.fromisoformat, default=date(2014, 7, 9))
    parser.add_argument("--end", type=date.fromisoformat, default=date(2026, 6, 30))
    parser.add_argument("--threads", type=int, default=3)
    args = parser.parse_args()
    args.output.parent.mkdir(parents=True, exist_ok=True)
    acquire(args.archive, args.output, args.start, args.end, args.threads)


if __name__ == "__main__":
    main()
