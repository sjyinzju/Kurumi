"""Extract dated CPI and employment facts from original BLS releases held by FRASER."""

import argparse
import hashlib
import re
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, time
from pathlib import Path
from urllib.parse import urljoin, urlsplit
from zoneinfo import ZoneInfo

import fitz
import httpx
import pyarrow as pa
import pyarrow.parquet as pq
from bs4 import BeautifulSoup
from stage_cn_m3_bulk_evidence import inventory

from kurumi.cn_m3_facts import FACTS, catalog_row, fact_importance
from kurumi.cn_text_corpus import NativeBudget
from kurumi.cn_text_facts import fact_key
from kurumi.cn_text_sources import read_json, write_json

HOST = "fraser.stlouisfed.org"
HOME = f"https://{HOST}"
ARCHIVES = {"cpi": "/title/consumer-price-index-6838", "employment": "/title/employment-situation-144"}
HEADINGS = {"cpi": "consumer price index", "employment": "the employment situation"}
EASTERN = ZoneInfo("America/New_York")
MONTHS = ("January", "February", "March", "April", "May", "June", "July", "August", "September",
          "October", "November", "December")
MONTH = "|".join(MONTHS)
PERIOD = re.compile(rf"\b({MONTH})\s+(20\d{{2}})\b", re.I)
CLOCK = re.compile(rf"8:30\s*a\.?\s*m\.?\s*\((ET|EST|EDT)\)\s*(?:[A-Za-z]+,?\s+)?"
                   rf"({MONTH})\s+(\d{{1,2}}),?\s+(20\d{{2}})", re.I)
AMOUNT = r"\d+(?:\.\d+)?"
UP = {"increased", "rose", "advanced", "gained", "inched up", "moved up", "edged up"}
DOWN = {"decreased", "fell", "declined", "dropped", "moved down", "edged down"}
CHANGE = "|".join(sorted(UP | DOWN))
PERCENT = rf"\b({CHANGE})\s+(?:by\s+)?({AMOUNT})\s+percent\b"
UNALTERED = r"\b(?:was|were|remained)\s+(?:(?:essentially|virtually)\s+)?unchanged\b"
YEARLY = r"(?:over|for)\s+the\s+(?:last\s+|past\s+)?12\s+months\b"


def period(month, year):
    return int(year), MONTHS.index(month.title()) + 1


def parse_percent(fragment, *, allow_unchanged=False):
    if hit := re.search(PERCENT, fragment, re.I):
        return ("上升" if hit[1].lower() in UP else "下降") + hit[2] + "%"
    if allow_unchanged and re.search(UNALTERED, fragment, re.I):
        return "持平"
    return None


def capture(values, key, label, source, pattern, *, allow_unchanged=False):
    if hit := re.search(pattern, source, re.I):
        value = parse_percent(hit[0], allow_unchanged=allow_unchanged)
        if value is not None:
            values.append({"field": key, "value": value, "clause": label + value, "excerpt": hit[0]})


def extract_cpi(text, month):
    values = []
    method = rf"(?:{PERCENT}|{UNALTERED})"
    capture(values, "all_month", "CPI-U季调环比", text,
            rf"Consumer Price Index for All Urban Consumers\s*\(CPI-U\)\s+{method}[^.]*?\b{month}\b"
            rf"[^.]*?\bseasonally adjusted\b", allow_unchanged=True)
    capture(values, "all_year", "同比", text,
            rf"{YEARLY},?\s+the all items index\s+{method}(?:\s+before seasonal adjustment)?",
            allow_unchanged=True)
    if values and values[-1]["field"] == "all_year" and "before seasonal adjustment" in values[-1]["excerpt"].lower():
        values[-1]["clause"] = "未季调" + values[-1]["clause"]
    capture(values, "core_month", "扣除食品和能源后环比", text,
            rf"(?:the index for )?all items less food and energy\s+{method}(?:\s+in\s+{month}\b|\s+over the month\b)",
            allow_unchanged=True)
    capture(values, "core_year", "核心CPI同比", text,
            rf"(?:the index for )?all items less food and energy(?: index)?\s+{method}\s+{YEARLY}",
            allow_unchanged=True)
    for key, label in (("food", "食品"), ("energy", "能源")):
        capture(values, key + "_month", label + "价格环比", text,
                rf"the {key} index\s+{method}(?:\s+in\s+{month}\b|\s+over the month\b)", allow_unchanged=True)
    return values if {"all_month", "all_year"} <= {v["field"] for v in values} else []


