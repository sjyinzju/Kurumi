from __future__ import annotations

from collections import defaultdict
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

from kurumi.cn_text_corpus import Deduplicator, IdentityHistory, choose_spans, html_body, publication
from kurumi.cn_text_facts import company_facts, fact_key, fragments, periodic_table, pick_facts, substantive, table_text
from kurumi.cn_text_index import Selector, collected_rows, model_evidence
from kurumi.cn_text_sources import Capture, sha
from kurumi.encoding_cache import EncodingCache
from kurumi.text_input import text_condition


class TestBudget:
    __test__ = False
    revision = "test-tokenizer"

    @staticmethod
    def count(text):
        return len(text)

    @staticmethod
    def counts(texts):
        return list(map(len, texts))


def test_date_only_and_exact_schedules_do_not_use_next_body_early():
    trade_day = date(2025, 2, 14)
    cutoff = datetime(2025, 2, 14, 15, 59, 59, tzinfo=UTC)
    post = publication("2025-02-14")[2]
    assert post == cutoff + timedelta(seconds=1)
    relation = [("issuer", "CN-302132.SZ", "direct", "source_historical_code")]
    rows = []
    for i, available in enumerate((publication("2025-02-14T12:35:01+08:00")[2], post)):
        rows.append(dict(doc_version_id=str(i), kind="announcement", published_local_day=trade_day,
                         available_at=available, document_class="periodic", duplicate_group=str(i),
                         version_group="issuer-report-Q4", input_text=f"version {i}", input_tokens=9,
                         correction_or_progress=bool(i), relations=relation, facts=1))
    selector = Selector(rows, TestBudget(), "test")
    selector.build_calendar([(trade_day, cutoff), (date(2025, 2, 17), cutoff + timedelta(days=3))])
    for day_cutoff, previous in (((trade_day, cutoff), "0"),
                                 ((date(2025, 2, 17), cutoff + timedelta(days=3)), "1")):
        refs = tuple(selector.calendar[day_cutoff][("issuer", "CN-302132.SZ")])
        assert selector.select("announcement", refs, ())[0] == (previous,)


def test_shenzhen_midnight_records_need_next_day_availability(tmp_path):
    capture = Capture(tmp_path)
    path = capture.scope("SZSE-disclosure", "sample")
    stamps = ("2026-04-01T00:00:00+08:00", "2026-04-01T18:14:42+08:00")
    records = [dict(kind="announcement", provider="SZSE-disclosure", source_doc_id=str(i),
                    source_url=f"https://disc.static.szse.cn/finalpage/{i}.pdf", title="经营公告",
                    published_raw=stamp) for i, stamp in enumerate(stamps)]
    rows = collected_rows([(path, {"kind": "announcement", "records": records}, "test")],
                          capture, None, None, date(2015, 1, 1))
    midnight, timed = sorted(rows, key=lambda row: row["source_doc_id"])
    assert midnight["provider_time"] == stamps[0]
    assert midnight["published_raw"] == "2026-04-01"
    assert publication(midnight["published_raw"])[2] > publication(timed["published_raw"])[2]
    assert timed["published_raw"] == stamps[1]


def test_duplicate_guard_keeps_amount_and_event_stage_changes():
    dup = Deduplicator()
    d = date(2024, 4, 19)
    relations = [("issuer", "issuer-a", "direct", "source_historical_code")]
    opening = "本项目将服务于公共交通和城市基础设施，主要产品由发行人生产。" * 8
    v1 = opening + "签署合同金额1.5亿元，尚未收到付款。"
    assert dup.group("old", "announcement", "重大合同", v1, relations, d) == ("old", None)
    assert dup.group("same", "announcement", "重大合同", " " + v1 + "\n", relations, d) == ("old", "exact")
    edited_amount = v1.replace("1.5亿元", "1.6亿元")
    edited_stage = v1.replace("尚未收到付款", "已完成付款")
    assert dup.group("amount", "announcement", "重大合同", edited_amount, relations, d)[1] is None
    assert dup.group("progress", "announcement", "重大合同", edited_stage, relations, d)[1] is None


