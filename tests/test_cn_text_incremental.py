import json
from datetime import date, datetime, time
from pathlib import Path
from types import SimpleNamespace

import pytest

from kurumi import cn_text_sources
from kurumi.cn_pit import LOCAL
from kurumi.cn_text_corpus import document_class, html_body, reporting_period, unambiguous_name
from kurumi.cn_text_facts import (company_facts, forecast_revision_table, fragments, news_actors,
                                  periodic_table, substantive, table_text)
from kurumi.cn_text_index import Selector, index_samples
from kurumi.cn_text_sources import STCN_MOBILE, stcn_mobile_scope


def test_cumulative_reporting_period_uses_the_explicit_current_column(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "scripts"))
    from measure_cn_text_update import classify

    title = "2024年第三季度报告"
    table = ("单位：元 币种：人民币\n"
             "年初至报告期末 | 上年初至上年报告期末 | 同比增减\n"
             "营业收入 | 12,345,678.90 | 10,000,000.00 | 23.46%")
    assert classify(table, title, "periodic") == (False, [])
    _, facts = classify(table, title, "periodic", recognize_cumulative_header=True)
    assert len(facts) == 1
    assert {key: facts[0][key] for key in ("field", "amount", "period", "comparable_window")} == {
        "field": "revenue_ttm", "amount": 12_345_678.90, "period": date(2024, 9, 30), "comparable_window": False,
    }
    for unrelated in (table.replace("\n年初", "\n上年初"), table.replace("单位：元 币种：人民币", "单位：元 币种：港币")):
        assert classify(unrelated, title, "periodic", recognize_cumulative_header=True) == (False, [])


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


def test_named_disclosure_effects_and_group_forecast_keep_their_actual_issuers():
    names = {"甲科技": "first", "乙科技": "second"}

    def mentions(text, _):
        return sorted((text.index(name), text.index(name) + len(name), code, name)
                      for name, code in names.items() if name in text)

    identity = SimpleNamespace(mentions=mentions)
    release = date(2024, 3, 1)
    disclosed = "根据甲科技相关公告，由于诉讼和解，预计将增加公司2023年度损益3亿元。"
    assert news_actors(disclosed, identity, release) == (("first", "甲科技"),)
    assert ("first", "甲科技") not in news_actors(disclosed.replace("诉讼和解", "乙科技诉讼和解"), identity, release)
    revision = "甲科技、乙科技则向下修正业绩预测。"
    assert substantive(revision)
    assert set(news_actors(revision, identity, release)) == {("first", "甲科技"), ("second", "乙科技")}
    assert substantive("甲科技的智能产品尚未实现大规模销售，公司业绩承压。")


def test_news_keeps_operating_volumes_and_issuer_revisions_with_context():
    names = {"甲科技": "first", "乙科技": "second"}

    def mentions(text, _):
        return sorted((text.index(name), text.index(name) + len(name), code, name)
                      for name, code in names.items() if name in text)

    identity = SimpleNamespace(mentions=mentions)
    release = date(2024, 3, 1)
    for sentence in (
        "2023年甲科技自主品牌海外销量近13万辆。",
        "经监管督促，甲科技在后续公告中补充称，公司施工合同金额占上一年度营业收入的比例不到1%。",
        "甲科技今日公告，公司拟向包括控股股东在内的四名投资者非公开发行股票，募资不超过7亿元。",
    ):
        assert substantive(sentence)
        assert news_actors(sentence, identity, release) == (("first", "甲科技"),)
    for sentence in (
        "业绩增加超1亿元的公司有两家，分别是甲科技和乙科技。",
        "大幅向上修正业绩预期的有甲科技和乙科技。",
        "此外，甲科技和乙科技2家公司业绩预增幅度在100%至200%之间。",
    ):
        assert substantive(sentence)
        assert set(news_actors(sentence, identity, release)) == {("first", "甲科技"), ("second", "乙科技")}
    assert ("first", "甲科技") not in news_actors(
        "甲科技在后续公告中补充称，乙科技合同金额占营业收入的比例不到1%。", identity, release)


def test_numbered_financial_rows_keep_printed_unit_and_reporting_columns():
    body = ("编制单位：甲科技股份有限公司    单位：元\n\n"
            "项目       本期发生额      上期发生额\n\n"
            "一、营业总收入          124,549,546.42       208,912,826.63\n"
            "  其中：营业收入        124,549,546.42       208,051,012.08")
    _, _, _, table = next(periodic_table(body))
    assert "单位：元" in table and "本期发生额" in table and "上期发生额" in table
    assert "124,549,546.42" in table and "208,912,826.63" in table


