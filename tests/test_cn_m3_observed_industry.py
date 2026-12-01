from datetime import UTC, date, datetime

import duckdb
import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from kurumi.cn_m3_industry import load_csrc_members
from kurumi.text_input import compact_evidence_applicable


def test_secondary_dated_industry_respects_target_and_publication_cutoff():
    evidence = {
        "scope": "industry", "targets": ["CSRC2012|06"], "lifetime_days": 12,
        "published_local_day": date(2016, 5, 1), "available_at": datetime(2016, 5, 1, 1, tzinfo=UTC),
    }
    anchor = {
        "industry_key": "SW2014|801020.SI", "observed_industry_key": "CSRC2012|06",
        "instrument_id": "CN-600123.SH", "local_trade_date": date(2016, 5, 1),
        "asof_utc": datetime(2016, 5, 1, 0, tzinfo=UTC),
    }
    assert not compact_evidence_applicable(evidence, anchor)
    anchor["asof_utc"] = datetime(2016, 5, 1, 2, tzinfo=UTC)
    assert compact_evidence_applicable(evidence, anchor)
    anchor["observed_industry_key"] = "CSRC2012|07"
    assert not compact_evidence_applicable(evidence, anchor)


def test_observed_industries_reject_overlapping_active_quarter_versions(tmp_path):
    source = tmp_path / "memberships.parquet"
    row = {"stock_code": "600123", "industry_code": "06", "published_date": date(2015, 5, 4),
           "first_local_day": date(2015, 5, 5), "next_local_day": date(2015, 7, 21),
           "status": "dated_original"}
    duplicate = row | {"industry_code": "07"}
    pq.write_table(pa.Table.from_pylist([row, duplicate]), source)
    with duckdb.connect() as con, pytest.raises(ValueError, match="overlapping"):
        load_csrc_members(con, source)
