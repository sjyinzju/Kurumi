"""Qualify and normalize the downloaded CnOpenData API editions for M3."""

from __future__ import annotations

import argparse
import gzip
import hashlib
import json
import re
import unicodedata
from collections import Counter
from pathlib import Path

from bs4 import BeautifulSoup

from kurumi.cn_text_corpus import publication
from kurumi.cn_text_store import text_quality

DATE_ID = re.compile(r"^(?:19|20)\d{16}$")
MARKUP = re.compile(r"</?(?:p|br|div|span|article|table|img)\b", re.I)
UPDATE_NOTE = re.compile(r"(?:本文|本稿|文章|报道)(?:最后|于)?更新(?:于|时间[：:]?)?\s*(20\d{2})[-/年](\d{1,2})[-/月](\d{1,2})")


def clean(value):
    return re.sub(r"[^\S\n]+", " ", unicodedata.normalize("NFKC", value.replace("\r", ""))).strip()


def qualify(item, counted_day, counts):
    uid = str(item.get("news_id") or "")
    raw_time = item.get("publishTime")
    raw_body = item.get("content")
    raw_title = item.get("title")
    if not DATE_ID.fullmatch(uid) or not all(isinstance(v, str) for v in (raw_time, raw_body, raw_title)):
        counts["missing_required_fields"] += 1
        return None
    day, _, available, precision = publication(raw_time)
    if not day or not available or day.isoformat() != counted_day or day.strftime("%Y%m%d") != uid[:8]:
        counts["publication_id_or_date_disagrees"] += 1
        return None
    body = raw_body
    if MARKUP.search(body):
        root = BeautifulSoup(body, "html.parser")
        for element in root.select("script,style,noscript"):
            element.decompose()
        body = root.get_text("\n", strip=True)
    title, body = clean(raw_title), clean(body)
    quality = text_quality(body, title)
    if quality != "ok":
        counts[quality] += 1
        return None
    for update in UPDATE_NOTE.finditer(body[:400] + body[-400:]):
        if tuple(map(int, update.groups())) > (day.year, day.month, day.day):
            counts["later_update_without_original_body"] += 1
            return None
    stamp = day.isoformat() if precision == "date" else raw_time
    return {"kind": "news", "provider": "CnOpenData-EM-API", "publisher": "东方财富网（CnOpenData）",
            "source_url": f"cnopendata://api/eastmoney/{uid}", "title": title,
            "section": item.get("section"), "published_raw": stamp, "body": body,
            "provider_time": raw_time, "time_evidence": "cnopendata_api_publication_time_and_article_id"}


def raw_articles(folder, selected_years):
    for path in sorted(folder.glob("*.jsonl.gz")):
        day = path.name[:10]
        if selected_years and int(day[:4]) not in selected_years:
            continue
        if not path.with_name(day + ".json").is_file():
            raise ValueError(f"An API day is missing its successful acquisition receipt: {day}")
        with gzip.open(path, "rt", encoding="utf-8") as f:
            for line in f:
                yield day, json.loads(line)


def stage(source, output, selected_years=()):
    output.mkdir(parents=True, exist_ok=True)
    identity, rejected = {}, set()
    counts = Counter()
    for day, raw in raw_articles(source, selected_years):
        counts["scanned_with_body"] += 1
        if item := qualify(raw, day, counts):
            signature = hashlib.sha256((item["published_raw"] + "\x1f" + item["body"]).encode()).hexdigest()
            key = item["source_url"]
            if key in identity and identity[key] != signature:
                rejected.add(key)
            identity.setdefault(key, signature)
    seen = set()
    years = Counter()
    sections = Counter()
    writers = {}
    try:
        for day, raw in raw_articles(source, selected_years):
            key = f"cnopendata://api/eastmoney/{raw.get('news_id')}"
            if key in seen or key not in identity or key in rejected:
                continue
            item = qualify(raw, day, Counter())
            if item is None:
                continue
            seen.add(key)
            year = day[:4]
            if year not in writers:
                writers[year] = (output / f"{year}.tmp").open("w", encoding="utf-8")
            writers[year].write(json.dumps(item, ensure_ascii=False, separators=(",", ":")) + "\n")
            years[year] += 1
            sections[item["section"] or "(unknown)"] += 1
    finally:
        for handle in writers.values():
            handle.close()
    for year in writers:
        (output / f"{year}.tmp").replace(output / f"{year}.jsonl")
    notes = dict(counts=counts, conflicting_ids=len(rejected), staged_by_year=years,
                 leading_sections=sections.most_common(25))
    (output / "stats.json").write_text(json.dumps(notes, ensure_ascii=False, indent=2), encoding="utf-8")
    return notes


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--raw", type=Path, required=True)
    p.add_argument("--output", type=Path, required=True)
    p.add_argument("--years", type=int, nargs="+", default=[])
    args = p.parse_args()
    print(json.dumps(stage(args.raw, args.output, frozenset(args.years)), ensure_ascii=False))


if __name__ == "__main__":
    main()
