from datetime import date, datetime, timedelta, timezone

import pytest

from kurumi.cn_m3_facts import historical_instrument
from kurumi.cn_m3_text_index import M3Selection, disclosed_number, duplicate_in_snapshot
from kurumi.cn_news_relevance import background_facts, fact_relation, timely_policy
from kurumi.cn_text_corpus import publication
from kurumi.text_input import compact_evidence_applicable, nonduplicate_news_parts, render_evidence

INDUSTRIES = {
    "房地产": {"SW2014|801180", "SW2021|801180"},
    "银行": {"SW2021|801780"},
    "电子": {"SW2021|801080"},
    "交运": {"SW2021|801170"},
}


@pytest.mark.parametrize("title, fact, provider", [
    ("7月CPI数据显示美国通胀降温 美股高开纳指涨超2%",
     "此前彭博调查的经济学家预计，随着美国全国汽油价格下跌，7月CPI同比增长8.7%，环比增长0.2%。", "CNFIN-news"),
    ("澳大利亚央行年内第四次加息",
     "澳大利亚统计局数据显示，今年第二季度澳消费者价格指数（CPI）环比上涨1.8%，同比上涨6.1%。", "ECONREF-paper"),
    ("多家公司重获上市审核受理",
     "根据沪深交易所对审核中止与终止的相关规则，恢复发行人的发行上市审核流程并不复杂。", "CS-paper"),
    ("央行下调MLF利率5个基点 11月LPR报价或同步下调",
     "中信证券固定收益首席分析师明明认为，MLF小幅下调利率有以下几方面原因：一是实体经济压力大。", "CNSTOCK-paper"),
    ("士兰微投资背后逻辑几何",
     "公司年报显示，报告期内受LED芯片市场价格竞争加剧影响，公司LED芯片价格较上年末下降10%~15%。", "Yicai-paper"),
    ("光伏硅片毛利下降倒逼提价",
     "中国光伏行业协会(CPIA)数据显示，今年上半年，硅片总产量约152.8GW，同比增长45.5%。", "CNFIN-news"),
    ("上交所扩大直通车公告范围",
     "又如，根据证监会2007年发布的通知和交易所相关业务规则，上市公司应当核实是否存在再融资等事项。", "STCN-paper"),
    ("央行否认QE传闻 货币政策空间充足",
     "中国目前常规货币政策空间仍大，特别是降准空间，采用非常规工具的必要性不强。", "STCN-paper"),
])
def test_existing_publisher_paragraphs_do_not_become_systemic_evidence(title, fact, provider):
    assert fact_relation(title, fact, provider, INDUSTRIES) is None


def test_direct_fiscal_and_targeted_credit_are_not_the_same_scope():
    cpi = "国家统计局公布数据显示，3月份全国CPI同比上涨2.3%，涨幅较上个月上升0.8个百分点。"
    rows = background_facts("3月CPI数据发布", cpi, "NBS", INDUSTRIES)
    assert [(r.scope, r.topic, r.targets, r.text) for r in rows] == [("macro", "prices", ("CN",), cpi)]
    targeted = "中国人民银行正式设立3000亿元保障性住房再贷款，支持银行向符合条件的国有企业发放贷款。"
    rule = fact_relation("央行设立保障性住房再贷款", targeted, "PBC", INDUSTRIES)
    assert rule and rule[:2] == ("industry", "sector_policy")
    assert set(rule[2]) == {"SW2014|801180", "SW2021|801180", "SW2021|801780"}


def test_historical_tax_recap_and_new_market_change_have_distinct_outcomes():
    recap = "2008年，我国对企业所得税制进行了重大改革，法定税率由33%降为25%。"
    assert fact_relation("财政部酝酿新减税降费措施", recap, "ECONREF-paper", INDUSTRIES, date(2017, 1, 6)) is None
    current = "为活跃资本市场，财政部发布公告，自8月28日起证券交易印花税实施减半征收。"
    assert fact_relation("A股印花税调整", current, "CS-paper", INDUSTRIES, date(2023, 8, 27))[:3] == (
        "market", "market_rules", ("CN",)
    )


