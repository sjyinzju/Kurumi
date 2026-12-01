"""Build the compact shared M3 financial-fact tables from verified source editions."""

from __future__ import annotations

import argparse
import json
import re
from collections import Counter, defaultdict
from concurrent.futures import ProcessPoolExecutor, as_completed
from pathlib import Path

import duckdb
import pyarrow as pa
import pyarrow.parquet as pq

from .cn_news_relevance import NUMERICAL, background_facts, broad_story_candidate, company_lifetime
from .cn_text_corpus import IdentityHistory, NativeBudget, evidence_spans, publication
from .cn_text_facts import OPERATING_EXPLANATION, PROTECTION, company_facts, fact_key, normal_literal
from .cn_text_index import UTC_TS, PartitionWriter
from .cn_text_sources import file_hash, read_json, sha, write_json
from .cn_text_store import TextStore, readable_pdf_ranges
from .text_input import COMPACT_TEXT_FORMAT

FORMAT = COMPACT_TEXT_FORMAT

FACTS = pa.schema([
    ("doc_version_id", pa.string()), ("kind", pa.string()), ("scope", pa.string()), ("topic", pa.string()),
    ("title", pa.string()), ("provider", pa.string()), ("source_url", pa.string()),
    ("published_local_day", pa.date32()), ("available_at", UTC_TS), ("time_precision", pa.string()),
    ("instrument_id", pa.string()), ("issuer_id", pa.string()), ("targets", pa.list_(pa.string())),
    ("lifetime_days", pa.int16()), ("document_class", pa.string()), ("version_group", pa.string()),
    ("event_thread", pa.string()), ("is_update", pa.bool_()), ("duplicate_group", pa.string()),
    ("input_heading", pa.string()), ("input_parts", pa.list_(pa.string())), ("evidence_keys", pa.list_(pa.string())),
    ("fact_tokens", pa.list_(pa.int16())), ("fact_scores", pa.list_(pa.int16())), ("heading_tokens", pa.int16()),
    ("same_fact_as_v9", pa.list_(pa.bool_())),
])

LEGACY_COLUMNS = (
    "doc_version_id", "original_version_id", "kind", "document_class", "title", "provider", "publisher",
    "source_url", "published_local_day", "published_raw", "available_at", "time_precision", "source_symbol", "source_section",
    "evidence_issuer_id", "parse_status", "parser", "raw_hash", "body_hash", "input_heading", "input_parts",
    "version_group", "event_thread", "duplicate_group", "correction_or_progress", "body_fact_markers",
    "evidence_keys",
)
SUBSTANCE = re.compile(
    r"中标|签订|签署|订单|合同|净利润|营业(?:总)?收入|每股收益|现金流|成本|盈利|亏损|产能|产量|"
    r"同比|环比|控股|表决权|回购|增持|减持|分红|派息|募集资金|债务|担保|终止|回复|变更|"
    r"行政处罚|立案|罚款|债券|还本付息|股份转让|对价|限制性股票|激励|股权|持股|应收|"
    r"差额补足|违约|疫情|主要由于|主要原因|可持续性|库存|提价|资质|特许"
)
OPERATIONAL = re.compile(
    r"营业(?:总)?收入|净利润|每股收益|现金流|主要原因|主要由于|导致|订单|中标|产能|"
    r"产量|销量|库存|开工率|毛利率|投产|取消|终止|判决|生效条件|最终能否|尚需"
)
HEADLINE_MINING = re.compile(
    r"合同|订单|中标|投产|减产|停产|供货|收购|股权|交易|资产重组|净利润|营业收入|一季度|半年报|"
    r"业绩|立案|处罚|市监局|合作|专利|药品获批|合资|并购|预亏|扭亏|停牌|退市|增持|减持|清算|赔付|"
    r"破产|诉讼|量产|出货|回购|交付|披露|项目|经营|融资"
)
ANNOUNCEMENT_STYLE = re.compile(r"证券代码.{0,45}(?:证券简称|公告编号)|公告编号.{0,22}关于")
EVENT_DETAIL = re.compile(
    r"交易对价|行权条件|业绩承诺|盈利预测|减值准备|计提比例|对赌|交易金额|合同总额|中标金额|"
    r"回购(?:价格|上限|金额)|增持(?:金额|价格|比例)|支付(?:价款|对价)|补偿(?:金额|义务)|"
    r"累计订单|供货量|销量|重大合同|借款余额|收益率|偿债|还款|现金流|净利润|营业收入|"
    r"扣非|每股收益|营业利润|实际控制人|标的(?:股权|公司)|审议通过|监管问询|被立案"
)
CONTINUING_DETAIL = re.compile(
    r"^\s*(?:其中|该(?:公司|项目|合同|交易|协议)|本次(?:交易|合同|协议|项目)|"
    r"其(?:中|后|在)|此外[，,]|同时[，,]|截至目前|该事项|上述(?:合同|交易|协议|项目))"
)
MATERIAL_STATE = re.compile(
    r"尚[需未待]|不确定|未生效|尚未(?:签订|收到|完成|过户|取得|履行)|"
    r"拟(?:终止|转让|计提|支付|收购|调整)|不能|并未|无效|未达标|条件成就|"
    r"截至目前|分期支付|未安排|最终以|以.{4,25}为准|不能完成|不存在"
)
NON_ECONOMIC = re.compile(
    r"本公司及董事会全体成员保证|董事会及全体董事保证|不存在任何虚假记载|"
    r"具备任职资格，不存在|不违反.{0,15}公司章程|监事会全体成员保证|仅供参考|"
    r"文章来源[：:]|责任编辑[：:]|来源[：:]\s*(?:新华社|中国证券报|上海证券报|证券时报)[。.]?$|"
    r"查阅本报告|点击查看原文|未经授权.{0,18}转载"
)
ATTRIBUTED = re.compile(r"^(?:\s*[⊙○●]?[本报特约]{0,3}记者\s*[^ ，。]{2,14}[ \u3000]+|"
                        r"\s*据(?:新华社|本报)(?:记者)?(?:消息|报道)[，,]\s*)")