def test_annual_archive_stops_when_pages_repeat_the_same_original(tmp_path, monkeypatch):
    import threading

    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "scripts"))
    import acquire_cn_sina_reports as archive
    from kurumi.cn_text_sources import read_json

    requested, collected = [], []
    page = '''<table><tr>
      <td><a href="/corp/view/vCB_AllBulletinDetail.php?id=123">公司2019年年度报告</a>
      <a href="http://file.finance.sina.com.cn/archive/2020-04-17/123.PDF">查看PDF公告</a></td>
      <td>2020-04-17</td></tr></table>'''

    def fetch(*_, params):
        requested.append(params["page_index"])
        return {"query_status": "ok", "raw_ref": "catalog", "raw_hash": "digest", "retrieved_at": "receipt"}

    capture = SimpleNamespace(
        fetch=fetch,
        read=lambda _: (page + f'<a href="?ftype=ndbg&stock_str=603000&page_index={requested[-1]+1}">下一页</a>').encode(),
        scope=lambda _, key: tmp_path / f"{key}.json",
    )
    monkeypatch.setattr(archive, "fetch_report", lambda _, row, stop: collected.append(row["source_doc_id"]) or "ok")
    expected = {("2020-04-17", ("2019", "")): {
        "exchange": "SSE", "symbol": "603000", "title": "2019年年度报告",
        "source_url": "https://static.cninfo.com.cn/finalpage/2020-04-17/1.PDF",
    }}
    archive.collect_issuer(capture, expected, threading.Event())
    assert requested == [1, 2]
    assert collected == ["123"]
    receipt = read_json(tmp_path / "annual-SSE-603000.json")
    assert receipt["failure_reason"] == "archive_repeated_page"
    assert receipt["returned_count"] == 1


def test_acquisition_interleaves_significant_events_and_exhausts_the_queue(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "scripts"))
    from acquire_cn_text_gaps import draw

    titles = ("2025年年度报告", "2024年年度报告", "签订重大合同", "例行工作通报")
    candidates = [(0, "2026-04-28", dict(kind="announcement", provider="CNINFO", exchange="SSE",
                   symbol="603000", source_doc_id=str(n), source_url=f"https://source.test/{n}.pdf",
                   published_raw="2026-04-28", title=title))
                  for n, title in enumerate(titles)]
    ordered = list(draw(candidates, {"announcement":None,"news":None}))
    assert [r["title"] for r in ordered] == [titles[i] for i in (0,2,1,3)]


def test_cached_connection_errors_do_not_defer_recovered_source(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "scripts"))
    from acquire_cn_text_gaps import acquire

    rows = [dict(provider="CNINFO", ordinal=n) for n in range(7)]

    def receipt(capture, row, source):
        if row["ordinal"] < 6:
            return dict(query_status="failed", failure_reason="ConnectionError", retrieved_at="2019-01-01T00:00:00+00:00")
        return dict(query_status="ok", raw_hash="recovered", raw_ref=None, retrieved_at="2099-01-01T00:00:00+00:00")

    monkeypatch.setattr("acquire_cn_text_gaps.body_receipt", receipt)
    monkeypatch.setattr("acquire_cn_text_gaps.initial_document", lambda *args: {"parse_status": "ok"})
    counts, recovered = acquire(None, rows, tmp_path, 1, set())
    assert counts == {("CNINFO", "ConnectionError"): 6, ("CNINFO", "ok"): 1}
    assert recovered == {"recovered"}


def test_disclosure_mirror_requires_exact_company_date_and_revision(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "scripts"))
    from acquire_cn_eastmoney_disclosures import body_page, directory_record

    day = date(2018, 4, 20)
    official = {"title": "2017年年度报告（修订版）", "source_url": "https://official.test/report.pdf", "publisher": "甲公司"}
    index = {"raw_ref": "index.json.gz", "raw_hash": "digest", "retrieved_at": "2026-11-29T00:00:00+00:00"}
    row = {"art_code": "AN201804191126162537", "title_ch": "600108:甲公司2017年年度报告（修订版）",
           "notice_date": "2018-04-20 00:00:00", "codes": [
               {"ann_type": "A,SHA", "stock_code": "600108", "short_name": "甲公司"}]}
    known = {("SSE", "600108", "2017年年度报告(修订版)"): {"official": official}}
    match = directory_record(row, day, index, known)
    assert match["published_raw"] == "2018-04-20" and match["index_hash"] == "digest"
    assert directory_record(row | {"title_ch": "2017年年度报告"}, day, index, known) is None
    assert directory_record(row, day + timedelta(days=1), index, known) is None
    content = dict(art_code=row["art_code"], notice_title=row["title_ch"], notice_date=row["notice_date"],
                   page_size=2, notice_content="完整段落", security=[{"stock": "600108"}])
    assert body_page({"data": content}, match, 2) == (2, "完整段落")
    with pytest.raises(ValueError, match="mirror_page_identity_or_structure_mismatch"):
        body_page({"data": content | {"security": [{"stock": "600109"}]}}, match, 2)
    with pytest.raises(ValueError, match="mirror_page_identity_or_structure_mismatch"):
        body_page({"data": content | {"page_size": 3}}, match, 2)
    with pytest.raises(ValueError, match="mirror_summary_not_original"):
        body_page({"data": content | {"is_ai_summary": 1}}, match, 2)


