import re
from datetime import date

from kurumi.cn_text_corpus import html_body, parsed_html, unambiguous_name
from kurumi.cn_text_facts import news_actors, news_units, substantive
from kurumi.cn_text_sources import CNFIN_SOURCE, ECONREF_SOURCE, Capture, sha


class IssuerNames:
    names = re.compile(r"康希诺|生物股份|上海医药|同兴达")

    def mentions(self, text, day):
        return [(m.start(), m.end(), m[0], m[0]) for m in self.names.finditer(text)]


def test_legal_form_does_not_turn_another_ticker_into_a_transaction_party():
    day = date(2021, 1, 4)
    names = IssuerNames()
    joined = "该基金与康希诺生物股份公司、上海医药集团股份有限公司共同签署合作协议。"
    separate = "康希诺、生物股份和上海医药共同签署合作协议。"
    assert substantive(joined)
    assert dict(news_actors(joined, names, day)).keys() == {"康希诺", "上海医药"}
    assert dict(news_actors(separate, names, day)).keys() == {"康希诺", "生物股份", "上海医药"}


def test_material_profit_composition_and_reported_subscription_amount():
    text = "同兴达的1.11亿元归母净利润，几乎全部来自政府补贴。"
    subscription = "若按80亿的发行规模计算，上述三家股东将认购约34亿，接近发行总量的一半。"
    forecast = "拓维信息、如意集团等公司对2017年预计业绩进行了修正。"
    assert dict(news_actors(text, IssuerNames(), date(2020, 6, 16))).keys() == {"同兴达"}
    assert substantive(text)
    assert substantive(subscription)
    assert substantive(forecast)


def test_joint_context_uses_full_passage_after_clause_split_is_rejected():
    text = "项目仍需审批；根据上海医药年报介绍，康希诺中标疫苗采购项目，合同金额为1200万元。"
    span = (0, len(text), 1, text)
    assert list(news_units(text, span, IssuerNames(), date(2020, 6, 16))) == [
        (span, (("康希诺", "康希诺"),), True),
    ]


def test_robot_company_alias_requires_a_qualified_issuer_mention():
    for text in ("人形机器人赛道投资热度持续攀升", "地平线机器人公告完成再融资", "机器人产业：需求增长"):
        start = text.index("机器人")
        assert not unambiguous_name(text, "机器人", start, start + 3)
    for text in ("沈阳新松机器人自动化股份有限公司", "机器人（300024.SZ）发布快报",
                 "机器人全资子公司新松半导体引入战略投资者", "机器人近日披露年度报告"):
        start = text.index("机器人")
        assert unambiguous_name(text, "机器人", start, start + 3)


def test_industry_terms_and_unrelated_company_names_need_company_evidence():
    pairs = [
        ("太阳能", "通威太阳能获光伏硅片订单", "中节能太阳能股份有限公司公告"),
        ("新产业", "发展战新产业显著增加资本投入", "深圳市新产业生物医学工程股份有限公司"),
        ("金太阳", "注销安徽金太阳医药经营有限公司", "金太阳近期表示，钛合金应用成本大幅降低"),
    ]
    for name, unrelated, company in pairs:
        start = unrelated.index(name)
        assert not unambiguous_name(unrelated, name, start, start + len(name))
        start = company.index(name)
        assert unambiguous_name(company, name, start, start + len(name))


def test_economic_information_daily_requires_the_dated_headline_and_body(tmp_path):
    title = "公司把改造生产线列为本年重点"
    text = "公司计划改造三条生产线，预计下半年投产。"
    row = dict(provider=ECONREF_SOURCE, title=title, published_raw="2025-04-01")
    content = (f'<meta charset="utf-8"><title>经济参考网</title><table>'
               f'<tr><td class="black18"><b>{title}</b></td></tr>'
               f'<tr><td class="black12">2025-04-01 来源：经济参考报</td></tr>'
               f'<tr><td class="hei14"><table><tr><td class="black14"></td></tr><tr>'
               f'<td class="black14"><founder-content><p>{text}</p></founder-content>'
               f'</td></tr></table></td></tr></table>').encode()
    assert html_body(None, row, {}, payload=content) == text
    assert not html_body(None, row | {"published_raw": "2025-03-31"}, {}, payload=content)
    assert not html_body(None, row | {"title": "第三方公司的提醒"}, {}, payload=content)
    split = content.replace(text.encode(), (text * 5 + "（下转第三版）").encode())
    receipt = dict(source=ECONREF_SOURCE, query_status="ok", raw_hash=sha(split), retrieved_at="2025-04-02T08:00:00Z")
    capture = Capture(tmp_path / "capture")
    assert parsed_html(row, capture, receipt, payload=split)["parse_status"] == "partial"
    assert capture.texts.original(receipt["raw_hash"])["metadata"]["edition_continuation_markers"] == ["（下转第三版）"]
    assert capture.reusable(receipt)
    continuation_title = "（上接第一版）"
    tail = content.replace(title.encode(), continuation_title.encode()).replace(text.encode(), (text * 5).encode())
    tail_receipt = dict(receipt, raw_hash=sha(tail))
    assert parsed_html(row | {"title": continuation_title}, capture, tail_receipt, payload=tail)["parse_status"] == "partial"
    assert capture.texts.original(tail_receipt["raw_hash"])["metadata"]["edition_continuation_markers"] == [continuation_title]


def test_cnfin_requires_matching_sources_of_date_and_original_body():
    url = "https://www.cnfin.com/gs-lb/detail/20241231/4160000_1.html"
    row = dict(provider=CNFIN_SOURCE, source_url=url, title="", published_raw="2024-12-31",
               provider_time="2024-12-31T20:15:22.000+08:00")
    body = "公司去年用两条改造后的生产线交付设备，今年计划增加三条产线。"
    html = (f'<meta charset="utf-8"><meta name="publishdate" content="2024-12-31">'
            f'<meta property="og:url" content="{url}"><meta property="og:release_date" content="2024-12-31 20:15:22">'
            f'<div class="xhcj_content"><h1>公司计划新增产线</h1>'
            f'<div class="xhcj_detail_time">新华财经 | 2024年12月31日</div>'
            f'<div class="xhcj_summary">编者按</div><div class="xhcj_detail_main">'
            f'<p>{body}</p><div class="xhcj_statement">平台声明</div></div></div>').encode()
    for clock, expected in ((row["provider_time"], "2024-12-31 20:15:22"), ("2024-12-31T20:16:22+08:00", "2024-12-31")):
        document = dict(row, provider_time=clock)
        assert html_body(None, document, {}, payload=html) == body
        assert document["published_raw"] == expected
        assert document["title"] == "公司计划新增产线"
    assert not html_body(None, row | {"provider_time": "2025-01-02T20:15:22+08:00"}, {}, payload=html)
    assert not html_body(None, row | {"source_url": url.replace("4160000", "4160001")}, {}, payload=html)