USEFUL_LENGTH = 1560


def fact_importance(text, doc_class):
    comparison = any(item in text for item in ("同比", "环比", "上年同期", "第四季度", "报告期末"))
    substantive = bool(SUBSTANCE.search(text))
    explicit = bool(NUMERICAL.search(text))
    concrete = bool(OPERATIONAL.search(text))
    guard = bool(PROTECTION.search(text))
    causal = bool(OPERATING_EXPLANATION.search(text))
    return (3 + int(substantive) * 3 + int(explicit) * 2 + int(concrete) * 3 + int(guard) * 3
            + int(causal) * 3 + int(comparison and doc_class == "periodic"))


def compact_fact(text):
    text = ATTRIBUTED.sub("", text.strip())
    # Remove footer chrome only if the whole passage is administrative.
    if not SUBSTANCE.search(text) and NON_ECONOMIC.search(text):
        return ""
    return text


def clean_candidates(row, cls, before, after, budget, *, news_impact=0):
    """Keep old whole facts eligible and merge newly extracted evidence without hard truncation."""
    candidates = {}
    keys = set()
    for text, key, legacy in (
        [(t, k, True) for t, k in before] + [(t, k, False) for t, k in after]
    ):
        literal = compact_fact(text)
        if not literal or len(literal) > USEFUL_LENGTH and not legacy:
            continue
        norm = normal_literal(literal)
        if not norm or norm in candidates or key in keys:
            continue
        score = fact_importance(literal, cls) + news_impact
        # Compact storage excludes low-information new candidates that only match layout patterns.
        if not legacy and cls in {"periodic", "event"} and score < 8:
            continue
        candidates[norm] = (literal, key, legacy, score)
        keys.add(key)
    ordered = list(candidates.values())
    costs = budget.counts([x[0] for x in ordered]) if ordered else []
    return [(t, k, c, cost, value) for (t, k, c, value), cost in zip(ordered, costs, strict=True)
            if cost > 0 and (c or cost <= 550)]


