"""Bind published industry statistics to exact, dated industry categories."""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import unicodedata
from collections import Counter, defaultdict
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pyarrow as pa
import pyarrow.parquet as pq
from bs4 import BeautifulSoup

PROFIT_KEYS = ("营业收入", "主营业务收入", "利润总额", "主营活动利润")
PERIOD = re.compile(r"(20\d{2})年(?:(\d{1,2})(?:[-—–至](\d{1,2}))?月(?:份)?|全年|(?=(?:全国)?规模以上工业企业))")
NUMBER = re.compile(r"[-+]?\d+(?:\.\d+)?")
PROP_PATTERN = re.compile(
    r"((?:全国)?房地产开发投资|商品房销售面积|商品房销售额)"
    r"(\d+(?:\.\d+)?)(亿元|万平方米)[,，](?:比上年|同比)(?:名义)?(增长|下降)(\d+(?:\.\d+)?)%"
)


def clean(text):
    return re.sub(r"\s+", "", unicodedata.normalize("NFKC", text)).replace("−", "-")


def name_key(name):
    return clean(name).translate(str.maketrans({"及": "和", "它": "他"}))


def industry_dictionary(path):
    mapped = defaultdict(set)
    rows = pq.read_table(path, columns=["industry_code", "industry_name", "quarter", "status"]).to_pylist()
    for row in rows:
        if row["status"] == "dated_original":
            code, name, quarter = row["industry_code"], row["industry_name"], row["quarter"]
            mapped[name_key(name)].add((code, quarter))
    return {name: next(iter({code for code, _ in candidates})) for name, candidates in mapped.items()
            if len({code for code, _ in candidates}) == 1 and len(candidates) >= 2}


def report_period(title, topic):
    if not (match := PERIOD.search(clean(title))):
        return None
    year, start, end = match.groups()
    if not start:
        if topic not in {"industry_profit", "industry_real_estate"}:
            return None
        return year + "年全年", year, 1, 12
    month = int(start)
    last = int(end) if end else month
    if not 1 <= month <= last <= 12:
        return None
    return (f"{year}年{month}—{last}月" if end else f"{year}年{month}月"), year, month, last


def explicit_period(title, topic, soup):
    period = report_period(title, topic)
    if period:
        return period
    headings = [tag.get_text(" ", strip=True) for tag in soup.select("p, tr")
                if "规模以上工业" in tag.get_text(" ", strip=True)
                and any(word in tag.get_text(" ", strip=True) for word in ("主要财务指标", "工业生产主要数据"))]
    periods = {p for heading in headings if len(heading) <= 85 and (p := report_period(heading, topic))}
    return next(iter(periods)) if len(periods) == 1 else None


def table_grid(table):
    grid = {}
    trs = table.find_all("tr")
    for row, tr in enumerate(trs):
        col = 0
        for cell in tr.find_all(["th", "td"], recursive=False):
            while (row, col) in grid:
                col += 1
            value = clean(cell.get_text(" ", strip=True))
            height, width = (int(cell.get(key, 1)) for key in ("rowspan", "colspan"))
            if not 1 <= height <= 60 or not 1 <= width <= 16:
                raise ValueError("Unexpected statement cell span")
            for y in range(row, row + height):
                for x in range(col, col + width):
                    if (y, x) in grid:
                        raise ValueError("Overlapping original table cells")
                    grid[y, x] = value
            col += width
    ncols = max((col for _, col in grid), default=-1) + 1
    return [[grid.get((i, j), "") for j in range(ncols)] for i in range(len(trs))]