def test_old_codes_and_renamed_or_delisted_company_must_match_the_historical_date():
    dates = tuple(date.fromisoformat(x) for x in ("2015-01-05", "2025-02-16", "2025-02-17", "2026-01-07"))
    history = IdentityHistory.__new__(IdentityHistory)
    history.issuers = {"stable": "stable-issuer"}
    history.codes = defaultdict(list, {"300114": [(dates[0], dates[1], "stable", "SZSE")],
                                      "302132": [(dates[2], dates[3], "stable", "SZSE")]})
    assert history.from_code("300114", "SZSE", dates[1]) == "stable"
    assert history.from_code("300114", "SZSE", dates[2]) is None
    assert history.from_code("302132", "SZSE", dates[1]) is None
    assert history.from_code("302132", "SZSE", dates[3] + timedelta(days=1)) is None
    assert history.from_code("302132", "BSE", dates[2]) is None


def test_selected_evidence_keeps_conditions_and_points_back_to_original_page():
    raw = ("本公司董事会及全体董事保证本公告内容不存在虚假记载、误导性陈述或者重大遗漏。"
           "\n\n拟签订合同，金额12.6亿元。若未获得批准，则不得实施。"
           "\f上海证券报网络版郑重声明\n\n目前仍尚未确认收入，存在违约风险。")
    row = {"title": "重大合同进展", "publisher": "某公司", "provider": "CNINFO",
           "kind": "announcement", "document_class": "event", "published_raw": "2024-04-19"}
    selected, offsets, raw_tokens, tokens, _, kept = choose_spans(row, raw, TestBudget())
    assert "虚假记载" not in selected and "网络版郑重声明" not in selected
    assert {"12.6亿元", "未获", "不得"} & set(kept) and "不得实施" in selected
    assert raw_tokens > tokens
    assert all(raw[s["start"]:s["end"]].strip() in selected for s in offsets)
    assert {s["page"] for s in offsets} == {1, 2}


def test_four_training_groups_have_fixed_evaluation_input():
    assert [text_condition(g, "train") for g in ("G0", "GN", "GA", "GNA")] == [
        "none", "news", "announcement", "both"]
    assert {text_condition(g, "test") for g in ("G0", "GN", "GA", "GNA")} == {"both"}
    assert text_condition("GNA", "test", no_text_diagnostic=True) == "none"

def test_plan_cache_coalesces_lru_writes_without_changing_the_cached_payload(tmp_path, monkeypatch):
    clock = 10_000_000_000
    monkeypatch.setattr("kurumi.encoding_cache.time.time_ns", lambda: clock)
    key = ("text-v1", "CN/2024-04", "id", "request")
    cache = EncodingCache(tmp_path, max_bytes=4 * 1024**2, touch_interval_seconds=60)
    try:
        cache.put(*key, b"encoded")
        clock += 1_000_000_000
        assert cache.get(*key) == b"encoded"
        assert cache.db.execute("SELECT last_used FROM plans").fetchone()[0] == 10_000_000_000
        clock += 60_000_000_000
        assert cache.get(*key) == b"encoded"
        assert cache.db.execute("SELECT last_used FROM plans").fetchone()[0] == clock
        assert cache.get(*key[:-1], "different") is None
    finally:
        cache.close()