def catalog_row(row, instrument, issuer, facts, budget, *, scope, topic, targets, age, heading=None, new_ref=None):
    if not facts or not row.get("available_at") or not row.get("title"):
        return None
    publish = row["published_local_day"]
    heading = heading or row.get("input_heading") or f"{row['title']}\n{row.get('publisher') or row['provider']} · {publish}"
    keys = [x[1] for x in facts]
    if len(set(keys)) != len(keys):
        raise ValueError(f"Repeated normalized fact in {row.get('doc_version_id')}")
    # Keep evidence ordering stable. The index uses these exact positions.
    ref = new_ref or row["doc_version_id"]
    return dict(
        doc_version_id=ref, kind=row["kind"], scope=scope, topic=topic, title=row["title"], provider=row["provider"],
        source_url=row.get("source_url"), published_local_day=publish, available_at=row["available_at"],
        time_precision=row["time_precision"], instrument_id=instrument, issuer_id=issuer,
        targets=list(targets), lifetime_days=age, document_class=row["document_class"],
        version_group=row.get("version_group") or ref, event_thread=row.get("event_thread"),
        is_update=bool(row.get("correction_or_progress")), duplicate_group=row.get("duplicate_group") or ref,
        input_heading=heading, input_parts=[x[0] for x in facts], evidence_keys=keys,
        fact_tokens=[x[3] for x in facts], fact_scores=[x[4] for x in facts], heading_tokens=budget.count(heading),
        same_fact_as_v9=[x[2] for x in facts],
    )


def actor_spans(row, body, identity, instrument=None):
    facts_row = row | {"symbol": row.get("source_symbol"), "section": row.get("source_section")}
    if row["kind"] == "announcement":
        if instrument is None:
            return {}
        relations = identity.issuer_links(instrument, "verified_v9_issuer")
    else:
        relations = identity.associate(facts_row, body, row["published_local_day"])
    store = _worker["store"]
    if row["parse_status"] == "partial":
        receipt = store.original(row["raw_hash"])
        if not receipt or not (ranges := readable_pdf_ranges(body, receipt)):
            return {}
        facts_row["_readable_ranges"] = ranges
    return company_facts(facts_row, body, identity, row["published_local_day"], relations)


def rerender_issuer(row, instrument, issuer, extracted, budget):
    existing = list(zip(row.get("input_parts") or (), row.get("evidence_keys") or (), strict=True))
    name = (row.get("input_heading") or "").split("\n", 1)[0] or row.get("source_symbol")
    new = []
    for ((actor, display_name), spans) in extracted.items():
        if actor == instrument:
            name = display_name or name
            new.extend((s[-1], fact_key(issuer, name, s[-1])) for s in spans)
    age = (company_lifetime(row["title"] + "".join(part for part, _ in existing[:4] + new[:3]))
           if row["kind"] == "news" else (180 if row["document_class"] == "periodic" else 30))
    facts = clean_candidates(row, row["document_class"], existing, new, budget)
    heading = None
    if row["kind"] == "news":
        heading = f"{name or issuer} · {row['publisher'] or row['provider']} · {row['published_local_day']}"
    return catalog_row(row, instrument, issuer, facts, budget, scope="company", topic=row["document_class"],
                       targets=(), age=age, heading=heading)


def indirect_rows(row, full_body, identity, budget):
    groups = defaultdict(list)
    for fact in background_facts(row["title"], full_body, row["provider"], identity.industries,
                                 row["published_local_day"]):
        groups[(fact.scope, fact.topic, fact.targets, fact.lifetime, fact.impact)].append(fact.text)
    day = row["published_local_day"]
    for (scope, topic, targets, age, impact), pieces in sorted(groups.items()):
        src_key = "|".join((row["source_url"] or row["doc_version_id"], str(day), topic, ",".join(targets)))
        ref = f"{day.year}:" + sha(src_key.encode())[:32]
        raw_facts = [(t, fact_key(scope + "|" + topic, None, t)) for t in pieces]
        facts = clean_candidates(row, "news", (), raw_facts, budget, news_impact=impact)
        # Independence relies on publication plus a specific economic fact. Do not copy the broad source classification.
        candidate = catalog_row(row | {"version_group": ref, "event_thread": None, "duplicate_group": ref},
                                None, None, facts, budget, scope=scope, topic=topic, targets=targets,
                                age=age, new_ref=ref,
                                heading=f"{row['title']}\n{row['publisher'] or row['provider']} · {day}")
        if candidate:
            yield candidate


_worker = {}


