"""Resumable source captures. Receipts describe the exact declared query or archive scope."""

from __future__ import annotations

import argparse
import gzip
import hashlib
import html
import json
import os
import re
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from urllib.parse import urljoin, urlsplit

import requests

from .cn_disclosures import ANNOUNCEMENTS, ARCHIVE, _failure, _session, history_query
from .cn_pit import LOCAL

VERSION = "cn-text-sources.v1"
NBS = "https://www.stats.gov.cn/sj/zxfb/"
PAPER = "https://paper.cnstock.com/"
STCN_MOBILE = "https://wapepaper.stcn.com/json/"
CNINFO = "CNINFO"
PAPER_SOURCE = "CNSTOCK-paper"
STCN_SOURCE = "STCN-paper"
CS_SOURCE = "CS-paper"
ZQRB_SOURCE = "ZQRB-paper"
ECONREF_SOURCE = "ECONREF-paper"
CNFIN_SOURCE = "CNFIN-news"
CNFIN_ARTICLE = re.compile(r"/(gs-lb|cy-lb|dz-lb)/detail/(\d{8})/(\d+)_1\.html")
YICAI_SOURCE = "Yicai-paper"
YICAI_ARTICLE = re.compile(r"/epaper/m/(\d{6}/\d{2})/content_(\d+)\.html")
NBS_SOURCE = "NBS"
CNINFO_PAGE_SIZE = 30
# The public site resets out-of-range pages. Detect repetition as well as reported totals.
CNINFO_PAGE_LIMIT = 90
EXCHANGES = {"SSE": ("sse", "sh"), "SZSE": ("szse", "sz"), "BSE": ("bse", "bj")}
PAPER_SECTION = re.compile(r"(?:^|[：:·])\s*(?:公司与产经|公司|上市公司|产经|产业|市场|财经新闻)(?:\s|$|[·／/])")
STCN_SECTION = re.compile(r"^第[A-Z]\d{3}版(?:公司(?:[0-9]+|动态|新闻|纵横|观察)?|上市公司\S*|"
                          r"产业|产经|市场|财经新闻)(?:$|[·／/])")
COMPANY_SECTION = re.compile(r"版[：:]\s*(?:公司|上市公司|行业|产业|产经|市场|财经要闻)")
ECONREF_SECTION = re.compile(r"版[：:]\s*(?:公司|上市公司|资本|机构|产业|产经|行业|汽车|互联网|证券|金融|财经|封面)")
SIGNIFICANT_ANNOUNCEMENT = re.compile(
    r"业绩(?:预告|快报)|签订.{0,14}合同|重大合同|中标|投产|停产|"
    r"重组|并购|资产收购|控制权|实际控制人.{0,12}变更|"
    r"发行.{0,12}(?:股份|可转债)|募集资金.{0,12}完成|回购|利润分配|"
    r"增持|减持|质押|诉讼|仲裁|处罚|立案|违约|逾期|计提减值|"
    r"风险警示|终止上市|退市|停牌|复牌|订单|股权转让|资产处置|担保|冻结|解禁|"
    r"资金占用|问询|审计意见|经营数据|事故|许可证|复产|产能|合同.{0,12}(?:终止|解除)"
)
PAPER_BOARD = re.compile(r"node_\d+\.htm$")
PAPER_ARTICLE = re.compile(r"(?:^|/)content_\d+(?:_\d+)?\.htm$")
NBS_ARTICLE = re.compile(r"/sj/zxfb/20\d{4}/t20\d{6}_\d+\.html$")
PDF_PATH = re.compile(r"finalpage/(\d{4}-\d{2}-\d{2})/(\d+)\.pdf$", re.I)


