
import json

import pytest

from kurumi.cn_m3_periodic_cells import original_repair_matches, restored_part, signed_restorations
from kurumi.cn_m3_semantics import numeric_marks
from kurumi.cn_text_sources import file_hash

BEFORE = "单位：元 币种：人民币\n本报告期|上年同期|同比增减\n总资产|1,234.561,111.22|11.10"
SOURCE = "单位：元 币种：人民币\n本报告期|上年同期|同比增减\n总资产|1,234.56|1,111.22|11.10"
CORRECTED = "单位：人民币元\n本期|上年同期|同比增减\n总资产|1234.56|1111.22|11.10"
DOCUMENT = {"doc_version_id": "2018:case", "kind": "announcement", "document_class": "periodic",
            "source_url": "https://example.org/report.pdf"}


def test_original_table_boundaries_are_recovered_without_altering_cells():
    assert restored_part(BEFORE, SOURCE) == CORRECTED
    assert numeric_marks(CORRECTED) == numeric_marks(SOURCE) != numeric_marks(BEFORE)
    assert restored_part(BEFORE, SOURCE.replace("11.10", "11.11")) is None
    assert restored_part(BEFORE, SOURCE.replace("同期", "期末")) is None


def test_exact_pdf_document_and_slot_required():
    receipts = {("2018:case", 1): {"original_source": DOCUMENT["source_url"], "restored_text": SOURCE}}
    assert original_repair_matches(DOCUMENT, 1, BEFORE, CORRECTED, receipts)
    assert not original_repair_matches(DOCUMENT, 0, BEFORE, CORRECTED, receipts)
    assert not original_repair_matches(DOCUMENT | {"source_url": "https://example.org/other.pdf"},
                                       1, BEFORE, CORRECTED, receipts)
    assert not original_repair_matches(DOCUMENT, 1, BEFORE, CORRECTED.replace("11.10", "11.11"), receipts)


def test_tampered_source_cell_receipt_cannot_authorize_numeric_change(tmp_path):
    receipt = tmp_path / "quality.json"
    receipt.write_text("{}", encoding="utf-8")
    manifest = tmp_path / "manifest.json"
    manifest.write_text(json.dumps({"files": {"quality.json": {"sha256": file_hash(receipt)}}}), encoding="utf-8")
    assert not signed_restorations(tmp_path)
    receipt.write_text('{"untrusted":"replacement"}', encoding="utf-8")
    with pytest.raises(ValueError, match="signature"):
        signed_restorations(tmp_path)