def worker_init(identity, checkpoint, store, replay, issuer_replay, context_replay):
    issuer_instruments = defaultdict(list)
    for instrument, issuer in identity.issuers.items():
        issuer_instruments[issuer].append(instrument)
    _worker.update(identity=identity, budget=NativeBudget(checkpoint), store=TextStore(store),
                   issuer_instruments=issuer_instruments, replay=replay, issuer_replay=issuer_replay,
                   context_replay=context_replay)


def legacy_news_actor_rows(row, full_body, identity, budget, *, include_connected=False):
    if ANNOUNCEMENT_STYLE.search(full_body[:200]) and "特此公告" in full_body:
        return
    for (instrument, name), spans in actor_spans(row, full_body, identity).items():
        if include_connected:
            passages = connected_events(row, full_body, identity, instrument)
            spans = [*spans, *(p for items in passages.values() for p in items)]
        issuer = identity.issuers[instrument]
        start = row["published_local_day"]
        ref = f"{start.year}:" + sha(f"m3|{row['doc_version_id']}|{issuer}".encode())[:32]
        clone = row | {"doc_version_id": ref, "version_group": ref, "input_heading": None,
                       "input_parts": (), "evidence_keys": (), "publisher": row.get("publisher")}
        candidate = rerender_issuer(clone, instrument, issuer, {(instrument, name): spans}, budget)
        if candidate:
            yield candidate


def connected_events(row, body, identity, instrument):
    """Recover complete high-value passages lost at sentence or layout boundaries."""
    if len(body) > (14_000 if row["kind"] == "news" else 47_000):
        return {}
    day = row["published_local_day"]
    direct_story = row["kind"] == "news"
    if direct_story:
        head = {issuer for _, _, issuer, _ in identity.mentions(row["title"], day)}
        if head != {instrument}:
            return {}
    name = identity.name_at(instrument, day) or row["publisher"] or row["source_symbol"]
    previous = None
    found = []
    for start, end, page, text in evidence_spans(body):
        if not 22 <= len(text) <= 480 or not text.endswith(("。", "；", "！", "？", "”")):
            previous = None
            continue
        if direct_story:
            mentions = {issuer for _, _, issuer, _ in identity.mentions(text, day)}
            if mentions and mentions != {instrument}:
                previous = None
                continue
            if mentions == {instrument}:
                previous = (start, end, page)
            elif not (previous and previous[2] == page and start - previous[1] <= 12 and CONTINUING_DETAIL.match(text)):
                previous = None
                continue
        if EVENT_DETAIL.search(text) and (NUMERICAL.search(text) or MATERIAL_STATE.search(text)):
            found.append((start, end, page, text))
    return {(instrument, name): found} if found else {}


def historical_instrument(row, instruments, verified_document_instrument, identity):
    issuer = row["evidence_issuer_id"]
    if verified_document_instrument is not None:
        return verified_document_instrument if verified_document_instrument in instruments else None
    if len(instruments) == 1:
        return instruments[0]
    if issuer and row.get("source_symbol"):
        chosen = identity.from_code(row["source_symbol"], None, row["published_local_day"])
        if chosen in instruments:
            return chosen
    return None


def instrument_links(path):
    result = {}
    ambiguous = set()
    for batch in pq.ParquetFile(path).iter_batches(batch_size=4096, columns=["doc_version_id", "entity_type", "entity_id"]):
        for row in batch.to_pylist():
            if row["entity_type"] != "instrument":
                continue
            ref, instrument = row["doc_version_id"], row["entity_id"]
            if ref in result and result[ref] != instrument:
                ambiguous.add(ref)
            result[ref] = instrument
    return {key: value for key, value in result.items() if key not in ambiguous}


