import json
from datetime import date, datetime, time
from types import SimpleNamespace

import pytest

from kurumi import cn_text_sources
from kurumi.cn_pit import LOCAL
from kurumi.cn_text_facts import news_actors, periodic_table, substantive
from kurumi.cn_text_index import Selector, index_samples
from kurumi.cn_text_sources import STCN_MOBILE, stcn_mobile_scope


def test_receipt_reader_retries_a_transient_windows_sharing_violation(monkeypatch):
    responses = iter((PermissionError("sharing violation"), b'{"verified":true}'))

    def read_bytes():
        item = next(responses)
        if isinstance(item, PermissionError):
            raise item
        return item

    sleeps = []
    monkeypatch.setattr(cn_text_sources, "os", SimpleNamespace(name="nt"))
    monkeypatch.setattr(cn_text_sources, "time", SimpleNamespace(sleep=sleeps.append))
    assert cn_text_sources.read_json(SimpleNamespace(read_bytes=read_bytes)) == {"verified": True}
    assert len(sleeps) == 1


def test_dated_disclosure_keeps_the_named_issuer_and_blocks_the_other_company():
    names = {"甲科技": "CN-000001.SZ", "乙科技": "CN-000002.SZ"}

    def mentions(text, _):
        return sorted((text.index(name), text.index(name) + len(name), code, name)
                      for name, code in names.items() if name in text)

    identity = SimpleNamespace(mentions=mentions)
    when = date(2020, 2, 7)
    disclosure = "甲科技2月7日午间披露，1月销售收入7721.31万元，生猪销量2.61万头。"
    assert news_actors(disclosure, identity, when) == ((names["甲科技"], "甲科技"),)
    shared_sentence = "甲科技2月7日午间披露，乙科技1月销售收入58万元。"
    assert (names["甲科技"], "甲科技") not in news_actors(shared_sentence, identity, when)


def test_numbered_financial_rows_keep_printed_unit_and_reporting_columns():
    body = ("编制单位：甲科技股份有限公司    单位：元\n\n"
            "项目       本期发生额      上期发生额\n\n"
            "一、营业总收入          124,549,546.42       208,912,826.63\n"
            "  其中：营业收入        124,549,546.42       208,051,012.08")
    _, _, _, table = next(periodic_table(body))
    assert "单位：元" in table and "本期发生额" in table and "上期发生额" in table
    assert "124,549,546.42" in table and "208,912,826.63" in table


def test_contract_downside_survives_and_routine_turnout_is_excluded():
    assert substantive("若如合同期内没有发现油气田，受托人所发生的勘探费用将视作其损失。")
    assert substantive("股东大会同意为控股子公司提供担保，担保额度合计人民币20,000万元。")
    assert not substantive("通过网络投票的股东391人，代表本次股东会有表决权股份4,316,700股，"
                           "占公司有表决权股份0.5370%。")


def test_mobile_archive_accepts_verified_later_publication_day(tmp_path):
    archive = date(2025, 6, 26)
    board = {"pageid": "7", "pagedate": str(archive), "pagenumber": "A003", "pagename": "公司"}
    pages = {
        STCN_MOBILE + "date/2025-06.json": [str(archive)],
        STCN_MOBILE + f"{archive}/allpages.json": [board],
        STCN_MOBILE + f"{archive}/page_1.json": [board | {"list": [
            {"nsid": 42, "pubtime": "2025-06-27", "url": f"{archive}/42.json", "title": "公司产能调整"},
            {"nsid": 43, "pubtime": "2025-06-25", "url": f"{archive}/43.json", "title": "日期冲突的记录"},
        ]}],
    }

    def fetch(source, url, extension):
        return dict(source=source, url=url, raw_ref="witness", raw_hash="witness",
                    query_status="ok", retrieved_at="2025-06-28T00:00:00+08:00")

    capture = SimpleNamespace(scope=lambda source, key: tmp_path / f"{key}.json", fetch=fetch,
                              read=lambda receipt: json.dumps(pages[receipt["url"]]).encode())
    result = stcn_mobile_scope(capture, archive)
    assert result["pagination_complete"] and result["end_at"] == "2025-06-27"
    assert [(row["source_doc_id"], row["published_raw"]) for row in result["records"]] == [("42", "2025-06-27")]


def test_index_resume_uses_only_hashed_month_receipts(tmp_path):
    import duckdb
    import pyarrow as pa
    import pyarrow.parquet as pq

    january, february = date(2020, 1, 2), date(2020, 2, 3)
    root = tmp_path / "numeric"
    files = root / "samples"
    files.mkdir(parents=True)
    sample = [
        dict(sample_id=f"CN|fixed|{day}", local_trade_date=day,
             asof_utc=datetime.combine(day, time(23, 59, 59), tzinfo=LOCAL),
             instrument_id="fixed", issuer_id="issuer", split="train",
             classification_version="version", industry_code_asof="x")
        for day in (january, february)
    ]
    pq.write_table(pa.Table.from_pylist(sample), files / "numeric.parquet")
    budget = SimpleNamespace(count=len, counts=lambda texts: list(map(len, texts)))

    def index(path, resume=None):
        with duckdb.connect() as con:
            return index_samples(con, root, path, Selector([], budget, "test"), [],
                                 (january, february), None, "fixed-seed", resume)

    original, destination = tmp_path / ".build-first", tmp_path / ".build-resumed"
    stats, result, _ = index(original)
    (original / ".month-progress/2020-02.json").unlink()
    after, resumed, reused = index(destination, original)
    assert after == stats and reused == 1
    assert result["2020-01"]["sha256"] == resumed["2020-01"]["sha256"]
    (original / "sample_text_index/month=2020-01/part.parquet").write_bytes(b"changed")
    with pytest.raises(ValueError, match="does not match its receipt"):
        index(tmp_path / ".build-invalid", original)