def test_extracts_the_original_company_text_from_old_newspaper_markup():
    document = """<html lang="zh"><div id="Main"><div id="content">
    <h1>历史报纸版次</h1>
    <div id="content_article"><p>公司签订合同，金额12亿元。</p>
    <p>合同尚待合作方批准。</p></div><p>返回版次索引</p></div></div></html>"""
    capture = SimpleNamespace(read=lambda receipt: document.encode())
    record = {"provider": "CNSTOCK-paper", "title": "公告报道", "published_raw": "2015-01-12"}
    assert html_body(capture, record, {}) == "公司签订合同，金额12亿元。\n\n合同尚待合作方批准。"
    assert record["published_raw"] == "2015-01-12"


def test_modern_paper_keeps_paragraphs_and_preserves_official_title():
    payload = ("<div class='article-header'><h1>M</h1></div><div class='tc_con'><html><body>"
               "<!--enpcontent--><p>甲方科技发布经营快讯。</p><p>已经开始交付订单。</p></body></html></div>")
    row = {"provider": "STCN-paper", "title": "甲方科技开始交付"}
    assert html_body(None, row, {}, payload=payload.encode()) == "甲方科技发布经营快讯。\n\n已经开始交付订单。"
    assert row["title"] == "甲方科技开始交付"


def test_large_pdf_spool_is_removed_after_receipt_registration(tmp_path, monkeypatch):
    import tempfile

    from kurumi.cn_text_sources import Capture

    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    capture = Capture(tmp_path / "capture")
    data = b"\0" * (1024 * 1024)
    response = SimpleNamespace(iter_content=lambda **kwargs: iter([b"%PDF-" + data, *([data] * 8)]))
    paths = []

    def register(path):
        assert path.stat().st_size == 9 * len(data) + 5
        paths.append(path)
        return {"parse_status": "ok", "body_hash": "verified"}

    monkeypatch.setattr(capture.texts, "register_pdf", register)
    assert capture.pdf_response(response)["body_hash"] == "verified"
    assert len(paths) == 1 and not paths[0].exists() and not paths[0].parent.exists()


def test_news_facts_are_scoped_to_actor_and_keep_the_condition():
    actors = {"甲方科技": "first", "乙方电子": "second"}

    def mentions(text, day):
        return sorted((at, at + len(name), actor, name)
                      for name, actor in actors.items() if (at := text.find(name)) >= 0)

    identity = SimpleNamespace(mentions=mentions, name_at=lambda instrument, day: None)
    day = date(2025, 3, 11)
    raw = ("甲方科技拟签订供货合同，金额为2亿元。若未获批准，则不得实施。"
           "乙方电子收到采购订单，金额约750万元。"
           "与甲方科技相比，乙方电子的股价有所上升。")
    row = {"kind": "news", "document_class": "news", "publisher": "原报", "published_raw": str(day)}
    facts = company_facts(row, raw, identity, day, ())
    assert set(facts) == {("first", "甲方科技"), ("second", "乙方电子")}
    picked, offsets, _, keys, _ = pick_facts(row, facts["first", "甲方科技"], "issuer-a", "甲方科技",
                                             TestBudget(), "conservative")
    assert "2亿元" in picked and "不得实施" in picked and "乙方电子" not in picked and len(keys) == 1
    assert raw[offsets[0]["start"]:offsets[0]["end"]] in picked


def test_facts_with_identical_offsets_can_have_different_pagination():
    row = dict(kind="announcement", document_class="periodic", title="甲方科技一季报",
               provider="交易所", published_raw="2023-04-26")
    table = (5, 45, 1, "本报告期 | 上年同期 | 同比增减")
    prose = (5, 45, None, "本报告期较上年同期营业收入增加24%。")
    prior = (0, 4, None, "营业数据")
    packed, offsets, _, keys, count = pick_facts(row, [table, prose, prior], "issuer-a", "甲方科技",
                                                   TestBudget(), "conservative")
    assert [(span["start"], span["end"], span["page"]) for span in offsets] == [
        (0, 4, None), (5, 45, None), (5, 45, 1),
    ]
    assert packed.splitlines()[-3:] == [prior[-1], prose[-1], table[-1]]
    assert count == len(set(keys)) == 3