def extract_employment(text, month):
    text = re.split(r"\b(?:household survey data|chart 1)\b", text, maxsplit=1, flags=re.I)[0]
    payroll = re.search(rf"\bnonfarm payroll employment\s+(?:(?P<move>{CHANGE})\s+by\s+"
                        rf"(?P<count>{AMOUNT}\s+million|\d{{1,3}}(?:,\d{{3}})+|\d+)"
                        rf"(?:\s+in\s+{month}\b|(?=,\s+the U\.S\. Bureau of Labor Statistics))|"
                        rf"(?:changed little|{CHANGE})(?:\s+in\s+{month})?\s*\((?P<small>[+\-−]\s*[\d,]+)\)|"
                        rf"(?P<flat>{UNALTERED})\s+in\s+{month}\b)", text, re.I)
    unemployment = re.search(rf"\b(?:the )?unemployment rate\s+(?P<move>{CHANGE}|was(?:\s+unchanged)?|"
                             rf"remained(?:\s+unchanged)?|was essentially unchanged|was little changed|changed little)\s+"
                             rf"(?:by\s+(?P<delta>{AMOUNT})\s+percentage points?\s+)?(?:at\s+|to\s+)?"
                             rf"(?P<level>{AMOUNT})\s+percent\b", text, re.I)
    if not (payroll and unemployment):
        return []
    if payroll["flat"]:
        change = "基本持平" if "essentially" in payroll["flat"] or "virtually" in payroll["flat"] else "持平"
    elif payroll["small"]:
        sign = "增加" if payroll["small"].startswith("+") else "减少"
        change = ("小幅" if "changed little" in payroll[0].lower() else "") + sign + payroll["small"][1:].strip()
        change = change.replace(",", "") + "人"
    else:
        sign = "增加" if payroll["move"].lower() in UP else "减少"
        amount = payroll["count"].replace(",", "")
        change = sign + re.sub(r"\s+million$", "百万人", amount, flags=re.I)
        if not change.endswith("人"):
            change += "人"
    move = unemployment["move"].lower()
    trend = "降至" if move in DOWN else "升至" if move in UP else "为"
    if move.startswith("remained") or "unchanged" in move:
        trend = "基本持平于" if "essentially" in move else "持平于"
    elif "little" in move:
        trend = "变动不大，为"
    clause = "失业率" + trend + unemployment["level"] + "%"
    if unemployment["delta"] and move in UP | DOWN:
        clause += "，" + trend[0] + "幅" + unemployment["delta"] + "个百分点"
    return [dict(field="nonfarm", value=change, clause="非农就业较上月" + change, excerpt=payroll[0]),
            dict(field="unemployment", value=unemployment["level"] + "%", clause=clause, excerpt=unemployment[0])]


def issue_index(client, kind, decade):
    archive = ARCHIVES[kind]
    response = client.get(HOME + archive, params={"browse": decade})
    response.raise_for_status()
    rows = {}
    for link in BeautifulSoup(response.content, "html.parser").select("a[href]"):
        if not link["href"].startswith(archive + "/"):
            continue
        title = link.get_text(" ", strip=True)
        match = PERIOD.search(title)
        if not match:
            continue
        year, month = period(*match.groups())
        if (2014, 12) <= (year, month) <= (2023, 11):
            url = urljoin(HOME, link["href"])
            rows[url] = dict(kind=kind, title=title, period=f"{year}-{month:02}", index_url=url)
    return rows


def read_original(client, row):
    try:
        issued = client.get(row["index_url"])
        issued.raise_for_status()
        soup = BeautifulSoup(issued.content, "html.parser")
        link = soup.select_one('meta[name="citation_pdf_url"][content]')
        if not link:
            return "original_link_missing", row
        path = urlsplit(link["content"])
        clean = "/" + path.path.lstrip("/")
        if path.hostname != HOST or not clean.startswith(("/docs/", "/files/docs/")) or not clean.endswith(".pdf"):
            return "original_link_outside_archive", row
        url = HOME + ("/files" if clean.startswith("/docs/") else "") + clean
        with client.stream("GET", url) as response:
            response.raise_for_status()
            limit = 5_000_000
            if response.url.host != HOST or int(response.headers.get("Content-Length", "0")) > limit:
                return "outside_archive_pdf_limit", row
            raw = bytearray()
            for chunk in response.iter_bytes(chunk_size=65536):
                raw.extend(chunk)
                if len(raw) > limit:
                    return "outside_archive_pdf_limit", row
    except (httpx.HTTPError, ValueError) as exc:
        return "read_error", row | {"error": str(exc)[:250]}
    if not raw.startswith(b"%PDF"):
        return "non_pdf", row | {"url": url}
    with fitz.open(stream=bytes(raw), filetype="pdf") as pdf:
        first = " ".join(pdf[0].get_text().replace("\u00ad", "").split())
    head = re.search(rf"\b{HEADINGS[row['kind']]}\s*[–—-]\s*({MONTH})\s+(20\d{{2}})\b", first, re.I)
    clock = CLOCK.search(first[:700])
    release = row | {"url": url, "sha256": hashlib.sha256(raw).hexdigest(), "page": 1}
    if not (head and clock and "embargoed until" in first[:clock.start()].lower()):
        return "original_header_or_clock_missing", release | {"lead": first[:2800]}
    year, month = period(*head.groups())
    clock_year, clock_month = period(clock[2], clock[4])
    day = date(clock_year, clock_month, int(clock[3]))
    available = datetime.combine(day, time(8, 30), EASTERN)
    if (row["period"] != f"{year}-{month:02}" or (year, month) >= (day.year, day.month)
            or not date(2015, 1, 1) <= day <= date(2023, 12, 31)
            or clock[1].upper() not in {"ET", available.tzname()}):
        return "period_or_clock_mismatch", release | {"lead": first[:2800]}
    text = re.split(r"\bchart 1\b", first[head.end():][:5000], maxsplit=1, flags=re.I)[0]
    extract = extract_cpi if row["kind"] == "cpi" else extract_employment
    fields = extract(text, MONTHS[month - 1])
    if not fields:
        return "original_roles_missing", release | {"lead": first[:2900]}
    label = f"美国{year}年{month}月"
    value = label + "，".join(x["clause"] for x in fields) + "。"
    return "accepted", release | {"day": day.isoformat(), "available_at": available.isoformat(),
                                   "clock_excerpt": clock[0], "fields": fields, "text": value}