def profit_facts(soup, names, period):
    for table in soup.select("table"):
        if table.find("table") or "利润总额" not in table.get_text(strip=True):
            continue
        try:
            grid = table_grid(table)
        except (ValueError, TypeError):
            continue
        data = [(i, row, names[name_key(row[0])]) for i, row in enumerate(grid)
                if row and name_key(row[0]) in names]
        if len({code for _, _, code in data}) < 22:
            continue
        first = data[0][0]
        if first < 2 or not grid:
            continue
        headers = grid[:first]
        if first and grid[first - 1][0] == "总计":
            headers = grid[:first - 1]
        metrics = []
        for col in range(1, len(grid[0]) - 1):
            options = [re.sub(r"^其中:", "", header[col]) for header in headers if header[col]]
            label = next((k for k in reversed(options) if k in PROFIT_KEYS), None)
            adjacent = [re.sub(r"^其中:", "", header[col + 1]) for header in headers if header[col + 1]]
            next_label = next((k for k in reversed(adjacent) if k in PROFIT_KEYS), None)
            if label and next_label == label and any("亿元" in x for x in options) and any("%" in x for x in adjacent):
                metrics.append((label, col))
        if not metrics or len({label for label, _ in metrics}) != len(metrics) or "利润总额" not in dict(metrics):
            continue
        for _, line, code in data:
            units = []
            for label, col in metrics:
                value, change = line[col:col + 2]
                if NUMBER.fullmatch(value):
                    units.append((label, value, change if NUMBER.fullmatch(change) else None))
            if not units:
                continue
            facts = "，".join(label + value + "亿元" + (f"（同比{change}%）" if change else "")
                             for label, value, change in units)
            yield code, line[0], f"{period}全国规模以上工业企业中，{line[0]}{facts}。", units


def production_facts(soup, names, period):
    sector_paragraphs = {name_key(tag.get_text(" ", strip=True)) for tag in soup.select("p")
                         if clean(tag.get_text(" ", strip=True)).startswith(("分行业看", "从行业看"))}
    for name, code in names.items():
        phrase = re.compile(re.escape(name) + r"(?:工业)?(?:增加值)?(?:同比)?(?:实际)?(增长|下降)([-+]?[0-9]+(?:\.[0-9]+)?)%")
        values = {(m[1], m[2]) for paragraph in sector_paragraphs for m in phrase.finditer(paragraph)}
        if len(values) == 1:
            direction, change = next(iter(values))
            metric = "规上工业增加值（可比价）"
            yield code, name, f"{period}，全国{name}{metric}同比{direction}{change}%。", [[metric, direction, change]]


def property_facts(soup, period):
    label, year, first, last = period
    if label.endswith("全年"):
        interval = re.compile(fr"^(?:{year}年|全年)[,，]")
    else:
        months = fr"{first}[-—–至]{last}" if first != last else str(first)
        interval = re.compile(fr"^(?:{year}年)?{months}月(?:份)?[,，]")
    quantities = {}
    for tag in soup.select("p"):
        para = clean(tag.get_text(" ", strip=True))
        if not interval.match(para):
            continue
        for m in PROP_PATTERN.finditer(para):
            quantities.setdefault(m[1], set()).add(m.groups()[1:])
    selected = [(k, *next(iter(v))) for k, v in quantities.items() if len(v) == 1]
    if len(selected) < 2:
        return
    statement = "，".join(f"{label}{value}{unit}，同比{direction}{number}%"
                         for label, value, unit, direction, number in selected)
    yield "70", "房地产业", f"{label}全国房地产市场，{statement}。", selected