def test_full_report_metric_keeps_period_header_currency_and_source_offsets():
    raw = ("封面\f主要财务数据\n\n单位：元 币种：人民币\n"
           "        本报告期          上年同期      本报告期比上年同期增减\n"
           "营业收入（元）              16,021,448.11     12,033,267.09       33.14%\n"
           "归属于上市公司股东的净利润（元）   2,003.00         -232.03            不适用\n\n股东")
    start, end, page, text = next(periodic_table(raw))
    assert page == 2 and "本报告期" in text and "单位：元" in text and "上年同期" in text
    assert "16,021,448.11" in text and "33.14%" in text
    assert text == table_text(raw[start:end])
    assert "2,003.00 | -232.03 | 不适用" in text


def test_partial_pdf_evidence_keeps_complete_pages_and_never_crosses_damage():
    from kurumi.cn_text_store import readable_pdf_ranges

    body = ("公司已签订框架协议，供应商将在下月交付设备。"
            "\f公司收到与采购有关的999万元款项。"
            "\f公司拟续签供货合同，仍需取得审批。")
    receipt = {"raw_media": "pdf", "pages": 3, "unverified_pages": [2]}
    ranges = readable_pdf_ranges(body, receipt)
    row = {"kind": "announcement", "document_class": "event", "_readable_ranges": ranges, "publisher": "甲方科技"}
    identity = SimpleNamespace(name_at=lambda security, day: None)
    facts = company_facts(row, body, identity, date(2022, 3, 1), (("instrument", "first", "direct", "code"),))
    spans = facts["first", "甲方科技"]
    assert {span[2] for span in spans} == {1, 3}
    assert all("999" not in body[start:end] for start, end, _, _ in spans)
    assert not readable_pdf_ranges(body, receipt | {"pages": 2})


def test_short_company_story_keeps_context_and_shared_outcome_is_attributed_to_each_actor():
    actors = {"甲方科技": "first", "乙方电子": "second", "丙方环保": "third"}

    def mentions(text, day):
        import re

        return sorted((m.start(), m.end(), actor, name)
                      for name, actor in actors.items() for m in re.finditer(name, text))

    identity = SimpleNamespace(mentions=mentions, name_at=lambda security, day: security)
    day = date(2022, 3, 1)
    short = {"kind": "news", "document_class": "news", "title": "甲方科技战略合作"}
    raw = ("甲方科技拟签署战略合作协议，为对方提供技术服务。\n\n"
           "根据协议，双方尚需取得经营许可后才能开始试点。")
    selected = company_facts(short, raw, identity, day, (("instrument", "first", "direct", "name"),))
    assert [s[-1] for s in selected["first", "first"]] == raw.split("\n\n")
    group = "甲方科技、乙方电子、丙方环保等2021年全年净利润均实现50%以上增幅。"
    assert {actor for actor, _ in company_facts(short, group, identity, day, ())} == set(actors.values())


def test_late_table_keeps_continued_page_rows_and_note():
    raw = ("报告章节\f" * 16 + "单位：万元\n项目  本报告期  上年同期\n营业收入  42.0  35.0"
           "\f归属于上市公司股东的净利润  -2.4  10.0\n注：上年同期已追溯调整。")
    start, end, page, rendered = next(periodic_table(raw))
    assert page == 17 and raw[start:end].count("\f") == 1
    assert "-2.4 | 10.0" in rendered and "已追溯调整" in rendered


def test_annual_table_reconnects_wrapped_metric_and_keeps_currency():
    raw = ("主要指标\n2021 年              2020 年         本年比上年增减      2019 年\n"
           "营业收入（元）           200.50           180.50             11.08%      220.00\n"
           "归属于上市公司股东的净利润\n"
           "                           -8.00            16.10            -149.69%      22.10\n"
           "（元）\n注：2020 年为追溯调整金额。")
    start, end, _, text = next(periodic_table(raw))
    assert "2021 年 | 2020 年" in text and "营业收入（元） | 200.50 | 180.50" in text
    assert "归属于上市公司股东的净利润 | -8.00 | 16.10 | -149.69%" in text
    assert "追溯调整金额" in text and text == table_text(raw[start:end])