def test_current_publisher_date_does_not_extend_an_old_policy_window():
    text = "2023年11月8日沪深交易所发布再融资优化举措，要求前次募集资金已经得到充分使用。"
    assert timely_policy(text, date(2023, 11, 15), 21)
    assert not timely_policy(text, date(2024, 2, 27), 21)
    hypothetical = "行业研究机构给出的敏感性分析显示，若水电行业平均发电量增长10%，则利润总额增加40.7%。"
    industries = INDUSTRIES | {"公用事业": {"SW2021|801160"}}
    assert fact_relation("水电业绩和发电量", hypothetical, "CS-paper", industries, date(2016, 6, 29)) is None


def test_shared_context_checks_history_cutoff_and_instrument():
    published, _, available, _ = publication("2019-06-08")
    doc = {"scope": "industry", "lifetime_days": 12, "published_local_day": published, "available_at": available,
           "targets": ["SW2014|801180"]}
    entry = {"instrument_id": "CN-000001.SZ", "issuer_id": "CN-A", "industry_key": "SW2014|801180",
             "local_trade_date": date(2019, 6, 9), "asof_utc": available - timedelta(seconds=1)}
    assert not compact_evidence_applicable(doc, entry)
    entry["asof_utc"] = available
    assert compact_evidence_applicable(doc, entry)
    assert not compact_evidence_applicable(doc, entry | {"industry_key": "SW2021|801180"})
    assert not compact_evidence_applicable(doc, entry | {"local_trade_date": date(2019, 6, 20)})
    direct = doc | {"scope": "company", "instrument_id": "CN-000002.SZ", "issuer_id": "CN-A", "targets": []}
    assert not compact_evidence_applicable(direct, entry)
    assert compact_evidence_applicable(direct, entry | {"instrument_id": "CN-000002.SZ"})


def test_transferred_listing_uses_the_verified_historical_security():
    row = dict(evidence_issuer_id="CN-832317.BJ", published_local_day=date(2022, 5, 25))
    listings = ["CN-832317.BJ", "CN-688287.SH"]
    assert historical_instrument(row, listings, "CN-832317.BJ", None) == "CN-832317.BJ"
    assert historical_instrument(row, listings, "CN-688287.SH", None) == "CN-688287.SH"
    assert historical_instrument(row, listings, "CN-000001.SZ", None) is None


def test_old_fact_priority_uses_the_old_selected_positions_and_current_eligibility():
    class Timeline:
        documents = {}

    selection = M3Selection(Timeline(), None, {}, {"live": ("earlier", "chosen"), "stale": ("hidden",)})
    assert selection.previous_parts(("live", "stale"), ((1,), ()), ["live"]) == (("live", ("chosen",)),)


def test_only_an_identical_visible_annual_measure_can_be_dropped():
    doc = {"kind": "announcement", "document_class": "periodic", "title": "2023年年度报告"}
    item = disclosed_number(doc, "2023年度，公司实现营业收入为52.8亿元。")
    assert item == ("revenue_ttm", date(2023, 12, 31), 5_280_000_000)
    assert disclosed_number(doc, "2023年度，公司实现营业收入为52.8亿元，同比增长21%。") is None
    assert disclosed_number(doc, "预计营业收入为52.8亿元。") is None
    cutoff = datetime(2024, 4, 29, 15, 59, tzinfo=timezone.utc)
    own = {"issuer_id": "CN-A", "available_at": cutoff, "fiscal_period_end": item[1],
           "reporting_currency": "CNY", "revenue_ttm": 5_280_000_000}
    assert duplicate_in_snapshot(item, own, "CN-A", cutoff)
    assert not duplicate_in_snapshot(item, own, "CN-B", cutoff)
    assert not duplicate_in_snapshot(item, own | {"reporting_currency": "USD"}, "CN-A", cutoff)
    assert not duplicate_in_snapshot(item, own | {"available_at": cutoff + timedelta(seconds=1)}, "CN-A", cutoff)
    assert not duplicate_in_snapshot(item, own | {"fiscal_period_end": date(2024, 3, 31)}, "CN-A", cutoff)


def test_compact_render_removes_only_the_repeated_joint_fact():
    doc = dict(input_heading="中标项目 · 2019-01-01", input_parts=["中标1.5亿元。", "合同尚未签订。"],
               evidence_keys=["a", "b"])
    kept = nonduplicate_news_parts(doc, (0, 1), {"a"})
    assert kept == (1,)
    assert render_evidence(doc, kept) == "中标项目 · 2019-01-01\n合同尚未签订。"
    assert "中标1.5亿元" in render_evidence(doc)