def collect(root):
    counts = Counter()
    verified, rejected = [], []
    with httpx.Client(follow_redirects=True, timeout=22) as client, ThreadPoolExecutor(6) as pool:
        indexes = list(pool.map(lambda pair: issue_index(client, *pair),
                                [(kind, decade) for kind in ARCHIVES for decade in ("2010s", "2020s")]))
        items = {key: row for listing in indexes for key, row in listing.items()}
        if not items:
            raise ValueError("The public FRASER decade indexes returned no original issue records")
        for i, (status, row) in enumerate(pool.map(lambda item: read_original(client, item), items.values()), 1):
            counts[status] += 1
            (verified if status == "accepted" else rejected).append(row | {"status": status})
            if i % 40 == 0:
                print(i, len(items), dict(counts), flush=True)
    write_json(root / "fr-verified-originals.json", verified)
    write_json(root / "fr-rejected-originals.json", rejected)
    return verified, rejected


def stage(root, tokenizer, verified, rejected):
    release_years, keys = defaultdict(list), set()
    budget = NativeBudget(tokenizer)
    for row, cost in zip(verified, budget.counts([r["text"] for r in verified]), strict=True):
        key = (row["kind"], row["period"])
        if key in keys:
            raise ValueError(f"Ambiguous duplicate period release {key}")
        keys.add(key)
        day = date.fromisoformat(row["day"])
        doc = dict(doc_version_id=f"{day.year}:" + hashlib.sha256(row["url"].encode()).hexdigest()[:32],
                   kind="news", published_local_day=day, available_at=datetime.fromisoformat(row["available_at"]),
                   source_url=row["url"], provider="FRASER-BLS-original-releases", publisher="美国劳工统计局",
                   title=row["title"], time_precision="minute", document_class="news")
        text = row["text"]
        evidence = [(text, fact_key(row["kind"], row["period"], text), False, cost, fact_importance(text, "news"))]
        piece = catalog_row(doc, None, None, evidence, budget, scope="other", topic="us_labor_prices",
                            targets=("CN",), age=12, heading=f"美国劳工统计局 · {day}")
        if piece:
            release_years[day.year].append(piece)
    target = root / "staged-fraser-bls"
    for year, rows in release_years.items():
        part = target / f"year={year}" / "part.parquet"
        part.parent.mkdir(parents=True, exist_ok=True)
        pq.write_table(pa.Table.from_pylist(rows, schema=FACTS), part, compression="zstd")
    report = dict(catalogued=len(verified) + len(rejected), accepted=len(verified),
                  counts=dict(Counter(r["status"] for r in rejected)),
                  per_series=dict(Counter(r["kind"] for r in verified)),
                  per_field=dict(Counter(v["field"] for r in verified for v in r["fields"])),
                  precise_release_clock=len(verified), archives={k: HOME + v for k, v in ARCHIVES.items()},
                  partitions=inventory(root, target) if release_years else None)
    write_json(root / "fraser-bls-receipt.json", report)
    print({k: v for k, v in report.items() if k != "partitions"}, flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--tokenizer", type=Path, required=True)
    parser.add_argument("--restage", action="store_true")
    args = parser.parse_args()
    args.root.mkdir(parents=True, exist_ok=True)
    if args.restage:
        rows = read_json(args.root / "fr-verified-originals.json"), read_json(args.root / "fr-rejected-originals.json")
    else:
        rows = collect(args.root)
    stage(args.root, args.tokenizer, *rows)