def test_quarterly_table_recovers_sheet_unit_and_split_profit_label():
    raw = ("主要财务数据\n单位：元\n" + "上一个表格的项目说明\n" * 24 +
           "年初至报告期末  上年同期  同比增减\n（2022 年1-3 月）  （2021 年1-3 月）\n"
           "营业收入  487,114,955.04  496,200,531.07  -1.83%\n"
           "归属于上市公司股东的  -20,852,698.51  -4,481,078.92  不适用\n净利润\n说明：本期未追溯调整。")
    start, end, _, text = next(periodic_table(raw))
    assert "单位：元" in text and "年初至报告期末" in text
    assert "归属于上市公司股东的净利润 | -20,852,698.51 | -4,481,078.92" in text
    assert text == table_text(raw[start:end])


def test_periodic_template_filter_keeps_specific_disclosures():
    from kurumi.cn_text_facts import policy_template

    assert policy_template("合同中存在可变对价的，公司按期望值确定对价。")
    assert policy_template("预期信用损失是指按风险加权的信用损失。")
    assert policy_template("收取该金融资产现金流量的合同权利终止。")
    assert not policy_template("报告期内收到客户违约赔偿金，营业外收入上升。")
    assert not policy_template("本报告期终止经营的减值损失和转回金额合计为人民币400万元。")


def test_news_order_stays_with_confirmed_headline_issuer():
    actors = {"甲方科技": "first", "乙方电子": "second"}

    def mentions(text, day):
        return sorted((at, at + len(name), actor, name)
                      for name, actor in actors.items() if (at := text.find(name)) >= 0)

    identity = SimpleNamespace(mentions=mentions, name_at=lambda instrument, day: None)
    row = {"kind": "news", "document_class": "news", "title": "甲方科技拓展电池材料业务"}
    raw = ("甲方科技主要从事磷酸铁锂材料生产。\n\n"
           "近期，公司获得乙方电子8万吨/年磷酸铁锂委托加工订单。\n\n"
           "这份产能锁定协议标志着公司正式进入乙方电子等厂商的核心供应链体系。")
    extracted = company_facts(row, raw, identity, date(2026, 1, 20),
                              (("instrument", "first", "direct", "name"),))
    assert any("8万吨/年" in s[-1] for s in extracted["first", "甲方科技"])
    assert all(stock != "second" for stock, _ in extracted)


def test_background_removes_extra_narrative_and_keeps_original_facts():
    row = {"kind": "news", "document_class": "news", "title": "行业运行数据",
           "publisher": "报纸", "published_raw": "2025-01-09"}
    facts = ("上月行业订单同比增长15%，生产商预计短期交货周期继续延长。",
             "但若原材料供应中断，部分企业交付仍可能延期。",
             "主要原因是出口需求增加，产量同比提升12%。")
    filler = [f"导读{number}。参见周末专栏的版面介绍。" * 6 for number in "甲乙丙丁戊己庚"]
    body = "\n\n".join([facts[0], *filler, *facts[1:]])
    before = choose_spans(row, body, TestBudget())
    after = choose_spans(row, body, TestBudget(), background=True)
    assert after[3] < before[3]
    assert all(text in after[0] for text in facts)
    assert all(body[span["start"]:span["end"]] in after[0] for span in after[1])


def test_two_carriers_share_fact_key_without_collapsing_revision_or_units():
    def same_issuer(text):
        return fact_key("issuer", "甲方科技", text)

    base = "本公司签订合同，金额为10万元。"
    assert same_issuer(base) == same_issuer("甲方科技公告称，签订合同，金额为10万元。")
    assert same_issuer(base) != same_issuer(base.replace("10万元", "10亿元"))
    assert same_issuer(base) != same_issuer(base.replace("签订", "尚未签订"))


def test_truncated_pdf_clause_and_market_cap_lack_complete_evidence():
    pdf = "若尚未收到合同款项，预计损失约1.4亿元；如所有抵押资产全部无法使"
    assert not list(fragments(pdf, complete_prose=True))
    assert not substantive("而市值最高的为大恒科技，停牌前也不超过45亿元。")


def test_announcement_recovers_period_and_amount_split_by_layout_within_page():
    raw = ("债券自发行日起在深交所挂牌交易。2026 年\n\n"
           "第一季度，债券因转股减少1,200 元，转股数量为146 股，剩余可转债余\n\n"
           "额为379,070,200 元。")
    spans = list(fragments(raw, complete_prose=True))
    fact = next(span for span in spans if "146 股" in span[-1])
    assert "2026 年第一季度" in fact[-1] and "余额为379,070,200 元" in fact[-1]
    assert raw[fact[0]:fact[1]].startswith("2026 年")
    crossed = raw.replace(" 年\n\n", " 年\f")
    assert all("\f" not in crossed[start:end] for start, end, _, _ in fragments(crossed, complete_prose=True))


