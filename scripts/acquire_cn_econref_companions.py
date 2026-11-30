"""Resume dated ECONREF boards named in already verified original articles."""

from __future__ import annotations

import argparse
import json
import re
import unicodedata
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import date
from pathlib import Path
from urllib.parse import urlsplit

from kurumi.cn_text_sources import (Capture, ECONREF_SOURCE, acquire_bodies, now, other_paper_scope,
                                    read_json, record_key, scope_row, sha, soup, write_json)
from kurumi.cn_text_store import text_quality

PAGE = re.compile(r"^第([A-Z]?)(\d+)版")
CONTINUATION = re.compile(r"^\(\s*(下转|上接)\s*第\s*([A-Z]?)([一二三四五六七八九十零\d]+)\s*版\s*\)$")
NUMERALS = {text: number for number, text in enumerate("零一二三四五六七八九")}
PRIORITY = (2024, 2025, 2026, 2023, 2022, 2021, 2020, 2019, 2018, 2017, 2016, 2015)
PROVIDER = "ECONREF-edition"


def page_number(digits):
    if digits.isdecimal():
        return int(digits)
    if digits in NUMERALS:
        return NUMERALS[digits]
    if digits.count("十") == 1:
        tens, ones = digits.split("十")
        if (not tens or tens in NUMERALS) and (not ones or ones in NUMERALS):
            return 10 * NUMERALS.get(tens, 1) + NUMERALS.get(ones, 0)
    return None


def continuation(mark):
    if (match := CONTINUATION.fullmatch(unicodedata.normalize("NFKC", mark))) and (page := page_number(match[3])):
        return match[1], match[2], page
    return None


def printed_scopes(capture, start, end):
    for path in sorted((capture.root / "scopes" / ECONREF_SOURCE).glob("sections-*.json")):
        day = date.fromisoformat(path.name[9:19])
        if start <= day <= end:
            contents = read_json(path)
            if contents["pagination_complete"]:
                yield day, contents


def unresolved_boards(capture, start, end):
    directory = capture.root / "bodies" / ECONREF_SOURCE
    wanted = defaultdict(set)
    indexed = defaultdict(set)
    unread = defaultdict(set)
    processed = set()
    for day, scope in printed_scopes(capture, start, end):
        for row in scope["records"]:
            key = record_key(row)
            receipt_path = directory / f"{key}.json"
            exists = receipt_path.is_file()
            if page := PAGE.match(row["section"]):
                indexed[day].add(int(page[2]))
                if not exists:
                    unread[day].add(int(page[2]))
            if not exists or key in processed:
                continue
            processed.add(key)
            if not (raw := read_json(receipt_path).get("raw_hash")):
                continue
            item = capture.texts.original(raw)
            if not item or item["parse_status"] != "partial":
                continue
            for mark in item.get("metadata", {}).get("edition_continuation_markers", ()):
                if (destination := continuation(mark)) and destination[0] == "下转":
                    wanted[day].add(destination[2])
    return {day: pending for day in wanted if (pending := wanted[day] - (indexed[day] - unread[day]))}


def board_contains(capture, row, receipt, day):
    if not receipt or not receipt.get("raw_ref"):
        return False
    book = urlsplit(receipt["url"])
    article = urlsplit(row["source_url"])
    directory = f"/www/pages/webpage2009/html/{day:%Y-%m}/{day:%d}/"
    if (book.hostname != "dz.jjckb.cn" or article.hostname != book.hostname
            or not book.path.startswith(directory) or not article.path.startswith(directory)):
        return False
    expected = article.path.rsplit("/", 1)[-1]
    try:
        anchors = soup(capture, receipt).select("a[href]")
    except (OSError, ValueError):
        return False
    return any(urlsplit(a["href"]).path.rsplit("/", 1)[-1] == expected and
               a.get_text(" ", strip=True) == row["title"] for a in anchors)


def recovered_pairs(capture, start, end, counts):
    issues = defaultdict(dict)
    witnesses = {}
    conflicting = set()
    for day, scope in printed_scopes(capture, start, end):
        for request in scope["requests"]:
            if request.get("query_status") == "ok" and request.get("raw_hash"):
                witnesses[request["raw_hash"]] = request
        for row in scope["records"]:
            url = row["source_url"]
            previous = issues[day].get(url)
            if previous and previous["section"] != row["section"]:
                conflicting.add(url)
            issues[day][url] = row
    for day, rows in issues.items():
        editions = defaultdict(set)
        incomplete = set()
        links = defaultdict(list)
        for url, row in rows.items():
            board = PAGE.match(row["section"])
            if not board:
                continue
            here = int(board[2])
            editions[here].add(board[1])
            path = capture.root / "bodies" / ECONREF_SOURCE / f"{record_key(row)}.json"
            if url in conflicting or not path.is_file() or not (raw := read_json(path).get("raw_hash")):
                incomplete.add(here)
                continue
            item = capture.texts.original(raw)
            if not item or item["parse_status"] not in ("ok", "partial"):
                incomplete.add(here)
                continue
            if item["parse_status"] == "partial":
                marks = item.get("metadata", {}).get("edition_continuation_markers", ())
                if len(marks) == 1 and (found := continuation(marks[0])):
                    direction, edition, there = found
                    links[direction, here, there].append((row, item, marks[0], edition))
                else:
                    incomplete.add(here)

        for (direction, first, last), leaders in links.items():
            if direction != "下转":
                continue
            tails = links.get(("上接", last, first), ())
            if (len(leaders) != 1 or len(tails) != 1 or first in incomplete or last in incomplete
                    or len(editions[first]) != 1 or len(editions[last]) != 1 or first == last):
                counts["unresolved_pairs"] += len(leaders)
                continue
            a, b = leaders[0], tails[0]
            if ((a[3] and a[3] not in editions[last]) or (b[3] and b[3] not in editions[first])
                    or a[0]["published_raw"] != day.isoformat() or b[0]["published_raw"] != day.isoformat()):
                counts["different_edition"] += 1
                continue
            try:
                head, tail = (capture.texts.read(part[1]["body_hash"]).strip() for part in (a, b))
            except (OSError, ValueError):
                counts["unreadable_text_receipt"] += 1
                continue
            if not head.endswith(a[2]) or not (b[0]["title"].startswith(b[2]) or tail.startswith(b[2])):
                counts["unresolved_part_boundary"] += 1
                continue
            head, tail = head.removesuffix(a[2]).rstrip(), tail.removeprefix(b[2]).lstrip()
            if not all(re.search(r"[。！？][”’」』）)]*$", part) for part in (head, tail)):
                counts["unresolved_part_boundary"] += 1
                continue
            phrases = {m[i:i+7] for m in re.findall(r"[\u3400-\u9fff]{7,}", a[0]["title"] + "\n" + head)
                       for i in range(len(m)-6) if m[i:i+7] in tail}
            if not phrases:
                counts["insufficient_shared_excerpt"] += 1
                continue
            if not all(board_contains(capture, part[0], witnesses.get(part[0]["index_hash"]), day) for part in (a, b)):
                counts["unverified_board_link"] += 1
                continue
            counts["paired"] += 1
            yield day, a[0], head + "\n\n" + tail, [
                dict(url=part[0]["source_url"], original_sha256=part[1]["raw_hash"], body_sha256=part[1]["body_hash"])
                for part in (a, b)], sorted(phrases)


