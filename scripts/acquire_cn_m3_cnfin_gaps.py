"""Collect additional dated CNFIN stock, industry and commodity news for frozen sample gaps."""

from __future__ import annotations

import argparse
import json
import re
from collections import Counter, defaultdict, deque
from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta
from http.client import HTTPException
from itertools import islice
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import Request, urlopen
from xml.etree.ElementTree import ParseError

import duckdb
from acquire_cn_cnfin_archive import BASE, HOST, INDEX, PARTITION, sitemap_entries
from acquire_cn_m3_public_news import fetch

from kurumi.cn_m3_facts import HEADLINE_MINING
from kurumi.cn_news_relevance import broad_story_candidate
from kurumi.cn_text_corpus import html_body
from kurumi.cn_text_sources import CNFIN_ARTICLE, CNFIN_SOURCE, write_json
from kurumi.cn_text_store import text_quality

SECTIONS = {"gs-lb": "股市", "cy-lb": "产业", "dz-lb": "大宗商品"}
SIGNAL = re.compile(r"产量|进口|出口|供应|需求|库存|原油|煤炭|钢材|运费|电力|涨价|"
                    r"贸易|关税|减产|停产|事故|禁运|限制|价格|紧缺|采购|开工|交付|订单")
DATE_LIMIT = date(2026, 6, 30)


def anchors(baseline):
    con = duckdb.connect(config={"threads": "3", "memory_limit": "1GB"})
    con.read_parquet(str(baseline / "sample_text_index/*/part.parquet")).create_view("idx")
    known = set()
    for (url,) in con.execute("""
      SELECT DISTINCT source_url FROM read_parquet(?) WHERE provider=?
    """, [str(baseline / "documents/*/part.parquet"), CNFIN_SOURCE]).fetchall():
        if (part := CNFIN_ARTICLE.fullmatch(urlsplit(url).path)):
            known.add(part[3])
    dates = con.execute("""
        SELECT i.local_trade_date, count_if((combined_news_scope_bits&1)=0) AS company_gap,
                count_if((combined_news_scope_bits&2)=0) AS industry_gap, count(*) AS n
        FROM idx i SEMI JOIN (
          SELECT sample_id FROM read_parquet(?) UNION ALL SELECT sample_id FROM read_parquet(?)
        ) f USING(sample_id)
        GROUP BY 1
    """, [str(baseline / "training/train.parquet"), str(baseline / "training/validation.parquet")]).fetchall()
    con.close()
    needs = defaultdict(Counter)
    for target, comp, sector, count in dates:
        for lag in range(12):
            day = target - timedelta(days=lag)
            needs[day]["gs-lb"] += (comp + .1 * count) / (1 + lag / 6)
            needs[day]["cy-lb"] += (sector + .1 * count) / (1 + lag / 8)
            needs[day]["dz-lb"] += .55 * (sector + .1 * count) / (1 + lag / 8)
    return known, needs


def article_plan(starts, ends, known, needs, threads):
    months = {}
    for url, _ in sitemap_entries(fetch(INDEX), "sitemapindex", "sitemap"):
        p = urlsplit(url)
        if p.hostname == HOST and (m := PARTITION.fullmatch(p.path)):
            first = date.fromisoformat(m[1] + "-01")
            if starts.replace(day=1) <= first <= ends:
                months[first] = BASE + p.path

    def listing(item):
        month, url = item
        try:
            with urlopen(Request(url, headers={"User-Agent": "Mozilla/5.0"}), timeout=15) as response:
                if response.url != url:
                    raise ValueError("Unexpected publisher sitemap redirect")
                payload = response.read(16_000_001)
            if len(payload) > 16_000_000:
                raise ValueError("Monthly sitemap too large")
            entries = list(sitemap_entries(payload, "urlset", "url"))
        except (OSError, ValueError, ParseError, HTTPException) as exc:
            return [], (month.isoformat(), type(exc).__name__)
        result = []
        for source, stamp in entries:
            link = urlsplit(source)
            p = CNFIN_ARTICLE.fullmatch(link.path)
            if link.hostname != HOST or not p or p[1] not in SECTIONS or p[3] in known:
                continue
            day = date(int(p[2][:4]), int(p[2][4:6]), int(p[2][6:]))
            if day.replace(day=1) == month and starts <= day <= ends:
                result.append((day, p[1], -int(p[3]), BASE + link.path, stamp))
        return result, None

    by_day = defaultdict(list)
    gaps = {}
    with ThreadPoolExecutor(max_workers=threads) as pool:
        for entries, failure in pool.map(listing, sorted(months.items())):
            if failure:
                gaps[failure[0]] = failure[1]
            for day, section, seq, url, stamp in entries:
                by_day[(day, section)].append((seq, url, stamp))
    # Round-robin the dated gaps so no single news day floods the queue.
    def gap_priority(pair):
        day, section = pair
        return -needs.get(day, {}).get(section, 0), day, section

    queues = deque((day, section, deque(sorted(by_day[(day, section)], reverse=True)))
                   for day, section in sorted(by_day, key=gap_priority))
    if gaps:
        print("Some monthly listings were unavailable", gaps, flush=True)
    unique = set()
    while queues:
        day, section, remaining = queues.popleft()
        seq, url, stamp = remaining.popleft()
        if remaining:
            queues.append((day, section, remaining))
        if seq not in unique:
            unique.add(seq)
            yield (day, section, url, stamp)