def year_job(task):
    year, path, overlay_files, target = task
    identity, budget, store = (_worker[k] for k in ("identity", "budget", "store"))
    target.mkdir(parents=True, exist_ok=True)
    writer = PartitionWriter(target, FACTS)
    counts = Counter()
    processed = set()
    def emit(candidate):
        if candidate is None:
            return
        ref = candidate["doc_version_id"]
        if ref in processed:
            raise ValueError(f"Repeated compact document {ref}")
        processed.add(ref)
        counts[f"selected/{candidate['kind']}/{candidate['scope']}"] += 1
        counts[f"facts/{candidate['kind']}/{candidate['scope']}"] += len(candidate["input_parts"])
        counts[f"provider/{candidate['provider']}/{candidate['scope']}"] += 1
        writer.write(year, candidate)

    body_hash_seen = set()
    links_path = path.parents[2] / "document_entities" / path.parent.name / path.name if path is not None else None
    linked_instruments = instrument_links(links_path) if links_path and links_path.is_file() else {}
    batches = pq.ParquetFile(path).iter_batches(batch_size=2048, columns=list(LEGACY_COLUMNS)) if path else ()
    for batch in batches:
        for row in batch.to_pylist():
            counts[f"previous/{row['kind']}/records"] += 1
            if not row["available_at"] or not row["published_local_day"] or not row["title"]:
                continue
            original = row["doc_version_id"] == row["original_version_id"]
            prior = bool(row["input_parts"] and row["evidence_issuer_id"])
            needs_news_replay = (
                prior and row["kind"] == "news" and row["parse_status"] == "ok" and row["body_hash"]
                and row["body_fact_markers"] > len(row["input_parts"]) and _worker["issuer_replay"]
            )
            special_context = _worker["context_replay"]
            needs_context = (
                special_context and prior and row["parse_status"] == "ok" and row["body_hash"]
                and (row["kind"] == "news" or row["document_class"] == "event")
                and HEADLINE_MINING.search(row["title"])
            )
            if (_worker["issuer_replay"] or special_context) and not (needs_news_replay or needs_context):
                continue
            issuer = row["evidence_issuer_id"]
            instruments = _worker["issuer_instruments"].get(issuer, ())
            instrument = historical_instrument(row, instruments, linked_instruments.get(row["doc_version_id"]), identity)
            needs_replay = needs_news_replay or needs_context or (
                prior and _worker["replay"] and row["kind"] == "announcement" and
                row["body_hash"] and row["body_fact_markers"] > len(row["input_parts"])
            )
            body = None
            if needs_replay:
                body = store.read(row["body_hash"])
                counts[f"read/{row['kind']}"] += 1
            if prior and instrument:
                facts = (connected_events(row, body, identity, instrument) if needs_context else
                         actor_spans(row, body, identity, instrument) if needs_replay else {})
                compact = rerender_issuer(row, instrument, issuer, facts, budget)
                if not special_context or compact and any(not item for item in compact["same_fact_as_v9"]):
                    emit(compact)
            elif prior:
                counts["previous/unresolved_issuer"] += 1
            if _worker["issuer_replay"] or special_context:
                continue
            if row["kind"] != "news" or not original or row["parse_status"] != "ok" or not row["body_hash"]:
                continue
            wide = broad_story_candidate(row["title"], row["provider"])
            new_actor = not prior and bool(HEADLINE_MINING.search(row["title"]))
            if not (wide or new_actor):
                continue
            edition = (row["body_hash"], row["published_local_day"])
            if edition in body_hash_seen:
                counts["read/exact_same_day_news_edition"] += 1
                continue
            body_hash_seen.add(edition)
            body = store.read(row["body_hash"])
            counts["read/news"] += 1
            if wide:
                for candidate in indirect_rows(row, body, identity, budget):
                    emit(candidate)
            if new_actor:
                for candidate in legacy_news_actor_rows(row, body, identity, budget):
                    emit(candidate)
        n = counts["previous/news/records"] + counts["previous/announcement/records"]
        if n and n // 8000 != (n - len(batch)) // 8000:
            print(f"{year} facts {n:,} source versions reviewed, {len(processed):,} admitted", flush=True)
    for source in overlay_files:
        with source.open(encoding="utf-8") as lines:
            for text in lines:
                overlay = json.loads(text)
                day, _, stamp, precision = publication(overlay["published_raw"])
                if not day or day.year != year or not stamp or overlay.get("kind", "news") != "news":
                    continue
                body = overlay["body"]
                overlay_key = sha(body.encode())
                if (edition := (overlay_key, day)) in body_hash_seen:
                    counts["new/same_body"] += 1
                    continue
                body_hash_seen.add(edition)
                ref = f"{day.year}:" + sha(overlay["source_url"].encode())[:32]
                row = overlay | {"kind": "news", "document_class": "news", "parse_status": "ok",
                                 "doc_version_id": ref, "publisher": overlay.get("publisher"),
                                 "source_section": overlay.get("section"),
                                 "published_local_day": day, "available_at": stamp, "time_precision": precision}
                counts[f"new/source/{overlay['provider']}"] += 1
                for candidate in indirect_rows(row, body, identity, budget):
                    emit(candidate)
                if HEADLINE_MINING.search(row["title"]):
                    for candidate in legacy_news_actor_rows(row, body, identity, budget, include_connected=True):
                        emit(candidate)
    if not processed:
        directory = target / f"year={year}"
        directory.mkdir(parents=True, exist_ok=True)
        pq.write_table(pa.Table.from_pylist([], schema=FACTS), directory / "part.parquet", compression="zstd")
    else:
        writer.close()
    return year, dict(counts)


