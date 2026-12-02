from datetime import date, datetime, timezone

from kurumi.cn_m3_context import compact_publication_days, compact_reporting_columns
from kurumi.cn_m3_event_fusion import fuse_sections


def test_reassemble_quarterly_columns_without_moving_values():
    header = "本报告期比上年同|年初至报告期末比\n本报告期|年初至报告期末\n期增减|上年同期增减"
    row = "营业收入(元)|455561648.53|23.46%|1272855968.14|12.11%"
    original = f"2016年第三季度报告\n{header}\n{row}"
    formatted = compact_reporting_columns(original)
    assert formatted == (
        "2016年第三季度报告\n本报告期|本期同比增减|年初至报告期末|累计同比增减\n" + row
    )
    ambiguous = f"{header}\n营业收入(元)|455561648.53|23.46%"
    assert compact_reporting_columns(ambiguous) == ambiguous


def test_compact_publication_dates_leave_the_observed_period_in_body():
    original = "统计局 · 2023-12-22\n统计期间为2023-11-30前后。"
    assert compact_publication_days(original) == "统计局 · 20231222\n统计期间为2023-11-30前后。"


def test_weekly_release_keeps_inventory_scope_and_output_estimate():
    original = {
        "doc_version_id": "eia", "scope": "other", "kind": "news", "document_class": "news",
        "provider": "EIA-WPSR-archived-original", "published_local_day": date(2015, 1, 7),
        "available_at": datetime(2015, 1, 8, 5, tzinfo=timezone.utc),
        "input_heading": "美国商业原油库存周度减少 · 2015-01-07",
        "input_parts": [
            "美国能源信息署发布，截至2015-01-02当周，美国商业原油库存（不含战略石油储备）较前一周减少306.2万桶，至3.82393亿桶。",
            "美国能源信息署估计，截至2015-01-02当周，美国原油日均产量较前一周增加30.0万桶，至950.0万桶/日。",
        ],
    }
    entries = ((original, (0, 1)),)
    before = fuse_sections(entries, ())["news"][0]
    after = fuse_sections(entries, (), compact_context=True)["news"]
    assert "美国能源信息署发布" in before and "2015-01-07" in before
    assert after == (
        "美国EIA周报 · 20150107\n截至2015-01-02当周，美国商业原油库存（不含战略储备）3.82393亿桶，"
        "周减少306.2万桶。美国原油日均产量估计950.0万桶/日，较前周增加30.0万桶/日。",
    )
    split = original | {"input_parts": [original["input_parts"][0], original["input_parts"][1].replace("01-02", "01-09")]}
    fallback = fuse_sections(((split, (0, 1)),), (), compact_context=True)["news"][0]
    assert "2015-01-02当周" in fallback and "2015-01-09当周" in fallback
