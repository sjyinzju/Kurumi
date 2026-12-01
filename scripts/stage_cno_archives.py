"""Stream the licensed CnOpenData news sample workbooks into the M3 overlay schema."""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import unicodedata
from collections import Counter
from datetime import date, datetime
from io import BytesIO
from pathlib import Path
from urllib.parse import urlsplit
from zipfile import ZipFile

from openpyxl import load_workbook

PUBLISHERS = {
    "上海证券报": "CNSTOCK", "北京商报": "BBT", "经济参考报": "ECONREF", "证券日报": "ZQRB", "证券时报": "STCN",
    "东方财富网": "EM", "凤凰网": "IFENG", "大智慧": "GW", "腾讯财经": "TENCENT", "金融界": "JRJ",
}
FIELD_MAP = {"site": "站点中文名", "title": "标题", "section": "板块名称", "day": "发文时间", "body": "正文"}
AUTHORITIES = {"CNSTOCK", "BBT", "ECONREF", "ZQRB", "STCN"}


def display(value):
    if value is None:
        return ""
    return re.sub(r"[^\S\n]+", " ", unicodedata.normalize("NFKC", str(value)).replace("\r", "")).strip()


def publication_day(value):
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if match := re.match(r"((?:19|20)\d\d)[年/-](\d{1,2})[月/-](\d{1,2})", display(value)):
        try:
            return date(*map(int, match.groups()))
        except ValueError:
            return None


def article(row, counters, first, last):
    source = display(row["site"])
    if not (publisher := PUBLISHERS.get(source)):
        counters["unmapped_source_or_footer"] += 1
        return None
    counters["article_rows"] += 1
    day = publication_day(row["day"])
    if day is None or not first <= day <= last:
        counters["bad_or_out_of_range_date"] += 1
        return None
    title, body = display(row["title"]), display(row["body"])
    if not title or len(body) < 45:
        counters["missing_title_or_body"] += 1
        return None
    # A workbook clock has no revision history. Paper issues carry a day and all
    # workbook records use the same next-day availability rule.
    section = display(row["section"])
    id_material = "\x1f".join((source, day.isoformat(), title, section if publisher in AUTHORITIES else ""))
    key = hashlib.sha256(id_material.encode()).hexdigest()[:32]
    slug = "paper" if publisher in AUTHORITIES else "website"
    uri = f"cnopendata://{slug}/{publisher.lower()}/{day}/{key}"
    return {"kind": "news", "provider": f"CnOpenData-{publisher}", "publisher": source,
            "source_url": uri, "published_raw": day.isoformat(), "section": section,
            "title": title, "body": body, "time_evidence": "cnopendata_workbook_publication_day"}


def stage(archives, output, first, last, originals):
    output.mkdir(parents=True, exist_ok=True)
    counters = {}
    sources = {}
    conflicting = set()
    for archive in archives:
        with ZipFile(archive, metadata_encoding="gbk") as zipped:
            for member in zipped.infolist():
                if not member.filename.endswith(".xlsx") or member.filename.endswith("字段表.xlsx"):
                    continue
                if member.file_size > 100 * 1024 ** 2:
                    raise ValueError(f"Unexpected workbook size: {member.filename}")
                book = load_workbook(BytesIO(zipped.read(member)), read_only=True, data_only=True)
                try:
                    info = counters.setdefault(member.filename.rsplit("/", 1)[-1], Counter())
                    for sheet in book.worksheets:
                        records = sheet.iter_rows(values_only=True)
                        header = next(records, ())
                        labels = [display(x) for x in header]
                        if not set(FIELD_MAP.values()).issubset(labels):
                            raise ValueError(f"Missing article fields in {member.filename}/{sheet.title}")
                        positions = {key: labels.index(value) for key, value in FIELD_MAP.items()}
                        for record in records:
                            if not any(x is not None for x in record):
                                continue
                            info["nonempty_rows"] += 1
                            row = dict((k, record[i] if i < len(record) else None) for k, i in positions.items())
                            if not (item := article(row, info, first, last)):
                                continue
                            ref = item["source_url"]
                            if ref in sources:
                                earlier, original_info = sources[ref]
                                if earlier["body"] == item["body"]:
                                    info["exact_copy"] += 1
                                elif ref not in conflicting:
                                    original_info["first_version_conflict"] += 1
                                    info["duplicate_version_conflict"] += 1
                                    conflicting.add(ref)
                                continue
                            sources[ref] = (item, info)
                finally:
                    book.close()
    counts_by_year = Counter()
    original_count = 0
    assigned = set()
    writers = {}
    for key, (item, info) in sources.items():
        if key in conflicting:
            continue
        if match := originals.get(key):
            address = urlsplit(match["original_url"])
            if (item["provider"] != "CnOpenData-BBT" or item["published_raw"] != match["published_day"]
                    or address.scheme != "https" or address.hostname != "epaper.bbtnews.com.cn"
                    or not re.fullmatch(r"/site1/bjsb/html/\d{4}-\d{2}/\d{2}/content_\d+\.htm", address.path)
                    or match["original_url"] in assigned):
                raise ValueError(f"Conflicting original newspaper index match for {key}")
            item["source_url"] = match["original_url"]
            item["licensed_workbook_record"] = key
            item["time_evidence"] = "cnopendata_workbook_and_original_print_index"
            assigned.add(item["source_url"])
            original_count += 1
        year = item["published_raw"][:4]
        counts_by_year[year] += 1
        info["ready"] += 1
        writers.setdefault(year, []).append(item)
    for year, items in sorted(writers.items()):
        path = output / (year + ".jsonl")
        temp = path.with_suffix(".tmp")
        with temp.open("w", encoding="utf-8") as stream:
            for item in items:
                stream.write(json.dumps(item, ensure_ascii=False, separators=(",", ":")) + "\n")
        temp.replace(path)
    stats = {"workbooks": counters, "ready_by_year": counts_by_year,
             "conflicting_versions_not_staged": len(conflicting), "verified_original_links": original_count}
    (output / "stats.json").write_text(json.dumps(stats, ensure_ascii=False, indent=2), encoding="utf-8")
    return stats


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("archives", type=Path, nargs="+")
    p.add_argument("--output", type=Path, required=True)
    p.add_argument("--from", dest="first", type=date.fromisoformat, required=True)
    p.add_argument("--through", type=date.fromisoformat, required=True)
    p.add_argument("--originals", type=Path)
    args = p.parse_args()
    mapping = {}
    if args.originals:
        with args.originals.open(encoding="utf-8") as f:
            for line in f:
                row = json.loads(line)
                mapping[row["pinned_archive_record"]] = row
    result = stage(args.archives, args.output, args.first, args.through, mapping)
    print(json.dumps(result, ensure_ascii=False))


if __name__ == "__main__":
    main()
