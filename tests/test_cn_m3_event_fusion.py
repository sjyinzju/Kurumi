from datetime import UTC, date, datetime

from kurumi.cn_m3_event_fusion import compact_event_part, fuse_sections
from kurumi.cn_m3_semantics import numeric_marks


def evidence(ref, title, text, *, kind="news", year=2023, day=4, hour=2, issuer="issuer", update=False):
    return ({
        "doc_version_id": str(ref),
        "scope": "company",
        "issuer_id": issuer,
        "instrument_id": "CN-" + issuer,
        "kind": kind,
        "is_update": update,
        "title": title,
        "input_heading": f"某公司 · {year}-01-{day:02}" if kind == "news" else title,
        "published_local_day": date(year, 1, day),
        "available_at": datetime(year, 1, day, hour, tzinfo=UTC),
        "input_parts": [text],
    }, (0,))


def test_fuses_complementary_contract_facts_at_their_published_vintage():
    news = [
        evidence(1, "某公司签订设备采购合同", "某公司签订12亿元设备采购合同，预计两年内交付。"),
        evidence(2, "某公司获得重大设备订单", "某公司获得重大设备订单，合同金额12亿元，约占上一年度营业收入的20%。",
                 hour=3),
    ]
    filing = evidence(3, "有关设备采购合同交付与验收的公告",
                      "上述合同尚需客户验收，收入确认将根据实际交付进度进行。",
                      kind="announcement", hour=4)
    before = fuse_sections(news, ())
    after = fuse_sections(news, [filing])
    assert len(after["news"]) == 1
    assert not after["announcements"]
    story = after["news"][0]
    assert story.count("12亿元") == 1
    assert "预计两年内交付" in story
    assert "约占上年营收20%" in story
    assert "客户验收" in story and "将按实际交付进度" in story
    assert "客户验收" not in before["news"][0]
    assert "客户验收" in fuse_sections((), [filing])["announcements"][0]


def test_different_amounts_or_issuers_stay_separate():
    left = evidence(1, "某公司签订设备采购合同", "某公司签订12亿元设备采购合同。")
    right = evidence(2, "某公司签订设备采购合同", "某公司签订13亿元设备采购合同。")
    unrelated = evidence(3, "某公司签订设备采购合同", "某公司签订12亿元设备采购合同。", issuer="second")
    assert len(fuse_sections([left, right, unrelated], ())["news"]) == 3


def test_update_and_forecast_keep_their_original_frames():
    report = evidence(1, "某公司2022年第三季度报告", "归母净利润8亿元。", kind="announcement")
    updated = evidence(2, "某公司2022年第三季度报告更正", "归母净利润由8亿元更正为7亿元。",
                       kind="announcement", day=5, update=True)
    forecast = evidence(3, "某公司2022年第三季度业绩预告", "预计归母净利润约8亿元。")
    rendered = fuse_sections([forecast], [report, updated])
    assert "预计归母" in rendered["news"][0]
    assert len(rendered["announcements"]) == 2
    assert "更正为7亿元" in rendered["announcements"][1]


def test_independent_statistical_reporting_needs_the_same_metric_period_and_value():
    def macro(ref, title, text):
        row, positions = evidence(ref, title, text)
        row.update(scope="macro", issuer_id=None, source_url=f"https://example.{ref}",
                   topic="prices", targets=["CN"])
        return row, positions

    first = macro(1, "2023年1月物价", "国家统计局发布2023年1月居民消费价格同比上涨2.3%。")
    second = macro(2, "2023年1月消费价格", "全国2023年1月居民消费价格同比上涨2.3%。食品价格同比上涨6%。")
    different_month = macro(3, "2023年2月消费价格", "全国2023年2月居民消费价格同比上涨2.3%。")
    result = fuse_sections([first, second, different_month], ())["news"]
    assert len(result) == 2
    assert "食品价格同比上涨6%" in result[0]
    assert "2023年2月" in result[1]


def test_financial_table_rewrite_preserves_sign_units_and_other_qualifiers():
    text = "单位：元 币种：人民币\n营业收入|12,360.00|-392.1200|0.00%\n预计值需验收"
    assert compact_event_part(text) == "单位：人民币元\n营业收入|12360|-392.12|0%\n预计值需验收"
    original = "单位：元 币种:人民币 审计类型：未经审计\n本报告期|上年同期|同比增减\n营业收入|12,360.00|392.1200|0.00%"
    assert compact_event_part(original, dated=True) == (
        "单位：人民币元，未经审计\n本期|上年同期|同比\n营业收入|12360|392.12|0.00%"
    )


def test_cross_day_event_uses_the_transaction_date_and_keeps_the_later_source_clock():
    claim = "某公司1月3日增持本公司500万股，占总股本2%。"
    article = evidence(1, "某公司发布控股股东增持进展", claim)
    original = evidence(2, "增持股份情况公告", claim + "增持交易仍需完成股份登记。",
                        day=5, kind="announcement")
    article[0]["source_url"] = "https://publisher.example/story"
    original[0]["source_url"] = "https://exchange.example/announcement"
    independent = fuse_sections([article], [original])
    assert independent["news"] and independent["announcements"]
    combined = fuse_sections([article], [original], cross_day=True)
    assert not combined["announcements"]
    assert "公告 · 2023-01-05" in combined["news"][0]
    assert combined["news"][0].count(claim) == 1
    assert "增持交易仍需完成股份登记" in combined["news"][0]
    before = fuse_sections([article], [], cross_day=True)
    assert "股份登记" not in before["news"][0]
    original[0]["is_update"] = True
    assert fuse_sections([article], [original], cross_day=True)["announcements"]


