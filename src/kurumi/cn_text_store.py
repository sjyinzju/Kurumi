"""Content-addressed text and extraction receipts for news and disclosures."""

from __future__ import annotations

import gzip
import re
import subprocess
import threading
import unicodedata
from collections import Counter
from pathlib import Path

from .cn_text_sources import atomic, file_hash, read_json, sha, write_json

PDF_TEXT_VERSION = "pdf-all-pages-text.v2"
PDF_LOCK = threading.Lock()  # PyMuPDF extraction must not run concurrently in capture threads.
LETTERS = re.compile(r"[\u3400-\u9fffA-Za-z]")
BROKEN = re.compile(r"\ufffd|[\ue000-\uf8ff]")
UNREADABLE_PDF = re.compile(r"syntax error|format error|cannot find (?:object|xobject)|cannot decode", re.I)
TABLE_HEADER = re.compile(r"单位|币种|本期|上期|上年|报告期|项目|附注|人民币|美元")
PAGE_NUMBER = re.compile(r"^\s*第\s*\d+\s*页(?:\s*共\s*\d+\s*页)?\s*$")


def text_quality(body, title=""):
    if not body:
        return "insufficient_text"
    plain = "".join(body[:12000].split())
    if (len(plain) < 34 or len(LETTERS.findall(plain[:500])) < 18
            or (title and plain.strip("。.!！") == "".join(title.split()).strip("。.!！"))):
        return "insufficient_text"
    if len(BROKEN.findall(plain)) > max(4, len(plain) // 50):
        return "garbled_text"
    return "ok"


def clean_pages(pages):
    lines = [page.split("\n") for page in pages]
    margins = [set(x.strip() for x in page[:3] + page[-4:] if x.strip()) for page in lines]
    repeated = Counter(x for page in margins for x in page)
    output = []
    for number, page in enumerate(lines):
        output.append("\n".join(line.rstrip() for i, line in enumerate(page) if not (
            (i < 3 or i >= len(page) - 4) and (
                PAGE_NUMBER.fullmatch(line) or (number and repeated[line.strip()] >= 3
                and len(line.strip()) <= 100 and LETTERS.search(line) and not TABLE_HEADER.search(line))
            )
        )).strip())
    return "\f".join(output)


def readable_pdf_ranges(body, receipt):
    """Return contiguous, page-aligned ranges certified by a partial PDF receipt."""
    pages = body.split("\f")
    uncertain = receipt.get("unverified_pages") or ()
    if (receipt.get("raw_media") != "pdf" or receipt.get("pages") != len(pages) or not uncertain
            or any(type(number) is not int or not 1 <= number <= len(pages) for number in uncertain)):
        return ()
    blocked = set(uncertain)
    ranges = []
    offset = start = 0
    first = 1
    for number, page in enumerate(pages, 1):
        if number in blocked:
            if first < number:
                ranges.append((start, offset - 1, first))
            start, first = offset + len(page) + 1, number + 1
        offset += len(page) + 1
    if first <= len(pages):
        ranges.append((start, len(body), first))
    return tuple((lo, hi, page) for lo, hi, page in ranges if hi > lo)


def ocr_page(page, command):
    pixmap = page.get_pixmap(dpi=175, alpha=False)
    result = subprocess.run(command, input=pixmap.tobytes("png"), capture_output=True,
                            timeout=45, check=True)
    return result.stdout.decode("utf-8").strip()


def extract_pdf(payload, *, cached=None, ocr=None):
    """Keep every page and record missing or unverified OCR pages explicitly."""
    import pymupdf

    try:
        # Page-level warnings remain in the receipt. Avoid duplicating them in acquisition logs.
        pymupdf.TOOLS.mupdf_display_errors(False)
        pymupdf.TOOLS.mupdf_warnings(reset=True)
        opened = pymupdf.open(payload) if isinstance(payload, Path) else pymupdf.open(stream=payload, filetype="pdf")
        with opened as document:
            if document.needs_pass or not document.page_count:
                return "", "pdf_parse_failed", {"failure_reason": "encrypted_or_empty_pdf"}
            prior = cached.split("\f") if cached else []
            use_prior = len(prior) == document.page_count and text_quality(cached) == "ok"
            pages = []
            uncertain = []
            recognized = []
            damaged = []
            for number, page in enumerate(document, 1):
                text = prior[number - 1] if use_prior else page.get_text(sort=True)
                if text_quality(text) != "ok" and any(
                    (image["bbox"][2] - image["bbox"][0]) * (image["bbox"][3] - image["bbox"][1])
                    > 0.22 * page.rect.get_area() for image in page.get_image_info()
                ):
                    uncertain.append(number)
                    if ocr:
                        try:
                            converted = ocr_page(page, ocr)
                        except (OSError, subprocess.SubprocessError, UnicodeError):
                            converted = ""
                        if text_quality(converted) == "ok":
                            text = converted
                            recognized.append(number)
                elif BROKEN.search(text) and text_quality(text) == "garbled_text":
                    uncertain.append(number)
                if UNREADABLE_PDF.search(pymupdf.TOOLS.mupdf_warnings(reset=True)):
                    damaged.append(number)
                pages.append(text.replace("\x00", "").replace("\r\n", "\n").replace("\r", "\n"))
    except (OSError, ValueError, RuntimeError) as exc:
        return "", "pdf_parse_failed", {"failure_reason": type(exc).__name__}
    body = unicodedata.normalize("NFC", clean_pages(pages))
    status = text_quality(body)
    uncertain = sorted(set(uncertain) | set(damaged))
    if uncertain and status == "ok":
        status = "partial"
    return body, status, {
        "pages": len(pages), "unverified_pages": uncertain, "ocr_pages": recognized,
        "parser_warning_pages": damaged,
        "method": "verified_cached_layout" if use_prior else "pymupdf_sorted_layout",
        "failure_reason": "unverified_page_content" if uncertain else None if status == "ok" else status,
    }


class TextStore:
    def __init__(self, root: Path):
        self.root = Path(root).resolve()

    def body_path(self, digest):
        return self.root / "body" / digest[:2] / (digest + ".txt.gz")

    def put(self, body):
        payload = body.encode("utf-8")
        digest = sha(payload)
        path = self.body_path(digest)
        if not path.is_file():
            atomic(path, gzip.compress(payload, compresslevel=3, mtime=0))
        return digest

    def read(self, digest):
        payload = gzip.decompress(self.body_path(digest).read_bytes())
        if sha(payload) != digest or not payload.strip():
            raise ValueError(f"Invalid full-text object {digest}")
        return payload.decode("utf-8")

    def original_path(self, digest):
        return self.root / "originals" / digest[:2] / (digest + ".json")

    def original(self, digest):
        path = self.original_path(digest)
        if path.is_file():
            receipt = read_json(path)
            if receipt["raw_hash"] != digest:
                raise ValueError(f"Invalid original receipt {digest}")
            return receipt
        return None

    def register_pdf(self, payload, *, cached=None, ocr=None, raw_file_state="not_retained"):
        if isinstance(payload, Path):
            digest, size = file_hash(payload), payload.stat().st_size
        else:
            digest, size = sha(payload), len(payload)
        with PDF_LOCK:
            previous = self.original(digest)
            if previous and (previous["parse_status"] == "ok" or
                             previous["parse_status"] == "partial" and ocr is None):
                try:
                    self.read(previous["body_hash"])
                except (OSError, ValueError):
                    self.body_path(previous["body_hash"]).unlink(missing_ok=True)
                else:
                    return previous
            body, status, evidence = extract_pdf(payload, cached=cached, ocr=ocr)
        receipt = dict(evidence, raw_hash=digest, raw_bytes=size, raw_media="pdf",
                       raw_file_state=raw_file_state, parser=PDF_TEXT_VERSION, parse_status=status,
                       body_hash=self.put(body) if status in {"ok", "partial"} else None)
        if receipt["body_hash"]:
            self.read(receipt["body_hash"])
        write_json(self.original_path(digest), receipt)
        return receipt

    def register_html(self, raw_hash, body, status, parser, metadata, *,
                      raw_file_state="source_archive", raw_media="html"):
        previous = self.original(raw_hash)
        if previous and previous["parse_status"] == "ok" and previous["parser"] == parser:
            try:
                self.read(previous["body_hash"])
            except (OSError, ValueError):
                pass
            else:
                return previous
        receipt = dict(raw_hash=raw_hash, raw_media=raw_media, raw_file_state=raw_file_state,
                       parser=parser, parse_status=status, metadata=metadata,
                       body_hash=self.put(body) if status in {"ok", "partial"} else None)
        if receipt["body_hash"]:
            self.read(receipt["body_hash"])
        write_json(self.original_path(raw_hash), receipt)
        return receipt


def register_captured_pdf(root, payload):
    return TextStore(root).register_pdf(payload)