def read_article(item):
    day, section, url, modified = item
    row = dict(kind="news", provider=CNFIN_SOURCE, publisher="新华财经",
               title="", section=SECTIONS[section], source_url=url,
               published_raw=day.isoformat(), provider_time=modified or None)
    try:
        body = html_body(None, row, None, payload=fetch(url))
    except HTTPError as exc:
        return None, f"HTTP_{exc.code}"
    except (OSError, ValueError, HTTPException):
        return None, "network_or_format"
    title = row["title"]
    if not body or text_quality(body, title) != "ok":
        return None, "date_body_or_version"
    if not (HEADLINE_MINING.search(title) or SIGNAL.search(title)
            or broad_story_candidate(title, CNFIN_SOURCE)):
        return None, "not_material"
    row["body"] = body
    return row, "accepted"


def acquire(baseline, output, start, end, limit, threads):
    output.parent.mkdir(parents=True, exist_ok=True)
    seen_path = output.with_suffix(".checked")
    seen = set(seen_path.read_text(encoding="utf-8").splitlines()) if seen_path.exists() else set()
    known, needs = anchors(baseline)
    queue = list(islice((item for item in article_plan(start, end, known, needs, threads) if item[2] not in seen), limit))
    print(f"{len(queue):,} of {limit:,} requested dated and previously unused archive pages scheduled", flush=True)
    counts = Counter()
    with (output.open("a", encoding="utf-8", newline="\n") as sink,
          seen_path.open("a", encoding="utf-8", newline="\n") as ledger,
          ThreadPoolExecutor(max_workers=threads) as pool):
        for offset in range(0, len(queue), 32):
            batch = queue[offset:offset + 32]
            for item, (row, state) in zip(batch, pool.map(read_article, batch), strict=True):
                counts[state] += 1
                if row:
                    sink.write(json.dumps(row, ensure_ascii=False, separators=(",", ":")) + "\n")
                if state in {"accepted", "date_body_or_version", "not_material", "HTTP_404"}:
                    ledger.write(item[2] + "\n")
            sink.flush()
            ledger.flush()
            if offset % 256 == 0:
                print(offset + len(batch), dict(counts), flush=True)
            if counts["HTTP_429"] or counts["HTTP_403"] > 8:
                break
    write_json(output.with_suffix(".status.json"), {"planned": len(queue), "outcomes": counts,
               "start": start.isoformat(), "end": end.isoformat(), "archive": INDEX})
    print(dict(counts), flush=True)


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--baseline", type=Path, required=True)
    p.add_argument("--output", type=Path, required=True)
    p.add_argument("--start", type=date.fromisoformat, default=date(2021, 7, 1))
    p.add_argument("--end", type=date.fromisoformat, default=DATE_LIMIT)
    p.add_argument("--limit", type=int, default=8_000)
    p.add_argument("--threads", type=int, default=4, choices=range(1, 7))
    args = p.parse_args()
    acquire(args.baseline, args.output, args.start, args.end, args.limit, args.threads)


if __name__ == "__main__":
    main()