def save_printed_article(capture, day, front, body, parts, phrases):
    publication = dict(edition_date=day.isoformat(), ordered_printed_pages=parts, kind="two verified newspaper article pages")
    payload = json.dumps(publication, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
    digest = sha(payload)
    if text_quality(body, front["title"]) != "ok":
        return "insufficient_text"
    stamp = now()
    record = front | dict(provider=PROVIDER, source_doc_id=front["source_url"].rsplit("/",1)[-1],
                          time_evidence="reciprocal references on verified same-day printed edition pages",
                          index_ref=None, index_hash=digest, retrieved_at=stamp)
    claim = capture.root / "bodies" / PROVIDER / (record_key(record) + ".json")
    scope_key = f"verified-paper-pair-{day}-{digest[:12]}"
    proof = publication | {"shared_page_phrases": phrases, "bundle_manifest_sha256": digest}
    stored = capture.texts.original(digest)
    if not stored:
        stored = capture.texts.register_html(digest, body, "ok", "cn-edition-two-page.v1", {"printed_reconstruction": proof},
                                             raw_file_state="not_retained", raw_media="publisher_edition_bundle")
    if stored["parse_status"] != "ok" or capture.texts.read(stored["body_hash"]) != body:
        raise ValueError("Restored print text differs from its verified page text")
    if claim.is_file() and read_json(claim).get("raw_hash") == digest:
        for key in (scope_key, f"verified-paper-pair-{day}"):
            scope = capture.scope(PROVIDER, key)
            if scope.is_file() and record["source_url"] in {item["source_url"] for item in read_json(scope)["records"]}:
                return "verified_before"
    proof = stored.get("metadata", {}).get("printed_reconstruction", proof)
    source = dict(source=PROVIDER, url=record["source_url"], query_status="ok", raw_ref=None,
                  raw_hash=digest, raw_bytes=len(payload), raw_media="publisher_edition_bundle",
                  retrieved_at=stamp, component_review=proof)
    write_json(claim, source)
    write_json(capture.scope(PROVIDER, scope_key),
               scope_row(PROVIDER, "news", scope_key, day, day, "ok", [source], [record]))
    return "recovered"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--capture", type=Path, required=True)
    parser.add_argument("--prior-capture", type=Path)
    parser.add_argument("--start", type=date.fromisoformat, required=True)
    parser.add_argument("--end", type=date.fromisoformat, required=True)
    parser.add_argument("--interval", type=float, default=.58)
    parser.add_argument("--workers", type=int, default=3, choices=range(1, 5))
    parser.add_argument("--reconcile-known-editions", action="store_true")
    args = parser.parse_args()
    if args.start > args.end or args.interval < .15:
        parser.error("use a valid interval and nonempty date range")
    capture = Capture(args.capture.resolve(), args.interval, args.prior_capture)
    if args.reconcile_known_editions:
        counts = Counter()
        for pair in recovered_pairs(capture, args.start, args.end, counts):
            state = save_printed_article(capture, *pair)
            counts[state] += 1
            if state == "recovered":
                print(pair[0], pair[1]["title"], len(pair[2]), flush=True)
        print(dict(counts), flush=True)
        return
    scope_queue = unresolved_boards(capture, args.start, args.end)
    print("Dated editions with missing companion boards", len(scope_queue),
          "distinct boards", sum(map(len, scope_queue.values())), flush=True)
    rank = {year: number for number, year in enumerate(PRIORITY)}

    def acquire(item):
        day, pages = item
        pattern = re.compile(r"^第[A-Z]?0*(?:" + "|".join(map(str, sorted(pages))) + r")版")
        scope = other_paper_scope(capture, day, pattern, ECONREF_SOURCE)
        count, success = acquire_bodies(capture, scope, args.workers)
        print(day.isoformat(), sorted(pages), scope["query_status"], scope["returned_count"], count, success, flush=True)

    with ThreadPoolExecutor(max_workers=2) as pool:
        for _ in pool.map(acquire, sorted(scope_queue.items(), key=lambda item: (rank.get(item[0].year, 99), item[0]))):
            pass


if __name__ == "__main__":
    main()
