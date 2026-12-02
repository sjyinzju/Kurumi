
"""Restore boundaries only from original financial-table evidence in a sealed release."""

import hashlib
import re

from .cn_m3_semantics import numeric_marks
from .cn_text_sources import file_hash, read_json

_LAYOUT = re.compile(r"[\s|]+")
_GROUPED = re.compile(r"(?<![\d.,])\d{1,3}(?:,\d{3})+(?:\.\d+)?(?![\d.,])")
_CURRENCY = re.compile(r"单位[:：]\s*((?:万|亿)?元)\s*币种[:：]\s*人民币")
_AUDIT = re.compile(r"审计类型[:：]\s*(?=未经审计|已经审计|已审计)")
_LABELS = {
    "本报告期": "本期", "报告期期末": "报告期末", "报告期末": "期末",
    "上年年度末": "上年末", "本期金额": "本期", "上期金额": "上期",
}


def signed_restorations(release):
    """Read source-cell receipts only when their file is signed by the installed manifest."""
    manifest = read_json(release / "manifest.json")
    description = manifest.get("files", {}).get("quality.json")
    if not description:
        return {}
    path = release / "quality.json"
    if file_hash(path) != description["sha256"]:
        raise ValueError("The original financial-table review does not match its signature")
    report = read_json(path).get("inherited_periodic_table_review", {})
    sources = {}
    for row in report.get("restoration_receipts", ()):
        key = (row["doc_version_id"], row["ordinal"])
        cells = row["cells"]
        if (key in sources or not cells or not row["original_sha256"]
                or any(not cell.get("exact_cells_sha256") or not cell.get("source_row_sha256") for cell in cells)):
            raise ValueError(f"Missing or ambiguous PDF cells for {key}")
        sources[key] = row
    return sources


def restored_part(before, original):
    """Keep the exact source numbers and restore only their observed cell boundaries."""
    if before == original or _LAYOUT.sub("", before) != _LAYOUT.sub("", original):
        return None
    corrected = _GROUPED.sub(lambda m: m[0].replace(",", ""), original)
    corrected = _CURRENCY.sub(lambda m: "单位：人民币" + m[1], _AUDIT.sub("", corrected))
    for full, short in _LABELS.items():
        corrected = corrected.replace(full, short)
    return corrected if numeric_marks(corrected) == numeric_marks(original) else None


def original_repair_matches(document, ordinal, before, after, sources):
    source = sources.get((document["doc_version_id"], ordinal))
    return (source is not None and document["kind"] == "announcement" and document["document_class"] == "periodic"
            and source["original_source"] == document["source_url"]
            and restored_part(before, source["restored_text"]) == after)


def part_sha256(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()