def test_annual_table_keeps_comparison_and_profit_after_margin_row():
    body = ("单位：元 币种：人民币\n"
            "                        本年比上年\n"
            "主要会计数据      2024 年         2023 年                 2022 年\n"
            "                                  增减%\n"
            "营业收入        4,775.62       2,342.60        103.86%     2,196.31\n"
            "毛利率%          33.76%         49.15%       -         53.30%\n"
            "归属于上市公司股东的净利润  505.61  461.50  9.56%  606.32")
    span, = periodic_table(body)
    assert span[:3] == (0, len(body), 1)
    table = span[-1]
    assert "主要会计数据 | 2024 年 | 2023 年 | 本年比上年增减% | 2022 年" in table
    assert "毛利率% | 33.76% | 49.15% | - | 53.30%" in table
    assert "归属于上市公司股东的净利润 | 505.61 | 461.50 | 9.56% | 606.32" in table
    uncertain = body.replace("103.86%", "8.11").replace("9.56%", "17.32")
    assert " | 本年比上年增减% | " not in next(periodic_table(uncertain))[-1]


def test_periodic_tables_keep_the_shared_unit_without_repeating_earlier_rows():
    body = ("单位：元 币种：人民币\n\n"
            "本报告期末    上年度末\n"
            "总资产      200,100.00    188,500.00\n\n"
            "年初至报告期末    上年初至上年报告期末\n"
            "营业收入    30,000.00    22,500.00\n"
            "归属于上市公司股东的净利润    -500.00    -750.00")
    first, second = [rendered for _, _, _, rendered in periodic_table(body)]
    assert "单位：元" in first and "总资产" in first
    assert "单位：元" in second and "上年初至上年报告期末" in second
    assert "营业收入" in second and "-750.00" in second
    assert "总资产" not in second


def test_announcement_selection_keeps_the_official_copy_and_distinct_periods():
    early = datetime(2025, 3, 28, tzinfo=LOCAL)

    def document(key, group, available, *, provider="CNINFO", corrected=False,
                 facts=1, classification="periodic", title="2024年年度报告"):
        return dict(doc_version_id=key, kind="announcement", document_class=classification,
                    version_group=group, duplicate_group=group, available_at=available,
                    provider=provider, title=title, correction_or_progress=corrected,
                    input_text=key, facts=facts)

    mirror = document("mirror", "annual", early, provider="Sina-annual-reports", corrected=True, facts=4)
    official = document("original", "annual", early, corrected=True)
    unrevised = document("earlier-version", "annual", early, facts=5)
    quarter = document("quarter", "quarter", early, title="2025年第一季度报告")
    event = document("event", "event", early, classification="event")
    records = [mirror, official, unrevised, quarter, event]
    selector = Selector(records, SimpleNamespace(count=len), "test")
    chosen, _, tokens = selector.select("announcement", tuple(doc["doc_version_id"] for doc in records), ())
    assert chosen == ("event", "quarter", "original")
    assert tokens <= 1024


def test_full_quarter_report_aliases_share_the_period_and_notice_remains_event():
    originals = ("比亚迪：2023年三季度报告", "2023年第三季度报告（修订稿）", "2023年第3季度报告")
    for title in originals:
        assert document_class({"kind": "announcement", "title": title}) == "periodic"
        assert reporting_period(title) == ("2023", "第三季度")
    for title in ("关于2023年三季度报告披露延期的公告", "2023年三季度报告摘要"):
        assert document_class({"kind": "announcement", "title": title}) == "event"


def test_contract_downside_survives_and_routine_turnout_is_excluded():
    assert substantive("若如合同期内没有发现油气田，受托人所发生的勘探费用将视作其损失。")
    assert substantive("股东大会同意为控股子公司提供担保，担保额度合计人民币20,000万元。")
    assert not substantive("通过网络投票的股东391人，代表本次股东会有表决权股份4,316,700股，"
                           "占公司有表决权股份0.5370%。")


def test_company_compensation_keeps_the_condition_amount_and_term():
    def mentions(text, _):
        return [(i, i + 3, "issuer", "甲科技")] if (i := text.find("甲科技")) >= 0 else []

    commitment = "因服务事故产生的合理维修费用，甲科技将全额赔付客户损失，不设上限，期限为一年。"
    assert substantive(commitment)
    assert news_actors(commitment, SimpleNamespace(mentions=mentions), date(2026, 6, 2)) == (("issuer", "甲科技"),)
    assert not substantive("甲科技赔付责任和适用标准有待进一步讨论，相关细节仍未披露。")


def test_pdf_notice_keeps_a_wrapped_equity_transfer_with_original_offsets():
    first = "根据实际控制人与受让人签署的股权转让协议，陈某拟向甲科技集团、甲科技零部"
    continuation = "件集团分别转让其持有的乙科技1%股份、2%股份。"
    notice = first + "\n\n" + continuation
    span, = fragments(notice, complete_prose=True, pdf_prose=True)
    assert span[:3] == (0, len(notice), None)
    assert "甲科技零部件集团分别转让其持有的乙科技1%股份、2%股份。" in span[3]
    pages = list(fragments(first + "\f" + continuation, complete_prose=True, pdf_prose=True))
    assert all(item[0] > len(first) and item[2] == 2 for item in pages)