def test_news_keeps_separate_named_statements_after_semicolons():
    actors = {"甲方科技": "first", "乙方电子": "second", "丙方材料": "third"}

    def mentions(text, day):
        return sorted((at, at + len(name), actor, name)
                      for name, actor in actors.items() if (at := text.find(name)) >= 0)

    identity = SimpleNamespace(mentions=mentions, name_at=lambda instrument, day: None)
    row = {"kind": "news", "document_class": "news", "title": "产业链企业动态"}
    raw = ("甲方科技曾公开表示，为客户配套的零部件已按要求正常量产交付；"
           "乙方电子称，与客户目前合作的主要产品为公司的自润滑轴承；"
           "丙方材料在互动平台表示，公司的芯片已经应用到头部厂商。")
    result = company_facts(row, raw, identity, date(2026, 5, 27), ())
    assert set(result) == {("first", "甲方科技"), ("second", "乙方电子"), ("third", "丙方材料")}
    assert all(name in spans[0][-1] and not any(other in spans[0][-1] for other in actors if other != name)
               for (_, name), spans in result.items())


def test_regulatory_and_audit_outcomes_with_no_amount_are_substantive():
    assert substantive("上海证券交易所决定对甲方科技股份有限公司予以公开谴责，并记入诚信档案。")
    assert substantive("会计师事务所对合并财务报表出具了带持续经营重大不确定性段落的无保留意见。")
    assert not substantive("公司将根据交易所要求及时披露相关监管信息。")


def test_evidence_cache_distinguishes_normalized_body_revisions(tmp_path):
    row = {"kind": "news", "document_class": "news", "publisher": "报纸", "provider": "paper",
           "title": "需求与供给", "published_raw": "2025-02-17", "raw_hash": "original-bytes"}
    identity = SimpleNamespace(mentions=lambda text, day: ())
    links = [("market", "CN", "market_background", "original")]
    bodies = ("全年行业需求增加11%，新增订单增长。",
              "全年行业需求增加12%，新增订单增长。")
    choices = [model_evidence(row, body, sha(body.encode()), identity, date(2025, 2, 17), links,
                              TestBudget(), tmp_path, "conservative", "fixed-rules") for body in bodies]
    assert "11%" in choices[0][0][2] and "12%" in choices[1][0][2]


def test_news_without_a_source_title_is_ineligible_for_model_evidence(tmp_path):
    body = "全年行业需求增加11%，新增订单增长。"
    identity = SimpleNamespace(mentions=lambda text, day: ())
    links = [("market", "CN", "market_background", "original")]
    row = dict(kind="news", document_class="news", publisher="报纸", provider="paper",
               published_raw="2025-02-17", raw_hash="original-bytes")
    for title in ("", "　 "):
        assert model_evidence(row | {"title": title}, body, sha(body.encode()), identity, date(2025, 2, 17),
                              links, TestBudget(), tmp_path, "conservative", "fixed-rules") == []


def test_news_late_subject_and_passive_role_keep_company_context():
    actors = {"甲方科技": "first", "乙方电子": "second"}

    def mentions(text, day):
        return sorted((at, at + len(name), actor, name)
                      for name, actor in actors.items() if (at := text.find(name)) >= 0)

    identity = SimpleNamespace(mentions=mentions, name_at=lambda instrument, day: None)
    row = {"kind": "news", "document_class": "news", "title": "甲方科技收到立案通知"}
    raw = ("据当地监管部门在上周举行的关于行业信息披露规范的发布会上向媒体通报，"
           "决定对甲方科技立案调查，并责令退还2亿元。\n\n"
           "该公司尚未收到处罚决定书，相关调查仍未结束。\n\n"
           "乙方电子签订新的销售合同，金额6000万元。")
    results = company_facts(row, raw, identity, date(2025, 3, 11), ())
    first = " ".join(part[-1] for part in results["first", "甲方科技"])
    assert "退还2亿元" in first and "尚未收到处罚决定书" in first and "6000万元" not in first
    assert "6000万元" in results["second", "乙方电子"][0][-1]


