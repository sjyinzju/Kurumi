from types import SimpleNamespace

from kurumi.cn_m3_text_index import DatedSelection


def test_background_exchange_keeps_issuer_facts_and_protected_clauses():
    def article(ref, scope, text, *, provider="paper", topic="prices"):
        return dict(doc_version_id=ref, kind="news", scope=scope, topic=topic, provider=provider,
                    is_update=False, input_heading="资料 · 2023-03-15", input_parts=[text],
                    fact_tokens=[30], fact_scores=[14], heading_tokens=10)

    docs = [
        article("opinion", "macro", "市场情绪逐步改善，部分专家预计后续预期回稳。"),
        article("primary", "macro", "物价同比上涨1.8%。", provider="NBS"),
        article("secondary_data", "macro", "财政部数据显示，2019年全国公共预算收入增长3.8%。"),
        article("market_view_with_measurement", "market", "分析师表示，周度成交额增加15%。"),
        article("rule", "macro", "新规正式生效，调整相关品种的抵押品适用范围。"),
        article("issuer", "company", "专家预计某公司业务表现趋稳。"),
        article("only_market", "market", "某券商认为市场情绪将趋稳。"),
    ]
    timeline = SimpleNamespace(documents={d["doc_version_id"]: d for d in docs})
    selection = DatedSelection(timeline, None, {})
    donors = selection.background_donors(tuple(timeline.documents), ((0,),) * len(docs))
    assert donors == ((44, "opinion", 0, True), (44, "only_market", 0, True))

    no_peer = selection.background_donors(("opinion",), ((0,),))
    assert no_peer == ()