def build_catalog(numeric, legacy, tokenizer, output, overlays, workers, years, replay, *, overlay_only=False,
                  issuer_replay=False, context_replay=False):
    output.mkdir(parents=True, exist_ok=True)
    con = duckdb.connect(config={"threads": "4", "memory_limit": "3GB", "temp_directory": str(output / ".spill")})
    try:
        identity = IdentityHistory(con, numeric)
    finally:
        con.close()
    manifest = read_json(legacy / "manifest.json")
    store = (legacy / (manifest.get("body_store", ".") if overlay_only else manifest["body_store"])).resolve()
    previous_parts = sorted((legacy / "documents").glob("year=*/part.parquet"))
    stamp = sha(json.dumps([file_hash(legacy / "manifest.json"), replay, overlay_only, issuer_replay, context_replay,
                            [file_hash(s) for s in overlays],
                            file_hash(Path(__file__)), file_hash(Path(__file__).with_name("cn_news_relevance.py"))]).encode())
    tasks = []
    results = {}
    for p in previous_parts:
        year = int(p.parent.name.split("=")[1])
        if year not in years:
            continue
        receipt = output / f"year={year}" / "_build.json"
        if receipt.is_file():
            saved = read_json(receipt)
            if saved["build"] != stamp or file_hash(receipt.with_name("part.parquet")) != saved["sha256"]:
                raise ValueError(f"Staged fact table source or rules changed: {receipt.parent}")
            results[year] = saved
            continue
        tasks.append((year, None if overlay_only else p, overlays, output))
    if tasks:
        with ProcessPoolExecutor(max_workers=workers, initializer=worker_init,
                                 initargs=(identity, tokenizer, store, replay, issuer_replay, context_replay)) as pool:
            for f in as_completed([pool.submit(year_job, task) for task in tasks]):
                year, counts = f.result()
                path = output / f"year={year}" / "part.parquet"
                if not path.is_file():
                    raise ValueError(f"Empty facts partition {year}")
                receipt = dict(build=stamp, sha256=file_hash(path), counts=counts)
                write_json(path.with_name("_build.json"), receipt)
                results[year] = receipt
                print(f"{year}: {sum(n for k, n in counts.items() if k.startswith('selected/')):,} compact evidence records", flush=True)
    return results


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    for name in ("numeric", "legacy", "tokenizer", "output"):
        cli.add_argument("--" + name, type=Path, required=True)
    cli.add_argument("--public-jsonl", action="append", type=Path, default=[])
    cli.add_argument("--workers", type=int, default=5)
    cli.add_argument("--years", nargs="+", type=int, default=list(range(2014, 2027)))
    cli.add_argument("--without-announcement-replay", action="store_true")
    which = cli.add_mutually_exclusive_group()
    which.add_argument("--public-only", action="store_true")
    which.add_argument("--replay-capped-company-news", action="store_true")
    which.add_argument("--replay-connected-context", action="store_true")
    args = cli.parse_args()
    build_catalog(args.numeric, args.legacy, args.tokenizer, args.output,
                  args.public_jsonl, args.workers, args.years, not args.without_announcement_replay,
                  overlay_only=args.public_only, issuer_replay=args.replay_capped_company_news,
                  context_replay=args.replay_connected_context)


if __name__ == "__main__":
    main()