def test_completed_pdf_receipt_reuses_verified_text_without_pdf(tmp_path, monkeypatch):
    from kurumi.cn_text_sources import Capture
    from kurumi import cn_text_store

    body = "甲方科技股份有限公司正式披露重大合同。本次签订采购合同金额为人民币十二亿元，尚需客户审批。"
    monkeypatch.setattr(cn_text_store, "extract_pdf", lambda payload, **kwargs: (body, "ok", {"pages": 1}))
    capture = Capture(tmp_path / "capture")
    saved = {"query_status": "ok", **capture.raw(b"%PDF-1.7\n", "pdf")}
    assert saved["raw_ref"] is None and saved["raw_file_state"] == "not_retained"
    assert not list(tmp_path.rglob("*.pdf"))
    assert capture.reusable(saved)
    assert capture.texts.read(saved["body_hash"]) == body


def test_sample_budget_keeps_a_whole_small_fact_and_shared_facts_are_joint_only():
    from kurumi.text_input import nonduplicate_news_parts, render_evidence

    def document(key, text, when, keys, parts):
        return dict(doc_version_id=key, kind="news", document_class="news", version_group=key,
                    available_at=when, correction_or_progress=False, facts=len(keys), duplicate_group=key,
                    input_text=text, input_tokens=len(text), evidence_keys=keys, input_heading="信息", input_parts=parts)

    recent = document("new", "甲" * 850, 2, ["already"], ["甲" * 850])
    older = document("old", "信息\n" + "乙" * 400 + "\n未获批准。", 1, ["large", "condition"], ["乙" * 400, "未获批准。"])
    selector = Selector([recent, older], TestBudget(), "fixture")
    refs, pieces, tokens = selector.select("news", ("new", "old"), ())
    assert refs == ("new", "old") and pieces == ((), (1,)) and tokens <= 1024
    assert render_evidence(older, pieces[1]) == "信息\n未获批准。"
    assert nonduplicate_news_parts(older, pieces[1], {"condition"}) is None


def test_index_rebuild_reuses_only_an_unchanged_month(tmp_path):
    import duckdb
    import pyarrow as pa
    import pyarrow.parquet as pq

    from kurumi.cn_text_index import index_samples
    from kurumi.cn_text_sources import write_json

    anchor = tmp_path / "numeric"
    (anchor / "samples").mkdir(parents=True)
    days = (date(2025, 1, 7), date(2025, 2, 7))
    stamps = [datetime(d.year, d.month, d.day, 15, 59, 59, tzinfo=UTC) for d in days]
    pq.write_table(pa.table(dict(sample_id=[f"CN|I|{d}" for d in days], local_trade_date=days, asof_utc=stamps,
        instrument_id=["I"] * 2, issuer_id=["issuer"] * 2, split=["test"] * 2,
        classification_version=["SW"] * 2, industry_code_asof=["TECH"] * 2)), anchor / "samples/part.parquet")
    recent = dict(doc_version_id="2025:latest", published_local_day=days[1], available_at=stamps[1], kind="news",
                  document_class="news", version_group="latest", duplicate_group="latest", facts=1,
                  correction_or_progress=False, input_text="当日新事实。", input_tokens=7,
                  relations=[("issuer", "issuer", "direct", "test")])
    old, new = tmp_path / "prior", tmp_path / "current"
    with duckdb.connect() as con:
        _, receipts, reused = index_samples(con, anchor, old, Selector([], TestBudget(), "first"), [], days, None, "same")
    assert reused == 0
    write_json(old / "manifest.json", {"month_receipts": receipts})
    with duckdb.connect() as con:
        _, changed, reused = index_samples(con, anchor, new, Selector([recent], TestBudget(), "second"), [], days, old, "same")
    assert reused == 1 and changed["2025-01"]["sha256"] == receipts["2025-01"]["sha256"]
    assert changed["2025-01"]["dependencies"] == receipts["2025-01"]["dependencies"]
    february = pq.ParquetFile(new / "sample_text_index/month=2025-02/part.parquet").read().to_pylist()
    assert february[0]["news_refs"] == ["2025:latest"]