def test_relative_statements_keep_each_publication_context():
    dated = "某公司1月3日增持本公司500万股，占总股本2%。"
    relative = "公司本月还将披露股东后续增持股份的具体安排。"
    article = evidence(1, "某公司股东增持进展", dated + relative)
    filing = evidence(2, "增持股份情况公告", dated + relative, day=5, kind="announcement")
    article[0]["source_url"] = "https://publisher.example/story"
    filing[0]["source_url"] = "https://exchange.example/announcement"
    groups = fuse_sections([article], [filing], cross_day=True)
    assert not groups["announcements"]
    assert groups["news"][0].count(dated) == 1
    assert groups["news"][0].count(relative) == 2


def test_event_detail_preserves_measured_products_units_and_comparison():
    lead = "2020年8月中旬，国家统计局监测的流通市场"
    original = [
        lead + "烧碱(液碱,32%)均价469.4元/吨，较上期变动-12.4元/吨（-2.6%）。",
        lead + "硫酸(98%)均价105.0元/吨，较上期变动0.0元/吨（0.0%）。",
    ]
    row, _ = evidence(1, "化工品市场价格", original[0])
    row.update(scope="industry", topic="industry_price", provider="NBS-production-material-decade",
               input_parts=original)
    plain = fuse_sections([(row, (0, 1))], (), cross_day=True)["news"][0]
    compact = fuse_sections([(row, (0, 1))], (), cross_day=True, detail=True)["news"][0]
    assert plain.count("2020年8月中旬") == 2
    assert compact.count("2020年8月中旬") == 1
    assert "流通市场均价（较上期）" in compact
    assert "烧碱(液碱,32%) 469.4元/吨，变动-12.4元/吨（-2.6%）" in compact
    assert "硫酸(98%) 105.0元/吨，变动0.0元/吨（0.0%）" in compact
    assert set(numeric_marks(" ".join(original))) <= set(numeric_marks(compact))


def test_event_detail_reuses_a_proven_contract_amount_and_preserves_the_condition():
    initial = evidence(1, "某公司签订设备采购合同", "某公司签订12亿元设备采购合同，预计两年内交付。")
    confirmation = evidence(
        2, "设备采购合同付款条件公告", "合同金额为12亿元，收入确认取决于客户验收。",
        kind="announcement", hour=4,
    )
    plain = fuse_sections([initial], [confirmation], cross_day=True)["news"][0]
    compact = fuse_sections([initial], [confirmation], cross_day=True, detail=True)["news"][0]
    assert plain.count("12亿元") == 2
    assert compact.count("12亿元") == 1
    assert "预计两年内交付" in compact
    assert "收入确认取决于客户验收" in compact
    assert "公告 · 2023-01-04" in compact



def test_shared_revenue_values_keep_two_accounting_roles_and_column_periods():
    table = (
        "单位：元\n项目|本期金额|上期金额\n"
        "一、营业总收入|299,999,843.20|-39,280,200.01\n"
        "其中：营业收入|299,999,843.20|-39,280,200.01\n"
        "一、营业总收入|82|20\n其中：营业收入|80|20"
    )
    filing = evidence(1, "某公司2022年年度报告", table, kind="announcement")
    filing[0]["document_class"] = "periodic"
    original = fuse_sections((), [filing], cross_day=True, detail=True)["announcements"][0]
    compact = fuse_sections((), [filing], cross_day=True, detail=True, shared_values=True)["announcements"][0]
    assert original.count("299999843.2") == 2
    assert "金额|本期|上期" in compact
    assert "营业总收入（其中营业收入同值）|299999843.2|-39280200.01" in compact
    assert "一、营业总收入|82|20\n其中：营业收入|80|20" in compact
    assert set(numeric_marks(original)) == set(numeric_marks(compact))

    filing[0]["document_class"] = "event"
    assert "其中营业收入同值" not in fuse_sections((), [filing], cross_day=True, shared_values=True)["announcements"][0]


def test_monthly_industry_fusion_shares_only_the_same_original_release():
    def measurement(ref, sector, rates, *, hour=2):
        row, positions = evidence(ref, f"{sector} · 2022年12月工业出厂价", f"2022年12月全国{sector}出厂价格{rates}。",
                                  hour=hour)
        row.update(scope="industry", provider="NBS-industry-monthly-original", issuer_id=None,
                   topic="industry_price", source_url="https://example.com/january-release", targets=[str(ref)])
        row["input_heading"] = row["title"] + "\n国家统计局 · 2023-01-04"
        return row, positions

    coal = measurement(1, "煤炭开采和洗选业", "环比0.8%，同比-2.7%")
    metals = measurement(2, "黑色金属矿采选业", "环比1.1%，同比-6.7%")
    later = measurement(3, "石油和天然气开采业", "环比-8.3%，同比14.4%", hour=3)
    groups = fuse_sections([coal, metals, later], (), cross_day=True, detail=True, shared_values=True)["news"]
    assert len(groups) == 2 and groups[0].count("国家统计局") == 1
    assert "煤炭开采和洗选业出厂价格环比0.8%，同比-2.7%" in groups[0]
    assert "黑色金属矿采选业出厂价格环比1.1%，同比-6.7%" in groups[0]
    assert "石油和天然气开采业" in groups[1]
