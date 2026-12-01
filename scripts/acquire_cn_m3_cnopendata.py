"""Download bounded historical news slices from the documented CnOpenData endpoint."""

from __future__ import annotations

import argparse
import getpass
import gzip
import json
import re
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone
from datetime import time as midnight
from pathlib import Path
from threading import Event, Lock

import requests

ENDPOINT = "https://apiopendata.com/api/financial_website_news"
SHANGHAI = timezone(timedelta(hours=8))
VENDOR = "oriental_fortune_bk"
DATE_ID = re.compile(r"^(?:19|20)\d{16}$")


class AcquisitionError(RuntimeError):
    """A sanitized transport or API error."""


class RequestPace:
    def __init__(self, interval):
        self.interval = interval
        self.next_start = 0.
        self.lock = Lock()
        self.stopped = Event()

    def wait(self):
        while True:
            if self.stopped.is_set():
                raise AcquisitionError("Acquisition stopped before the next request")
            with self.lock:
                now = time.monotonic()
                delay = self.next_start - now
                if delay <= 0:
                    self.next_start = now + self.interval
                    return
            time.sleep(delay)

    def defer(self, seconds):
        with self.lock:
            self.next_start = max(self.next_start, time.monotonic() + seconds)


def day_bounds(day):
    start = datetime.combine(day, midnight.min, SHANGHAI)
    end = start + timedelta(days=1)
    return int(start.timestamp() * 1000), int(end.timestamp() * 1000) - 1


def fetch_page(session, day, page, page_size, pace):
    start, end = day_bounds(day)
    params = {"publishTime_start": start, "publishTime_end": end, "page": page, "pageSize": page_size}
    for attempt in range(5):
        pace.wait()
        try:
            with session.get(ENDPOINT, params=params, allow_redirects=False, timeout=(12, 55)) as reply:
                code = reply.status_code
                retry_after = reply.headers.get("Retry-After", "")
                try:
                    payload = reply.json()
                except ValueError:
                    payload = {}
        except requests.RequestException as exc:
            if attempt == 4:
                raise AcquisitionError(f"Transport error ({type(exc).__name__}) on {day} page {page}") from None
            time.sleep(min(15, 2 ** attempt))
            continue
        if not isinstance(payload, dict):
            raise AcquisitionError(f"Unexpected API schema on {day} page {page}")
        reason = payload.get("errorId") or payload.get("code")
        if code == 429 or str(reason) == "50001" or code in (502, 503, 504):
            if attempt == 4:
                raise AcquisitionError(f"Provider request limit or service error on {day} page {page} ({code}/{reason})")
            pace.defer(max(int(retry_after) if retry_after.isdigit() else 0, 2 ** (attempt + 1)))
            continue
        if code != 200 or payload.get("success") is not True:
            safe_reason = str(reason) if str(reason).isdigit() else "unspecified"
            raise AcquisitionError(f"API did not accept {day} page {page} (HTTP {code}, code {safe_reason})")
        rows = payload.get("data")
        if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
            raise AcquisitionError(f"Unexpected row structure on {day} page {page}")
        return rows
    raise AssertionError("The request loop ended unexpectedly")


def clean_row(row, day, stats):
    if row.get("webName") != VENDOR:
        stats["unknown_site"] += 1
        return None
    try:
        stamp = datetime.fromisoformat(row["publishTime"])
    except (KeyError, TypeError, ValueError):
        stats["bad_clock"] += 1
        return None
    if stamp.tzinfo is None or stamp.astimezone(SHANGHAI).date() != day:
        stats["outside_query_day"] += 1
        return None
    ref = str(row.get("news_id") or "")
    if not DATE_ID.fullmatch(ref):
        stats["unverified_id_shape"] += 1
        return None
    if not isinstance(row.get("title"), str) or not row["title"].strip():
        stats["missing_title"] += 1
        return None
    if not isinstance(row.get("content"), str) or len(row["content"].strip()) < 25:
        stats["missing_body"] += 1
        return None
    return {k: row.get(k) for k in ("news_id", "webName", "section", "title", "title_first",
                                    "title_last", "author", "publishTime", "content")}


def dates_between(first, last):
    for offset in range((last - first).days + 1):
        yield first + timedelta(days=offset)


def read_day(session, day, output, page_size, pace):
    name = day.isoformat()
    receipt = output / (name + ".json")
    target = output / (name + ".jsonl.gz")
    if receipt.exists():
        saved = json.loads(receipt.read_text(encoding="utf-8"))
        if not target.is_file() or target.stat().st_size != saved["bytes"]:
            raise AcquisitionError(f"Incomplete previously acquired day {name}")
        return saved["counts"]
    counts = Counter()
    seen, signatures = set(), set()
    temporary = target.with_suffix(".tmp")
    try:
        with gzip.open(temporary, "wt", encoding="utf-8", compresslevel=5) as stream:
            for page in range(1, 1001):
                rows = fetch_page(session, day, page, page_size, pace)
                counts["requests"] += 1
                counts["rows"] += len(rows)
                ids = tuple(str(row.get("news_id")) for row in rows)
                if ids and ids in signatures:
                    raise AcquisitionError(f"Pagination returned a repeated page for {day}")
                signatures.add(ids)
                for row in rows:
                    result = clean_row(row, day, counts)
                    if result is None:
                        continue
                    ident = (str(result["news_id"]), str(result["publishTime"]), result["content"])
                    if ident in seen:
                        counts["same_day_duplicate"] += 1
                        continue
                    seen.add(ident)
                    stream.write(json.dumps(result, ensure_ascii=False, separators=(",", ":")) + "\n")
                    counts["with_body_and_clock"] += 1
                if len(rows) < page_size:
                    break
            else:
                raise AcquisitionError(f"The full page limit was reached on {day}")
        temporary.replace(target)
        meta = {"day": name, "bytes": target.stat().st_size, "counts": counts}
        receipt.write_text(json.dumps(meta, ensure_ascii=False), encoding="utf-8")
        return counts
    finally:
        temporary.unlink(missing_ok=True)


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--from", dest="first", type=date.fromisoformat, required=True)
    p.add_argument("--through", type=date.fromisoformat, required=True)
    p.add_argument("--output", type=Path, required=True)
    p.add_argument("--page-size", type=int, default=1000, choices=range(1, 1001), metavar="1..1000")
    p.add_argument("--interval", type=float, default=0.45)
    p.add_argument("--workers", type=int, default=1, choices=range(1, 5))
    args = p.parse_args()
    if args.first > args.through or args.interval < 0:
        p.error("Invalid date range or request interval")
    args.output.mkdir(parents=True, exist_ok=True)
    secret = getpass.getpass("CnOpenData API key (input hidden): ").strip()
    if not secret:
        raise SystemExit("No credential received")
    pace = RequestPace(args.interval)

    def acquire(day):
        try:
            with requests.Session() as session:
                session.headers["Authorization"] = "Bearer " + secret
                return day, read_day(session, day, args.output, args.page_size, pace)
        except AcquisitionError:
            pace.stopped.set()
            raise

    try:
        with ThreadPoolExecutor(max_workers=args.workers) as pool:
            try:
                for n, (day, counts) in enumerate(pool.map(acquire, dates_between(args.first, args.through)), start=1):
                    if n <= 3 or n % 12 == 0:
                        print(day, dict(counts), flush=True)
            finally:
                pace.stopped.set()
    except AcquisitionError as exc:
        raise SystemExit(str(exc)) from None


if __name__ == "__main__":
    main()