def sha(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()


def file_hash(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def atomic(path: Path, data: bytes):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f"{path.name}.{os.getpid()}.{threading.get_ident()}.part")
    try:
        temporary.write_bytes(data)
        for delay in (0.02, 0.08, 0.25, None):
            try:
                temporary.replace(path)
                break
            except PermissionError:
                if os.name != "nt" or delay is None:
                    raise
                time.sleep(delay)
    finally:
        temporary.unlink(missing_ok=True)


def write_json(path: Path, value):
    atomic(path, json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode())


def read_json(path: Path):
    for delay in (0.025, 0.075, 0.225, 0.675, None):
        try:
            data = path.read_bytes()
        except PermissionError:
            if os.name != "nt" or delay is None:
                raise
            time.sleep(delay)
        else:
            return json.loads(data)


def now() -> str:
    return datetime.now(UTC).isoformat()


def days(start: date, end: date):
    while start <= end:
        yield start
        start += timedelta(days=1)


def months(start: date, end: date):
    while start <= end:
        following = (start.replace(day=28) + timedelta(days=4)).replace(day=1)
        yield start, min(end, following - timedelta(days=1))
        start = following


class Capture:
    def __init__(self, root: Path, interval: float = 0.25, prior: Path | None = None, *, text_store=None,
                 retry_failed=False, pdf_executor=None):
        from .cn_text_store import TextStore

        self.root = root
        self.interval = interval
        self.prior = prior
        self.texts = TextStore(text_store or root.parent / "texts")
        self.retry_failed = retry_failed
        self.pdf_executor = pdf_executor
        self._next_request = {}
        self._host_cooldown = {}
        self._lock = threading.Lock()

    def raw(self, data: bytes, extension: str) -> dict:
        if extension == "pdf" or data.startswith(b"%PDF-"):
            return {"raw_ref": None, **self.texts.register_pdf(data)}
        digest = sha(data)
        name = f"raw/{digest[:2]}/{digest}.{extension}.gz"
        destination = self.root / name
        if not destination.is_file():
            atomic(destination, gzip.compress(data, compresslevel=3, mtime=0))
        return {"raw_ref": name, "raw_hash": digest, "raw_bytes": len(data)}

    def read(self, receipt: dict) -> bytes:
        path = self.root / receipt["raw_ref"]
        data = path.read_bytes()
        if path.suffix == ".gz":
            data = gzip.decompress(data)
        if sha(data) != receipt["raw_hash"]:
            raise ValueError(f"Source SHA-256 mismatch: {path}")
        return data

    def reusable(self, receipt, title=""):
        if receipt["query_status"] != "ok":
            return False
        original = self.texts.original(receipt["raw_hash"]) if receipt.get("raw_hash") else None
        if original:
            if original["parse_status"] not in {"ok", "partial"}:
                return False
            try:
                body = self.texts.read(original["body_hash"])
            except (OSError, ValueError):
                return False
            if original["parse_status"] == "partial":
                if receipt.get("source") in (ECONREF_SOURCE, YICAI_SOURCE) and original.get("metadata", {}).get(
                        "edition_continuation_markers"):
                    return not self.retry_failed
                from .cn_text_store import readable_pdf_ranges

                return not self.retry_failed and bool(readable_pdf_ranges(body, original))
            if not title:
                return True
            from .cn_text_store import text_quality

            return text_quality(body, title) == "ok"
        if not receipt.get("raw_ref") or not (self.root / receipt["raw_ref"]).is_file():
            return False
        if receipt["source"] == NBS_SOURCE and NBS_ARTICLE.fullmatch(urlsplit(receipt["url"]).path):
            return b"Please enable JavaScript and refresh the page." not in self.read(receipt)
        return True

    def _pace(self, url):
        host = urlsplit(url).hostname
        while True:
            with self._lock:
                now_mono = time.monotonic()
                start = max(self._next_request.get(host, now_mono), self._host_cooldown.get(host, now_mono))
                if start <= now_mono:
                    self._next_request[host] = now_mono + self.interval
                    return
            time.sleep(start - now_mono)

    def pdf_response(self, response):
        chunks = response.iter_content(chunk_size=1024 * 1024)
        memory = bytearray()
        for chunk in chunks:
            memory.extend(chunk)
            if len(memory) >= 5 and not memory.startswith(b"%PDF-"):
                if re.search(rb"<title>\s*Page Verification\s*</title>", memory[:1024], re.I):
                    raise ValueError("publisher_javascript_gate")
                raise ValueError("invalid_pdf_response")
            if len(memory) >= 8 * 1024 * 1024:
                with tempfile.TemporaryDirectory(prefix="kurumi-pdf-") as spill:
                    path = Path(spill) / "document.pdf"
                    with path.open("wb") as stream:
                        stream.write(memory)
                        for chunk in chunks:
                            stream.write(chunk)
                    return {"raw_ref": None, **self.register_pdf(path)}
        if not memory.startswith(b"%PDF-"):
            raise ValueError("invalid_pdf_response")
        return {"raw_ref": None, **self.register_pdf(bytes(memory))}

    def register_pdf(self, payload):
        if self.pdf_executor is None:
            return self.texts.register_pdf(payload)
        from .cn_text_store import register_captured_pdf

        return self.pdf_executor.submit(register_captured_pdf, self.texts.root, payload).result()

    def fetch(self, source: str, url: str, extension="html", *, data=None, document=None, params=None,
              json_data=None, referer=None) -> dict:
        document_title = document["title"] if document else ""
        request_identity = [VERSION, url, data]
        if params is not None or json_data is not None:
            request_identity.extend((params, json_data))
        request_key = sha(json.dumps(request_identity, sort_keys=True).encode())
        relative = Path("requests") / source / request_key[:2] / (request_key + ".json")
        path = self.root / relative
        previous = read_json(path) if path.is_file() else None
        if previous:
            if self.reusable(previous, document_title):
                return previous
            if not self.retry_failed and (previous["query_status"] != "ok" or previous.get("raw_media")) and (
                datetime.now(UTC) - datetime.fromisoformat(previous["retrieved_at"]) < timedelta(minutes=30)
            ):
                return previous
        if self.prior and (old_path := self.prior / relative).is_file():
            old = read_json(old_path)
            if old.get("raw_ref"):
                old["raw_ref"] = str((self.prior / old["raw_ref"]).resolve())
            if self.reusable(old, document_title):
                return old
        parameters = data if data is not None else params if params is not None else json_data
        receipt = {"source": source, "url": url, "parameters": parameters, "retrieved_at": now()}
        if previous and previous.get("raw_ref"):
            receipt["previous_raw_ref"] = previous["raw_ref"]
        for attempt in range(2):
            self._pace(url)
            try:
                # Same transport and archive as cn_disclosures. Keep retries bounded for broad acquisition.
                transport = _session() if source != NBS_SOURCE else requests
                fixed_url = source in (ECONREF_SOURCE, CNFIN_SOURCE, YICAI_SOURCE)
                with transport.request("POST" if data is not None or json_data is not None else "GET", url,
                                       data=data, params=params, json=json_data,
                                       headers={"Referer": referer} if referer else None,
                                       stream=extension == "pdf", timeout=(8, 22),
                                       **({"allow_redirects": False} if fixed_url else {})) as response:
                    response.raise_for_status()
                    resolved_url = response.url
                    if fixed_url and (resolved_url != url or response.is_redirect):
                        raise ValueError("publisher_edition_redirect")
                    challenge = False
                    if extension == "pdf":
                        stored = self.pdf_response(response)
                    else:
                        payload = response.content
                        expected = {"json": dict, "json-list": list}.get(extension)
                        decoded = response.json() if expected is not None else None
                        if expected is not None and not isinstance(decoded, expected):
                            raise ValueError("invalid_json_response")
                        challenge = source == NBS_SOURCE and b"Please enable JavaScript and refresh the page." in payload
                        if document is not None:
                            from .cn_text_corpus import parsed_html

                            digest = sha(payload)
                            stored = {"raw_ref": None, "raw_hash": digest, "raw_media": extension,
                                      "raw_bytes": len(payload)}
                            if not challenge:
                                if extension == "json":
                                    article = decoded
                                    if (str(article.get("nsid")) != str(document["source_doc_id"])
                                            or article.get("pubtime") != document["published_raw"]
                                            or not isinstance(article.get("content"), str)):
                                        raise ValueError("mobile_article_identity_mismatch")
                                    payload = ("<div class='tc_con'>" + article["content"] + "</div>").encode()
                                parsed_html(document, self, stored | {"retrieved_at": receipt["retrieved_at"]},
                                            payload=payload)
                        else:
                            stored = self.raw(payload, "json" if extension == "json-list" else extension)
            except (requests.RequestException, ValueError) as exc:
                reason = _failure(exc) if isinstance(exc, requests.RequestException) else (
                    str(exc) if str(exc) in {"invalid_pdf_response", "invalid_json_response", "publisher_javascript_gate",
                                           "publisher_edition_redirect",
                                           "mobile_article_identity_mismatch"} else type(exc).__name__)
                status = exc.response.status_code if isinstance(exc, requests.HTTPError) else None
                receipt.update(query_status="permission_denied" if status in (401, 403) else "failed",
                               failure_reason=reason, retrieved_at=now())
                if status == 429:
                    retry = response.headers.get("Retry-After", "")
                    with self._lock:
                        self._host_cooldown[urlsplit(url).hostname] = time.monotonic() + (
                            int(retry) if retry.isdecimal() else 30)
                    break
                if (status and status < 500) or reason in {
                    "publisher_javascript_gate", "invalid_pdf_response", "publisher_edition_redirect",
                }:
                    break
                if attempt == 0:
                    time.sleep(1)
                continue
            receipt.update(query_status="failed" if challenge else "ok", retrieved_at=now(),
                           response_url=resolved_url, **stored)
            if challenge:
                receipt["failure_reason"] = "publisher_javascript_gate"
            break
        write_json(path, receipt)
        return receipt

    def scope(self, source, key):
        return self.root / "scopes" / source / f"{key}.json"


def scope_row(source, kind, key, start, end, status, receipts, records, *, complete=False, reason=None):
    return dict(source=source, kind=kind, scope_key=key, start_at=start.isoformat(), end_at=end.isoformat(),
                query_status=status, pagination_complete=complete, returned_count=len(records),
                failure_reason=reason, requests=receipts, records=records, observed_at=now())


def cninfo_record(row: dict, exchange: str, receipt: dict):
    item_id = str(row.get("announcementId") or "")
    attachment = row.get("adjunctUrl") or ""
    if attachment.startswith(ARCHIVE):
        attachment = attachment[len(ARCHIVE):]
    match = PDF_PATH.fullmatch(attachment)
    raw_time = row.get("announcementTime")
    published = None
    try:
        if raw_time is not None:
            stamp = datetime.fromtimestamp(int(raw_time) / 1_000, LOCAL)
            # Source uses midnight for date-only rows. Require consistency with archive day.
            if match is None or stamp.date() == date.fromisoformat(match[1]):
                published = stamp.date().isoformat() if not (stamp.hour or stamp.minute or stamp.second) else (
                    stamp.isoformat())
    except (ValueError, TypeError, OverflowError, OSError):
        pass
    title = html.unescape(re.sub(r"<[^>]+>", "", row.get("announcementTitle") or ""))
    return dict(kind="announcement", provider=CNINFO, publisher=row.get("secName") or None,
                source_doc_id=item_id or None, source_url=ARCHIVE + attachment if match else None,
                title=title, published_raw=published, provider_time=str(raw_time) if raw_time is not None else None,
                time_evidence="CNINFO original archived attachment and announcementTime" if published else None,
                symbol=str(row.get("secCode") or ""), exchange=exchange, org_id=row.get("orgId"),
                declared_size_kib=row.get("adjunctSize"), index_ref=receipt.get("raw_ref"),
                index_hash=receipt.get("raw_hash"), retrieved_at=receipt["retrieved_at"],
                index_day=match[1] if match else None)


def cninfo_scope(capture, exchange, start, end, *, category="", search="", symbol=None, org_id=None,
                 max_pages=CNINFO_PAGE_LIMIT, historical_symbols=None):
    column, plate = EXCHANGES[exchange]
    identity = (symbol or plate) + "-" + sha(f"{category}|{search}|{org_id or ''}".encode())[:10]
    key = f"{exchange}-{identity}-{start}-{end}"
    path = capture.scope(CNINFO, key)
    if path.is_file():
        saved = read_json(path)
        if saved["pagination_complete"]:
            return saved
        if saved["query_status"] == "split" and all(
            (capture.scope(CNINFO, child).is_file() and
             read_json(capture.scope(CNINFO, child))["pagination_complete"])
            for child in saved.get("shards", ())
        ):
            return saved
    seen = {}
    receipts = []
    expected = None
    complete = False
    reason = None
    for page in range(1, max_pages + 1):
        query = history_query(column, start, end, page, plate=plate,
                              stock=f"{symbol},{org_id}" if org_id else "",
                              search=symbol if symbol and not org_id else search, category=category)
        fetched = capture.fetch(CNINFO, ANNOUNCEMENTS, "json", data=query)
        receipts.append({k: v for k, v in fetched.items() if k != "source"})
        if fetched["query_status"] != "ok":
            reason = fetched["failure_reason"]
            break
        data = json.loads(capture.read(fetched))
        rows = data.get("announcements")
        total = data.get("totalAnnouncement")
        if not isinstance(total, int) or not isinstance(data.get("hasMore"), bool) or (
            rows is None and total != 0
        ) or (rows is not None and not isinstance(rows, list)):
            reason = "unrecognized_response"
            break
        if expected is not None and expected != total:
            reason = "changing_total"
            break
        expected = total
        prior_count = len(seen)
        for row in rows or ():
            item = cninfo_record(row, exchange, fetched)
            if item["source_doc_id"]:
                seen[(item["source_doc_id"], item["symbol"])] = item
        overflow = expected > max_pages * CNINFO_PAGE_SIZE
        reset = page > 1 and len(seen) == prior_count
        # On a single crowded day use the effective symbols in the frozen security master.
        if (overflow or reset) and (start < end or overflow and not symbol and historical_symbols is not None and not search):
            if start < end:
                mid = start + (end - start) // 2
                child = [(start, mid, symbol, org_id), (mid + timedelta(days=1), end, symbol, org_id)]
            else:
                child = [(start, end, code, None) for code in historical_symbols(exchange, start)]
            shards = [cninfo_scope(capture, exchange, lo, hi, category=category, search=search,
                                   symbol=code, org_id=oid, max_pages=max_pages,
                                   historical_symbols=historical_symbols)["scope_key"]
                      for lo, hi, code, oid in child]
            result = scope_row(CNINFO, "announcement", key, start, end, "split", receipts, list(seen.values()),
                               reason="duplicate_or_reset_page" if reset else "query exceeds public pagination capacity")
            result.update(shards=shards, provider_total=expected, category=category, search=search,
                          exchange=exchange, symbol=symbol)
            write_json(path, result)
            return result
        if not data.get("hasMore"):
            complete = len(seen) == expected
            reason = None if complete else "pagination_count_mismatch"
            break
        if not rows:
            reason = "empty_page_before_end"
            break
        if reset:
            reason = "duplicate_or_reset_page"
            break
    else:
        reason = "public_page_limit"
    records = [row for row in seen.values() if not symbol or row["symbol"] == symbol]
    status = ("ok" if records else "empty") if complete else (
        "partial" if records else receipts[-1]["query_status"] if receipts[-1]["query_status"] != "ok" else "failed")
    result = scope_row(CNINFO, "announcement", key, start, end, status, receipts, records, complete=complete,
                       reason=reason)
    result.update(provider_total=expected, exchange=exchange, category=category, search=search, symbol=symbol)
    write_json(path, result)
    return result


def soup(capture, receipt):
    from bs4 import BeautifulSoup

    return BeautifulSoup(capture.read(receipt), "html.parser")


def paper_scope(capture, day, sections=PAPER_SECTION):
    base = f"{PAPER}html/{day:%Y-%m}/{day:%d}/"
    key = f"sections-{day}-{sha(sections.pattern.encode())[:8]}"
    path = capture.scope(PAPER_SOURCE, key)
    if path.is_file() and (saved := read_json(path))["pagination_complete"]:
        return saved
    front = capture.fetch(PAPER_SOURCE, base + "node_700.htm")
    receipts = [front]
    records = {}
    complete = False
    reason = front.get("failure_reason")
    if front["query_status"] == "ok":
        root = soup(capture, front)
        boards = {
            urljoin(base, link["href"]): link.get_text(" ", strip=True)
            for link in root.select("a[href]")
            if PAPER_BOARD.search(link["href"]) and urljoin(base, link["href"]).startswith(base)
        }
        complete = bool(boards)
        reason = None if boards else "edition_navigation_missing"
        for url, name in sorted(boards.items()):
            if not sections.search(name):
                continue
            board = capture.fetch(PAPER_SOURCE, url)
            receipts.append(board)
            if board["query_status"] != "ok":
                complete = False
                reason = board.get("failure_reason")
                continue
            anchors = {
                urljoin(base, a["href"]): a.get_text(" ", strip=True)
                for a in soup(capture, board).select("a[href]")
                if PAPER_ARTICLE.search(a["href"]) and urljoin(base, a["href"]).startswith(base)
                and a.get_text(" ", strip=True)
            }
            if not anchors:
                complete = False
                reason = "board_article_links_missing"
            for source_url, title in anchors.items():
                records[source_url] = dict(kind="news", provider=PAPER_SOURCE, publisher="上海证券报",
                    source_doc_id=urlsplit(source_url).path, source_url=source_url, title=title,
                    published_raw=day.isoformat(), time_evidence="dated original Shanghai Securities News edition",
                    section=name, index_ref=board["raw_ref"], index_hash=board["raw_hash"],
                    retrieved_at=board["retrieved_at"])
    status = ("ok" if records else "empty") if complete else ("partial" if records else "failed")
    result = scope_row(PAPER_SOURCE, "news", key, day, day, status, receipts, list(records.values()),
                       complete=complete, reason=reason)
    write_json(path, result)
    return result


def stcn_boards(root):
    boards = []
    for board in root.select("#listWrap .area"):
        label = board.select_one("h2 a[href]")
        if label:
            boards.append((label.get_text(" ", strip=True), board.select("li a[href]")))
    if not boards:
        # Both the dated modern edition and the legacy navigation list articles after each board label.
        for link in root.select("#webtree a[href]"):
            href, label = link["href"], link.get_text(" ", strip=True)
            if re.fullmatch(r"(?:\./)?node_(?:[A-Z])?\d+\.html?", href) and re.match(r"第[A-Z]\d{3}版", label):
                boards.append((label, []))
            elif boards and re.search(r"(?:^|/)content_\d+\.html?$", href):
                boards[-1][1].append(link)
    return boards


def stcn_scope(capture, day, sections=STCN_SECTION):
    legacy = f"https://epaper.stcn.com/paper/zqsb/html/{day:%Y-%m}/{day:%d}/node_2.htm"
    modern = f"https://epaper.stcn.com/col/{day:%Y%m}/{day:%d}/node_A001.html"
    key = f"sections-{day}-{sha(sections.pattern.encode())[:8]}"
    path = capture.scope(STCN_SOURCE, key)
    if path.is_file() and (saved := read_json(path))["pagination_complete"]:
        return saved
    receipts = []
    boards = []
    for target in ((modern, legacy) if day.year >= 2023 else (legacy,)):
        front = capture.fetch(STCN_SOURCE, target)
        receipts.append(front)
        if front["query_status"] == "ok":
            boards = stcn_boards(soup(capture, front))
            if boards:
                break
    records = {}
    complete = bool(boards)
    reason = None if boards else front.get("failure_reason") or "edition_navigation_missing"
    dated_prefixes = (f"/con/{day:%Y%m}/{day:%d}/", urlsplit(legacy).path.rsplit("/", 1)[0] + "/")
    for title, links in boards:
        if not sections.search(re.sub(r"\s+", "", title)):
            continue
        count = 0
        for article in links:
            link = urljoin(target, article["href"])
            location = urlsplit(link)
            if (location.hostname != "epaper.stcn.com" or not location.path.startswith(dated_prefixes)
                    or not re.search(r"/content_\d+\.html?$", location.path) or not article.get_text(strip=True)):
                continue
            records[link] = dict(kind="news", provider=STCN_SOURCE, publisher="证券时报",
                source_doc_id=location.path, source_url=link,
                title=article.get_text(" ", strip=True), section=title,
                published_raw=day.isoformat(), time_evidence="dated original Securities Times edition",
                index_ref=front["raw_ref"], index_hash=front["raw_hash"], retrieved_at=front["retrieved_at"])
            count += 1
        if not count:
            complete, reason = False, "board_article_links_missing"
    status = ("ok" if records else "empty") if complete else ("partial" if records else "failed")
    result = scope_row(STCN_SOURCE, "news", key, day, day, status, receipts, list(records.values()),
                       complete=complete, reason=reason)
    write_json(path, result)
    return result


def stcn_mobile_scope(capture, day, sections=STCN_SECTION):
    key = f"mobile-sections-{day}-{sha(sections.pattern.encode())[:8]}"
    path = capture.scope(STCN_SOURCE, key)
    if path.is_file() and (saved := read_json(path))["pagination_complete"]:
        return saved
    archive = capture.fetch(STCN_SOURCE, f"{STCN_MOBILE}date/{day:%Y-%m}.json", "json-list")
    receipts = [archive]
    published = json.loads(capture.read(archive)) if archive["query_status"] == "ok" else None
    records = {}
    reason = None
    if published and day.isoformat() not in published and all(
            isinstance(value, str) and value.startswith(f"{day:%Y-%m}-") for value in published):
        complete = True
    else:
        front = capture.fetch(STCN_SOURCE, f"{STCN_MOBILE}{day}/allpages.json", "json-list")
        receipts.append(front)
        boards = json.loads(capture.read(front)) if front["query_status"] == "ok" else []
        complete = bool(boards) and all(b.get("pagedate") == str(day) for b in boards)
        reason = None if complete else front.get("failure_reason") or "edition_navigation_missing"
        groups = {}
        for i, board in enumerate(boards):
            label = f"第{board.get('pagenumber', '')}版{board.get('pagename', '')}"
            if board.get("pagedate") == str(day) and sections.search(re.sub(r"\s+", "", label)):
                groups.setdefault(i // 100 + 1, set()).add(board["pageid"])
        for page, wanted in groups.items():
            index = capture.fetch(STCN_SOURCE, f"{STCN_MOBILE}{day}/page_{page}.json", "json-list")
            receipts.append(index)
            observed = set()
            if index["query_status"] == "ok":
                for board in json.loads(capture.read(index)):
                    if board.get("pageid") not in wanted or board.get("pagedate") != str(day):
                        continue
                    for item in board.get("list") or ():
                        identifier = str(item.get("nsid") or "")
                        title = (item.get("title") or "").strip()
                        published = item.get("pubtime")
                        try:
                            article_day = date.fromisoformat(published or "")
                        except (TypeError, ValueError):
                            continue
                        if (not identifier.isdecimal() or not title or published != article_day.isoformat()
                                or article_day < day
                                or item.get("url") != f"{day}/{identifier}.json"):
                            continue
                        observed.add(board["pageid"])
                        records[identifier] = dict(kind="news", provider=STCN_SOURCE, publisher="证券时报",
                            source_doc_id=identifier, source_url=STCN_MOBILE + item["url"], title=title,
                            published_raw=published, time_evidence="official mobile edition and exact article publication date",
                            section=f"第{board['pagenumber']}版{board['pagename']}", index_ref=index["raw_ref"],
                            index_hash=index["raw_hash"], retrieved_at=index["retrieved_at"])
            if observed != wanted:
                complete, reason = False, index.get("failure_reason") or "board_article_links_missing"
    status = ("ok" if records else "empty") if complete else ("partial" if records else "failed")
    through = max((date.fromisoformat(row["published_raw"]) for row in records.values()), default=day)
    result = scope_row(STCN_SOURCE, "news", key, day, through, status, receipts, list(records.values()),
                       complete=complete, reason=reason)
    write_json(path, result)
    return result


def other_paper_scope(capture, day, sections, source):
    if source == CS_SOURCE:
        base = f"https://epaper.cs.com.cn/zgzqb/html/{day:%Y-%m}/{day:%d}/"
        entry, publisher = "node_tc.htm", "中国证券报"
        board_pattern = re.compile(r"nbs\.D110000zgzqb_([A-Z]\d+)\.htm$")
        title_pattern = re.compile(r"nw\.D110000zgzqb_\d{8}_\d+-([A-Z]\d+)\.htm$")
    else:
        archive, publisher = (("http://dz.jjckb.cn/www/pages/webpage2009/html/", "经济参考报")
                              if source == ECONREF_SOURCE else ("http://epaper.zqrb.cn/html/", "证券日报"))
        base = f"{archive}{day:%Y-%m}/{day:%d}/"
        entry = "node_2.htm"
        board_pattern, title_pattern = PAPER_BOARD, PAPER_ARTICLE
    key = f"sections-{day}-{sha(sections.pattern.encode())[:8]}"
    path = capture.scope(source, key)
    if path.is_file() and (saved := read_json(path))["pagination_complete"]:
        return saved
    front = capture.fetch(source, base + entry)
    receipts = [front]
    # Older China Securities Journal editions expose the same dated inventory under node_17.
    if source == CS_SOURCE and day.year <= 2018 and (front["query_status"] != "ok"
            or b"nbs.D110000zgzqb_" not in capture.read(front)):
        legacy = capture.fetch(source, base + "node_17.htm")
        receipts.append(legacy)
        if legacy["query_status"] == "ok":
            front = legacy
    records = {}
    complete = False
    reason = front.get("failure_reason")
    if front["query_status"] == "ok":
        root = soup(capture, front)
        navigation = root.select("#pgn a[href]" if source == ZQRB_SOURCE else "a[href]")
        boards = {a["href"]: a.get_text(" ", strip=True) for a in navigation
                  if board_pattern.search(urlsplit(a["href"]).path) and a.get_text(strip=True).startswith("第")}
        complete = bool(boards)
        if not complete:
            reason = "edition_navigation_missing"
        for label_url, name in boards.items():
            if not sections.search(name):
                continue
            if source == CS_SOURCE:
                board = front
                identifier = board_pattern.search(urlsplit(label_url).path)[1]
                anchors = [a for a in navigation if (match := title_pattern.search(urlsplit(a["href"]).path))
                           and match[1] == identifier]
            else:
                board = capture.fetch(source, urljoin(base, label_url))
                receipts.append(board)
                selector = "a[href]" if source == ECONREF_SOURCE else "#pgt a[href]"
                anchors = soup(capture, board).select(selector) if board["query_status"] == "ok" else ()
            kept = False
            for article in anchors:
                href = urlsplit(article["href"]).path
                link = urljoin(base, href)
                if not title_pattern.search(href) or not link.startswith(base) or not article.get_text(strip=True):
                    continue
                records[link] = dict(kind="news", provider=source, publisher=publisher,
                    source_doc_id=urlsplit(link).path, source_url=link, title=article.get_text(" ", strip=True),
                    section=name, published_raw=day.isoformat(), time_evidence="dated publisher newspaper edition",
                    index_ref=board["raw_ref"], index_hash=board["raw_hash"], retrieved_at=board["retrieved_at"])
                kept = True
            if not kept:
                complete, reason = False, board.get("failure_reason") or "board_article_links_missing"
    status = ("ok" if records else "empty") if complete else ("partial" if records else "failed")
    result = scope_row(source, "news", key, day, day, status, receipts, list(records.values()),
                       complete=complete, reason=reason)
    write_json(path, result)
    return result


def nbs_scopes(capture, start, end, workers):
    def fetch_page(page):
        key = f"data-releases-{page:03d}"
        path = capture.scope(NBS_SOURCE, key)
        if path.is_file() and (saved := read_json(path))["pagination_complete"]:
            return saved
        page_url = NBS + (f"index_{page}.html" if page else "")
        response = capture.fetch(NBS_SOURCE, page_url)
        records = {}
        page_count = None
        if response["query_status"] == "ok":
            data = capture.read(response)
            match = re.search(rb'createPageHTML\(\s*(\d+)\s*,\s*(\d+)\s*,\s*"index"', data)
            if match and int(match[2]) == page:
                page_count = int(match[1])
            root = soup(capture, response)
            for tag in root.select("a[href]"):
                url = urljoin(page_url, tag["href"])
                title = tag.get("title") or tag.get_text(" ", strip=True)
                if not title or not url.startswith(NBS) or not NBS_ARTICLE.fullmatch(urlsplit(url).path):
                    continue
                existing = records.get(url)
                if not existing or len(title) > len(existing["title"]):
                    records[url] = dict(kind="news", news_scope="macro", provider=NBS_SOURCE,
                        publisher="国家统计局", source_doc_id=urlsplit(url).path, source_url=url, title=title,
                        index_ref=response["raw_ref"], index_hash=response["raw_hash"],
                        retrieved_at=response["retrieved_at"])
        complete = bool(page_count and records)
        result = scope_row(NBS_SOURCE, "news", key, start, end, "ok" if complete else "failed", [response],
                           list(records.values()), complete=complete,
                           reason=None if complete else response.get("failure_reason", "archive_pagination_missing"))
        result["archive_page_count"] = page_count
        write_json(path, result)
        return result

    first = fetch_page(0)
    yield first
    if first["archive_page_count"]:
        with ThreadPoolExecutor(max_workers=workers) as pool:
            yield from pool.map(fetch_page, range(1, first["archive_page_count"]))


def record_key(row):
    return sha(json.dumps([row["provider"], row["source_doc_id"], row["source_url"], row.get("published_raw")],
                          ensure_ascii=False).encode())


def body_receipt(capture, row, source):
    url = row["source_url"]
    if not url:
        return None
    path = capture.root / "bodies" / source / (record_key(row) + ".json")
    title = row["title"]
    if path.is_file() and capture.reusable(saved := read_json(path), title):
        return saved
    if capture.prior:
        earlier = capture.prior / path.relative_to(capture.root)
        if earlier.is_file():
            saved = read_json(earlier)
            if saved.get("raw_ref"):
                saved["raw_ref"] = (capture.prior / saved["raw_ref"]).as_posix()
            if capture.reusable(saved, title):
                write_json(path, saved)
                return saved
    extension = "pdf" if row["kind"] == "announcement" else "json" if url.startswith(STCN_MOBILE) else "html"
    receipt = capture.fetch(source, url, extension, document=row)
    write_json(path, receipt)
    return receipt


def acquire_bodies(capture, scope, workers, *, title_filter=None, max_pdf_kib=None):
    candidates = [
        row for row in scope["records"]
        if row["source_url"] and (title_filter is None or title_filter.search(row.get("title", "")))
        and (max_pdf_kib is None or not row.get("declared_size_kib") or int(row["declared_size_kib"]) <= max_pdf_kib)
    ]
    with ThreadPoolExecutor(max_workers=workers) as pool:
        receipts = list(pool.map(lambda row: body_receipt(capture, row, scope["source"]), candidates))
    return len(candidates), sum(r is not None and r["query_status"] == "ok" for r in receipts)


def security_symbols(path):
    import pyarrow.parquet as pq

    records = pq.read_table(path).to_pylist()

    def active_symbols(exchange, day):
        symbols = set()
        for row in records:
            if row["exchange"] != exchange or not (
                (row["listing_date"] or date.min) <= day <= (row["delisting_date"] or date.max)
            ):
                continue
            ts_code = row["prior_code"] if (
                row["prior_code"] and row["code_switch_date"] and day < row["code_switch_date"]
            ) else row["ts_code"]
            if ts_code:
                symbols.add(ts_code.split(".", 1)[0])
        return sorted(symbols)
    return active_symbols


def acquisition_main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", choices=(CNINFO, PAPER_SOURCE, STCN_SOURCE, CS_SOURCE, ZQRB_SOURCE, ECONREF_SOURCE, NBS_SOURCE))
    parser.add_argument("--capture", type=Path, required=True)
    parser.add_argument("--prior-capture", type=Path)
    parser.add_argument("--start", required=True, type=date.fromisoformat)
    parser.add_argument("--end", required=True, type=date.fromisoformat)
    parser.add_argument("--workers", type=int, choices=range(1, 5), default=3)
    parser.add_argument("--interval", type=float, default=0.25)
    parser.add_argument("--skip-bodies", action="store_true")
    parser.add_argument("--directory-bodies", action="store_true",
                        help="Fetch prioritized originals already identified in CNINFO directory partitions")
    parser.add_argument("--exchange", choices=EXCHANGES, action="append")
    parser.add_argument("--security-history", type=Path, help="Frozen security history for over-limit daily queries")
    parser.add_argument("--category", default="")
    parser.add_argument("--search", default="")
    parser.add_argument("--body-title")
    parser.add_argument("--max-pdf-kib", type=int)
    parser.add_argument("--text-store", type=Path)
    parser.add_argument("--retry-failed", action="store_true", help="Revisit unresolved fetch or parse results")
    parser.add_argument("--sections")
    parser.add_argument("--mobile-editions", action="store_true", help="Use the Securities Times official mobile archive")
    parser.add_argument("--dates", type=Path, help="Optional explicit archive-edition date list")
    parser.add_argument("--parallel-scopes", type=int, choices=range(1, 9), default=1)
    parser.add_argument("--interleave-years", action="store_true", help="Visit every year before advancing within each year")
    args = parser.parse_args()
    if args.interval < 0.15 or args.start > args.end:
        parser.error("use a valid interval and nonempty date range")
    if args.directory_bodies and (args.source != CNINFO or args.skip_bodies):
        parser.error("directory-bodies requires CNINFO and connects completed partitions to original files")
    capture = Capture(args.capture, args.interval, args.prior_capture, text_store=args.text_store,
                      retry_failed=args.retry_failed)
    title_filter = re.compile(args.body_title) if args.body_title else None
    if args.source == NBS_SOURCE:
        scopes = nbs_scopes(capture, args.start, args.end, args.workers)
    elif args.source in (PAPER_SOURCE, STCN_SOURCE, CS_SOURCE, ZQRB_SOURCE, ECONREF_SOURCE):
        editions = list(days(args.start, args.end))
        if args.dates:
            editions = [day for day in sorted({date.fromisoformat(line) for line in
                        args.dates.read_text(encoding="utf-8-sig").splitlines() if line.strip()})
                        if args.start <= day <= args.end]
        default = {PAPER_SOURCE: PAPER_SECTION, STCN_SOURCE: STCN_SECTION,
                   ECONREF_SOURCE: ECONREF_SECTION}.get(args.source, COMPANY_SECTION)
        sections = re.compile(args.sections) if args.sections else default
        if args.interleave_years:
            editions.sort(key=lambda d: (d.month, d.day, d.year))
        scopes = editions

        def get_scope(day):
            if args.source == PAPER_SOURCE:
                return paper_scope(capture, day, sections)
            if args.source == STCN_SOURCE:
                directory = stcn_mobile_scope if args.mobile_editions else stcn_scope
                return directory(capture, day, sections)
            return other_paper_scope(capture, day, sections, args.source)
    elif args.directory_bodies:
        entries = []
        for path in capture.root.glob("scopes/CNINFO/*.json"):
            scope = read_json(path)
            if (scope["records"] and (not args.exchange or scope.get("exchange") in args.exchange)
                    and not any(scope.get(k) for k in ("category", "search", "symbol"))
                    and str(args.start) <= scope["start_at"] and scope["end_at"] <= str(args.end)):
                entries.append((scope["end_at"], path))
        scopes = [path for _, path in sorted(entries, reverse=True)]

        def get_scope(path):
            return read_json(path)
    else:
        history = security_symbols(args.security_history) if args.security_history else None
        scopes = [(venue, lo, hi) for lo, hi in months(args.start, args.end) for venue in args.exchange or EXCHANGES]
        if args.interleave_years:
            scopes.sort(key=lambda item: (item[1].month, item[1].day, item[1].year))
        def get_scope(item):
            return cninfo_scope(capture, *item, category=args.category, search=args.search,
                                historical_symbols=history)
    def finish(scope):
        if scope["query_status"] == "split":
            for key in scope["shards"]:
                finish(read_json(capture.scope(scope["source"], key)))
        if not args.skip_bodies:
            count, success = acquire_bodies(capture, scope, args.workers, title_filter=title_filter,
                                            max_pdf_kib=args.max_pdf_kib)
            print(scope["scope_key"], scope["query_status"], scope["returned_count"], count, success, flush=True)
        else:
            print(scope["scope_key"], scope["query_status"], scope["returned_count"], flush=True)
    if args.source == NBS_SOURCE:
        for item in scopes:
            finish(item)
    else:
        with ThreadPoolExecutor(max_workers=args.parallel_scopes) as pool:
            for _ in pool.map(lambda key: finish(get_scope(key)), scopes):
                pass


if __name__ == "__main__":
    acquisition_main()
