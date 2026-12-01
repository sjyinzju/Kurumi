import os
from datetime import date, datetime, timezone
from decimal import Decimal

import pytest

from kurumi.cn_m3_semantics import (
    compact_language,
    event_identity,
    material_identity,
    numeric_marks,
    reduce_repeated_context,
)
from kurumi.cn_m3_text_index import duplicate_in_rendered_snapshot, rendered_financial_fact
from kurumi.text_dataset import NumericTextDataset
from kurumi.text_input import nonduplicate_news_parts


def test_compact_contract_preserves_money_and_condition():
    original = ("根据双方签署的合同约定，公司将会陆续完成交付，12亿元收入的确认仍需依据"
                "具体交付情况及客户验收，预计2024年12月交付。")
    shortened = compact_language(original)
    assert len(shortened) < len(original)
    assert numeric_marks(original) == numeric_marks(shortened)
    assert all(term in shortened for term in ("双方", "仍取决于", "客户验收", "预计"))


def test_matching_financial_paraphrase_preserves_time_issuer_and_status():
    d = {"issuer_id": "CN-one", "scope": "company", "document_class": "news", "title": "公司财务情况",
         "topic": "news", "targets": [], "published_local_day": date(2024, 7, 31), "event_thread": None,
         "is_update": False, "version_group": "actual-news-release"}
    original = "公司归属于上市公司股东的净利润与上年同期相比增加12.30%。"
    revised = "公司归母净利润同比增长12.3%。"
    key = material_identity(d, original, "old")
    assert key == material_identity(d, revised, "new")
    assert key != material_identity(d, revised.replace("增长", "下降"), "other")
    assert key != material_identity(d, "预计" + revised, "forecast")
    assert key != material_identity(d | {"issuer_id": "CN-two"}, revised, "new")
    assert key != material_identity(d | {"published_local_day": date(2024, 8, 1)}, revised, "another_day")
    assert event_identity(d, original) == event_identity(d, revised)
    assert nonduplicate_news_parts({"evidence_keys": ["new"], "semantic_keys": [key]}, (0,), {key}) is None


def test_quarter_end_balance_only_if_same_currency_vintage_and_rendered_precision():
    quarterly = {"kind": "announcement", "document_class": "periodic", "title": "2024年第一季度报告"}
    fact = rendered_financial_fact(quarterly, "报告期末总资产为1.25亿元。")
    cutoff = datetime(2024, 4, 30, 8, tzinfo=timezone.utc)
    snapshot = {"issuer_id": "issuer", "available_at": cutoff, "fiscal_period_end": date(2024, 3, 31),
                "reporting_currency": "CNY", "assets": 125_000_000.0}
    assert fact == ("assets", date(2024, 3, 31), Decimal("125000000"))
    assert duplicate_in_rendered_snapshot(fact, snapshot, "issuer", cutoff)
    assert not duplicate_in_rendered_snapshot(fact, snapshot, "other", cutoff)
    assert not duplicate_in_rendered_snapshot(fact, snapshot | {"reporting_currency": "USD"}, "issuer", cutoff)
    assert rendered_financial_fact(quarterly, "报告期末总资产1.25亿元，同比下降2%。") is None
    assert rendered_financial_fact(quarterly, "营业收入1.25亿元。") is None
    precise = rendered_financial_fact(quarterly, "报告期末总资产为125000001元。")
    assert not duplicate_in_rendered_snapshot(precise, snapshot | {"assets": 125_000_001}, "issuer", cutoff)


def test_only_merge_compatible_report_context():
    doc = {"scope": "company", "document_class": "periodic"}
    a = "单位：元\n本报告期|上年同期\n营业收入|1000|800"
    b = "单位：元\n本报告期|上年同期\n归母净利润|120|100"
    c = "单位：万元\n本报告期|上年同期\n经营现金流净额|14|8"
    result = reduce_repeated_context(doc, [a, b, c])
    assert result == [a + "\n归母净利润|120|100", c]


def test_publication_lock_allows_only_the_publisher_readback(tmp_path):
    dataset = NumericTextDataset.__new__(NumericTextDataset)
    dataset._publish_lock = tmp_path / "text.publishing"
    dataset._manifest_path = tmp_path / "manifest.json"
    dataset._manifest_path.write_text("{}", encoding="utf-8")
    dataset._publish_lock.write_text(str(os.getpid()), encoding="utf-8")
    dataset._publisher_readback = False
    with pytest.raises(RuntimeError, match="publication is in progress"):
        dataset._stamp()
    dataset._publisher_readback = True
    assert dataset._stamp()[1] == 2
    dataset._publish_lock.write_text(str(os.getpid() + 1), encoding="utf-8")
    with pytest.raises(RuntimeError, match="publication is in progress"):
        dataset._stamp()