def test_reviewed_regulatory_scan_keeps_the_cross_page_balance_and_misstatement():
    first = "关联方非经营性资金占用的发生额合计为1,480.78万元，截至2022年年末余额为"
    body = first + "\f320.69万元。公司代垫款项2022年年末余额已于2023年4月末前全部收回。"
    paragraphs = list(fragments(body, complete_prose=True, reviewed_scan=True))
    assert paragraphs[0][:3] == (0, len(first) + len("\f320.69万元。"), 1)
    assert all(term in paragraphs[0][-1] for term in ("1,480.78万元", "2022年年末", "320.69万元"))
    assert any("2023年4月末前全部收回" in text for *_, text in paragraphs)
    assert not any("1,480.78万元" in text for *_, text in fragments(body, complete_prose=True))
    assert substantive("公司2022年中报营业收入和利润披露不准确。")
    assert substantive("公司募集资金现金管理超出审批额度。")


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


def test_publisher_combined_company_and_industry_board_is_included():
    assert cn_text_sources.PAPER_SECTION.search("6版：公司与产经")


def test_sector_phrases_do_not_identify_listed_bank_or_drug_company():
    for title, issuer in (
        ("中国银行业的不良贷款率可能回落", "中国银行"),
        ("中国医药市场的快速成长", "中国医药"),
    ):
        assert not unambiguous_name(title, issuer, 0, len(issuer))
    assert unambiguous_name("中国银行业务收入增加", "中国银行", 0, 4)
    assert unambiguous_name("中国银行业绩说明会披露投资计划", "中国银行", 0, 4)
    assert unambiguous_name("中国医药健康产业股份有限公司", "中国医药", 0, 4)


def test_legacy_shanghai_newspaper_keeps_the_prose_after_malformed_tables():
    title = "上市公司披露全年营收增长"
    row = {"source_url": "https://paper.cnstock.com/html/2015-03/25/content_502335.htm",
           "provider": cn_text_sources.PAPER_SOURCE, "title": title, "published_raw": "2015-03-25"}
    original = (f'<meta charset="utf-8"><div id="content_title">{title}</div>'
                '<div id="content_about">2015-03-25　来源：上海证券报</div>'
                '<div id="content_article"><founder-content><P><table><tr><td>项目</td><td>本期</td></tr>'
                '<tr><td>营业收入</td><td>15.2亿元</td></tr></P><P></table>'
                '<P>新产品收入增长32%，公司预计下半年生产线将开始投产。</P></founder-content></div>'
                '<div>友情链接和其他证券资讯</div>').encode()
    body = html_body(None, row, {}, payload=original)
    assert "营业收入 | 15.2亿元" in body
    assert "新产品收入增长32%" in body
    assert "其他证券资讯" not in body
    altered = row | {"published_raw": "2015-03-24"}
    assert "新产品收入增长32%" not in html_body(None, altered, {}, payload=original)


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


def test_forecast_revision_keeps_the_current_and_prior_columns_at_verified_offsets():
    body = ("2、前次业绩预告情况\n元至6,780.00万元。\n\n"
            "3、修正后的预计业绩：\n\n"
            "  项 目          本报告期          上年同期\n"
            "归属于上市公 比上年同期下降：55% 至12%\n"
            "司股东的净利                          盈利：2,100.00 万元\n"
            "   润         盈利：945.00 万元至1848.00 万元\n\n"
            "二、预审计情况\n未经预审计。")
    row = dict(kind="announcement", document_class="event", title="2015年度业绩预告修正公告",
               publisher="甲科技", symbol="000001", parser="pdf-all-pages-text.v2")
    identity = SimpleNamespace(name_at=lambda *_: "甲科技")
    links = [("instrument", "CN-000001.SZ", "direct", "source_historical_code")]
    facts = company_facts(row, body, identity, date(2016, 1, 26), links)["CN-000001.SZ", "甲科技"]
    table, = (span for span in facts if "本报告期" in span[-1] and "上年同期" in span[-1])
    start, end, page, rendered = table
    assert page == 1 and table_text(body[start:end]) == rendered
    assert all(term in rendered for term in ("本报告期", "上年同期", "55%", "12%", "945.00", "1848.00", "2,100.00"))
    assert "6,780.00" not in rendered and "预审计" not in rendered
    assert not any(span[-1].startswith("元至6,780.00") for span in facts)
    assert not list(forecast_revision_table(body.replace("修正后的预计业绩", "前次预计业绩")))
    assert company_facts(row, body, identity, date(2016, 1, 26), []) == {}


def test_transaction_progress_keeps_the_dated_uncompleted_transfer_and_reply():
    source = ("截至目前本次无偿划转股份尚未完成过户，公司于2023年1\n\n"
              "月6日收到交易对方关于办理进展情况的说明，主要内容为：\n\n"
              "“截至目前股份无偿划转事项正在推进。”")
    facts = [span[-1] for span in fragments(source, complete_prose=True, pdf_prose=True)]
    assert any("尚未完成过户" in item and "1月6日" in item.replace(" ", "") for item in facts)
    assert any("事项正在推进" in item for item in facts)
    assert not substantive("在未完成相关股份过户期间，应当每隔30日公告相关股份过户办理进展情况。")