def producer_price_facts(soup, names, period):
    for table in soup.select("table"):
        flat = clean(table.get_text(" ", strip=True))
        if "主要行业出厂价格" not in flat or "环比" not in flat or "同比" not in flat:
            continue
        try:
            grid = table_grid(table)
        except (ValueError, TypeError):
            continue
        marker = next((i for i, row in enumerate(grid) if row and "主要行业出厂价格" in row[0]), None)
        if marker is None:
            continue
        headers = grid[:2]
        m = next((i for i in range(1, len(grid[0])) if any("环比" in r[i] for r in headers)), None)
        y = next((i for i in range(1, len(grid[0])) if any("同比" in r[i] for r in headers)), None)
        if m is None or y is None or m == y:
            continue
        for row in grid[marker + 1:]:
            name = row[0]
            if (code := names.get(name_key(name))) and NUMBER.fullmatch(row[m]) and NUMBER.fullmatch(row[y]):
                rate = [["环比", row[m]], ["同比", row[y]]]
                fact = f"{period}全国{name}出厂价格环比{row[m]}%，同比{row[y]}%。"
                yield code, name, fact, rate


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--archives", nargs="+", type=Path, required=True)
    cli.add_argument("--memberships", type=Path, required=True)
    cli.add_argument("--out", type=Path, required=True)
    args = cli.parse_args()
    args.out.mkdir(parents=True, exist_ok=True)
    names = industry_dictionary(args.memberships)
    reports = {}
    for path in args.archives:
        for line in (path / "articles.jsonl").read_text("utf-8").splitlines():
            receipt = json.loads(line)
            if receipt["status"] == "verified":
                prior = reports.get(receipt["url"])
                if prior and (prior[1]["printed_clock"], prior[1]["sha256"]) != (receipt["printed_clock"], receipt["sha256"]):
                    raise ValueError("Article version differs across capture routes")
                reports[receipt["url"]] = path, receipt
    records = {}
    source_stats = Counter()
    rejected = Counter()
    for url, (root, proof) in reports.items():
        body = (root / "html" / proof["archive_file"]).read_bytes()
        if hashlib.sha256(body).hexdigest() != proof["sha256"]:
            raise ValueError("Archived report content changed")
        title = proof["title"]
        if "工业增加值" in title:
            topic = "industry_production"
        elif "房地产开发" in title:
            topic = "industry_real_estate"
        elif re.search(r"工业生产者(?:出厂)?价格", title):
            topic = "industry_price"
        else:
            topic = "industry_profit"
        soup = BeautifulSoup(body, "html.parser")
        period = explicit_period(title, topic, soup)
        if period is None:
            rejected[topic, "unresolved_period"] += 1
            continue
        clock = datetime.fromisoformat(proof["printed_clock"]).replace(tzinfo=ZoneInfo("Asia/Shanghai"))
        if topic == "industry_production":
            selected = production_facts(soup, names, period[0])
        elif topic == "industry_real_estate":
            selected = property_facts(soup, period)
        elif topic == "industry_price":
            selected = producer_price_facts(soup, names, period[0])
        else:
            selected = profit_facts(soup, names, period[0])
        seen = set()
        for code, name, fact, cells in selected:
            key = url, code, topic
            previous = records.get(key)
            if previous and previous["fact"] != fact:
                raise ValueError(f"Conflicting data in two local renderings of {url} for code {code}")
            records[key] = dict(source_url=url, published_local_day=clock.date(), available_at=clock,
                                scope="industry", topic=topic, csrc_industry_code=code, industry_name=name,
                                period=period[0], report_year=int(period[1]), report_start_month=period[2],
                                report_end_month=period[3], original_title=title, fact=fact,
                                original_cells_json=json.dumps(cells, ensure_ascii=False), original_sha256=proof["sha256"])
            seen.add(code)
        if seen:
            source_stats[clock.year, topic] += 1
        else:
            rejected[topic, "no_matching_verified_sector_fact"] += 1
    output = list(records.values())
    if not output:
        raise ValueError("No exact sector facts extracted")
    pq.write_table(pa.Table.from_pylist(output), args.out / "nbs_industry_facts.parquet", compression="zstd")
    audit = {"verified_source_reports": len(reports), "effective_facts": len(output),
             "used_originals_by_year_and_topic": [dict(year=y, topic=t, reports=n) for (y, t), n in sorted(source_stats.items())],
             "excluded": [dict(topic=t, cause=c, reports=n) for (t, c), n in sorted(rejected.items())]}
    (args.out / "nbs_industry_facts_audit.json").write_text(json.dumps(audit, ensure_ascii=False, indent=2) + "\n", "utf-8")
    print(json.dumps(audit, ensure_ascii=False))


if __name__ == "__main__":
    main()
