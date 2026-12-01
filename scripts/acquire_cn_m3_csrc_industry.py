"""Collect the regulator's dated quarterly company industry classification releases."""

from __future__ import annotations

import argparse
import hashlib
import json
import re
from datetime import date
from pathlib import Path
from urllib.parse import urljoin, urlsplit

import requests
from bs4 import BeautifulSoup

ROOT = "https://www.csrc.gov.cn/csrc/c100103/"
LISTS = ("common_list.shtml", "common_list_2.shtml")
QUARTER = re.compile(r"(20\d{2})\s*年\s*(?:第\s*)?([1-4一二三四])\s*季度.*?上市公司行业分类结果")
PUBLISHED = re.compile(r"20\d{2}-\d{2}-\d{2}")
EXTENSIONS = {".pdf", ".xlsx", ".xls", ".doc", ".docx"}


def read(session, url):
    if urlsplit(url).hostname != "www.csrc.gov.cn":
        raise ValueError(f"Outside the regulator site: {url}")
    response = session.get(url, timeout=25)
    response.raise_for_status()
    if urlsplit(response.url).hostname != "www.csrc.gov.cn":
        raise ValueError(f"Unexpected source redirect for {url}")
    return response.content


def posts(session):
    result = {}
    for index in LISTS:
        listing = urljoin(ROOT, index)
        soup = BeautifulSoup(read(session, listing), "html.parser")
        for tag in soup.select("a[href]"):
            title = tag.get_text(" ", strip=True)
            date_match = PUBLISHED.search(tag.parent.get_text(" ", strip=True))
            match = QUARTER.search(title)
            if not match or not date_match:
                continue
            year, q = match.groups()
            quarter = int(q) if q.isdigit() else "一二三四".index(q) + 1
            key = f"{year}Q{quarter}"
            if not "2014Q3" <= key <= "2021Q3":
                continue
            item = {"quarter": key, "listing": listing, "source": urljoin(listing, tag["href"]),
                    "published_date": date.fromisoformat(date_match[0]).isoformat(), "title": title}
            if key in result and result[key] != item:
                raise ValueError(f"Multiple posting candidates for {key}")
            result[key] = item
    expected = [f"{year}Q{q}" for year in range(2014, 2022) for q in range(1, 5)
                if "2014Q3" <= f"{year}Q{q}" <= "2021Q3"]
    if sorted(result) != expected:
        raise ValueError(f"Unexpected missing quarter list: {sorted(set(expected) - result.keys())}")
    return [result[key] for key in expected]


def attachments(session, page):
    body = read(session, page["source"])
    soup = BeautifulSoup(body, "html.parser")
    title = soup.title.get_text(" ", strip=True) if soup.title else ""
    if "上市公司行业分类结果" not in title:
        raise ValueError("Quarter landing title could not be confirmed")
    rendered_days = [m[0] for tag in soup.select("p.fl")
                     if (m := PUBLISHED.search(tag.get_text(" ", strip=True)))]
    if rendered_days != [page["published_date"]]:
        raise ValueError(f"Public listing and visible source date differ: {rendered_days}")
    clock = [tag["content"] for tag in soup.select("meta[content]")
             if str(tag.get("name", "")).strip().lower() in {"pubdate", "publishdate", "publishedtime"}]
    links = {}
    for tag in soup.select("a[href]"):
        url = urljoin(page["source"], tag["href"])
        path = urlsplit(url).path
        if urlsplit(url).hostname == "www.csrc.gov.cn" and Path(path).suffix.lower() in EXTENSIONS:
            links[url] = tag.get_text(" ", strip=True) or tag.get("title")
    return hashlib.sha256(body).hexdigest(), clock, links


def valid_attachment(payload, suffix):
    if suffix == ".pdf":
        return payload.startswith(b"%PDF-")
    if suffix in {".xlsx", ".docx"}:
        return payload.startswith(b"PK\x03\x04")
    return payload.startswith(b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1")


def resume_verified(directory, receipt):
    if not receipt.is_file():
        return set()
    rows = [json.loads(line) for line in receipt.read_text(encoding="utf-8").splitlines() if line]
    verified = set()
    for row in rows:
        if row["status"] != "verified" or not row["attachments"]:
            continue
        for attachment in row["attachments"]:
            path = directory / Path(attachment["file"]).name
            if not path.is_file() or hashlib.sha256(path.read_bytes()).hexdigest() != attachment["sha256"]:
                break
        else:
            verified.add(row["quarter"])
    return verified


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("destination", type=Path)
    args = cli.parse_args()
    args.destination.mkdir(parents=True, exist_ok=True)
    output = args.destination / "receipt.jsonl"
    verified = resume_verified(args.destination, output)
    with requests.Session() as session, output.open("a", encoding="utf-8") as receipt:
        session.headers.update({"User-Agent": "Mozilla/5.0", "Accept-Language": "zh-CN"})
        for page in posts(session):
            key = page["quarter"]
            if key in verified:
                continue
            try:
                page_hash, clock, links = attachments(session, page)
                found = []
                if not links:
                    raise ValueError("No downloadable tabular attachment on the original page")
                for seq, (url, title) in enumerate(links.items(), 1):
                    suffix = Path(urlsplit(url).path).suffix.lower()
                    payload = read(session, url)
                    if not valid_attachment(payload, suffix):
                        raise ValueError(f"Unexpected {suffix} attachment signature")
                    destination = args.destination / (f"{key}-{seq}{suffix}")
                    temp = destination.with_suffix(destination.suffix + ".tmp")
                    temp.write_bytes(payload)
                    temp.replace(destination)
                    found.append(dict(url=url, title=title, file=destination.name, bytes=len(payload),
                                      sha256=hashlib.sha256(payload).hexdigest()))
                result = dict(page, status="verified", primary_page_sha256=page_hash,
                              date_basis="matching visible date and official listing", html_meta_clock=clock,
                              attachments=found)
            except (ValueError, requests.RequestException) as exc:
                result = dict(page, status="unresolved", error=str(exc))
            receipt.write(json.dumps(result, ensure_ascii=False) + "\n")
            receipt.flush()
            print(key, result["status"], [(a["file"], a["bytes"]) for a in result.get("attachments", ())],
                  result.get("error", ""), flush=True)


if __name__ == "__main__":
    main()
