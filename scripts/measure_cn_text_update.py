"""Count the facts in indexed excerpts on the fixed and V3 supervised populations."""

from __future__ import annotations

import argparse
import json
import re
from collections import Counter, defaultdict
from datetime import date
from inspect import getfile
from pathlib import Path

import duckdb
import pyarrow as pa

from kurumi.cn_text_index import LOOKBACK, SPLIT_COUNTS, checked_anchor
from kurumi.cn_text_facts import ANNUAL_COLUMNS, policy_template
from kurumi.cn_text_sources import file_hash, read_json, sha, write_json
from kurumi.numeric_loader import FINANCIALS
from verify_cn_text import view

BUSINESS = re.compile(
    r"中标|中选|订单|合同|履约|回购|增持|减持|质押|股权转让|收购|重组|终止本次|冻结|解禁|"
    r"战略合作|框架协议|合作协议|技术许可|服务项目|交割|不再续签|"
    r"立案|处罚|罚款|判决|仲裁|起诉|被诉|违约|逾期|偿债|资金占用|担保|审计意见|持续经营|"
    r"公开谴责|通报批评|监管警示|保留意见|无法表示意见|"
    r"投产|开工|减产|停产|复产|产能|生产基地|许可证|批复|事故|客户|供应商|分部|分产品|"
    r"(?:主要原因|主要系|主要由于|受[^，。]{2,28}影响|新增限制|经营变化)"
)
TEMPLATE = re.compile(r"敬请投资者|误导性陈述|重大遗漏|详见.{0,10}(?:披露|网站)|审议通过.{0,16}工作报告")
METRICS = (
    ("revenue_ttm", r"营业(?:总)?收入"), ("net_income_parent_ttm", r"归属于.{0,20}净利润"),
    ("operating_cashflow_ttm", r"经营活动.{0,14}现金流量净额"),
    ("assets", r"总资产|资产总计"), ("liabilities", r"负债合计|总负债"),
    ("parent_equity", r"归属于.{0,22}(?:净资产|所有者权益)"),
)
SCALES = {"元": 1, "千元": 1_000, "万元": 10_000, "亿元": 100_000_000}
REPORT_PERIOD = re.compile(r"(20\d{2})\s*年\s*(年度|半年度|第一季度|第三季度|一季|三季|中期)")
CUMULATIVE_PERIOD_HEADER = re.compile(r"^年初至报告期末[ \t]*(?:\||$)", re.M)
UNIT = re.compile(r"(?:单位\s*[:：]\s*(?:人民币)?|[（(](?:人民币)?)([千万元亿]*元)")
PERIOD = {"年度": (12, 31), "第一季度": (3, 31), "一季": (3, 31), "第三季度": (9, 30),
          "三季": (9, 30), "半年度": (6, 30), "中期": (6, 30)}
MEASUREMENT = pa.struct([("field", pa.string()), ("period", pa.date32()), ("amount", pa.float64()),
                         ("precision", pa.float64()), ("comparable_window", pa.bool_())])


def classify(part, title, document_class, *, recognize_cumulative_header=False):
    """Conservative evidence rubric. Unknown units or reporting periods remain unclassified."""
    concrete = bool(BUSINESS.search(part) and not TEMPLATE.search(part))
    match = REPORT_PERIOD.search(title) if document_class == "periodic" else None
    date_header = ANNUAL_COLUMNS.search(part)
    if (not match or not (re.search(r"本报告期|本期金额|本期末|本季度|本年末", part)
            or date_header and match[1] in date_header[0]
            or recognize_cumulative_header and CUMULATIVE_PERIOD_HEADER.search(part)) or re.search(r"美元|港币", part)):
        return concrete, []
    year, term = match.groups()
    period = date(int(year), *PERIOD[term])
    measures = []
    global_unit = UNIT.search(part)
    for field, name in METRICS:
        row = re.search(r"(?:^|[\s|])(?:" + name + r")(?:[（(](?:人民币)?([千万元亿]*元)[）)])?"
                        r"[ \t|]+([-+−]?\d[\d,]*(?:\.\d+)?)(?![.%\d])", part)
        if not row or not (unit := row[1] or (global_unit[1] if global_unit else None)) or unit not in SCALES:
            continue
        number = row[2].replace(",", "").replace("−", "-")
        scale = SCALES[unit]
        measures.append(dict(field=field, period=period, amount=float(number) * scale,
                             precision=.5 * scale / 10 ** len(number.partition(".")[2]),
                             comparable_window=not field.endswith("_ttm") or term == "年度"))
    return concrete, measures


def document_facts(con, name, directory, previous, network, *, recognize_cumulative_header=False):
    stored = "body_store" in read_json(directory / "manifest.json")
    columns = "input_parts" if stored else "NULL"
    src = directory / "documents/**/*.parquet"
    view(con, "fact_documents", src)
    records = []
    original_ids = set(con.execute("SELECT DISTINCT doc_id,raw_hash FROM fact_documents WHERE parse_status='ok'").fetchall())
    q = con.execute(f"""
        SELECT doc_version_id,doc_id,original_version_id,body_hash,raw_hash,evidence_keys,evidence_issuer_id,
               provider,kind,document_class,event_thread,title,input_text,{columns}
        FROM fact_documents WHERE parse_status IN ('ok', 'partial') AND input_text IS NOT NULL
            AND evidence_issuer_id IS NOT NULL
    """)
    while batch := q.fetchmany(1024):
        for ref, doc_id, instance, body, raw, keys, issuer, source, mode, family, event, title, block, parts in batch:
            if family == "event":
                event = event or doc_id
            parts = parts or block.split("\n", 2)[-1].splitlines()
            if len(parts) != len(keys):
                raise ValueError(f"Evidence text and fact offsets disagree for {ref}")
            if (doc_id, raw) in previous:
                origin = "existing_source"
            else:
                origin = "network" if raw in network else "local_recovery"
            for pos, (key, part) in enumerate(zip(keys, parts, strict=True)):
                if family == "periodic" and policy_template(part):
                    continue
                novel, measures = classify(part, title, family, recognize_cumulative_header=recognize_cumulative_header)
                records.append(dict(ref=ref, pos=pos, fact=key, issuer=issuer, source=source, mode=mode, family=family,
                                    event=event, instance=instance, body=body, raw=raw, origin=origin, concrete=novel,
                                    measures=measures))
    schema = pa.schema([(c, pa.string()) for c in ("ref", "fact", "issuer", "source", "mode", "family", "event",
                                                    "instance", "body", "raw", "origin")]
                       + [("pos", pa.int16()), ("concrete", pa.bool_()), ("measures", pa.list_(MEASUREMENT))])
    con.register(name, pa.Table.from_pylist(records, schema))
    return stored, original_ids


def measure_selected(con, directory, year, name, modern, precision, *, trace=False):
    view(con, "indexed", directory / f"sample_text_index/month={year}-*/part.parquet")
    compatible = "i.asof_utc=e.asof_utc AND i.instrument_id=e.instrument_id AND i.issuer_id=e.issuer_id AND i.split=e.split"
    projections = []
    for mode in ("news", "announcement"):
        pick = f"list_extract(i.{mode}_parts,r.ordinality)" if modern else "[]::SMALLINT[]"
        projections.append(f"""
            SELECT e.sample_id,e.amounts,e.fiscal_period_end,e.reporting_currency,
                   e.asof_utc,e.fund_available_at,f.*
            FROM cohort e JOIN indexed i USING(sample_id), unnest(i.{mode}_refs) WITH ORDINALITY r(ref,ordinality)
            JOIN {name} f ON r.ref=f.ref
            WHERE {compatible} AND f.issuer=e.issuer_id AND (len({pick})=0 OR list_contains({pick},f.pos))
        """)
    rendered = "(mode<>'news' OR NOT bool_or(mode='announcement') OVER (PARTITION BY sample_id,fact))" if modern else "true"
    con.execute(f"""
        CREATE OR REPLACE TEMP TABLE selected AS
        SELECT sample_id,asof_utc,fact,issuer,source,mode,event,instance,body,raw,origin,
        concrete OR coalesce(list_contains(list_transform(measures, lambda m:
            NOT m.comparable_window OR fiscal_period_end IS DISTINCT FROM m.period OR
            reporting_currency IS DISTINCT FROM 'CNY' OR fund_available_at>asof_utc OR
            NOT coalesce(isfinite(map_extract_value(amounts,m.field)), false) OR
            abs(map_extract_value(amounts,m.field)-m.amount)>
                greatest(m.precision,abs(map_extract_value(amounts,m.field))*{precision})
        ), true), false) AS novel, len(measures)>0 OR concrete AS classified, {rendered} AS rendered
        FROM ({' UNION ALL '.join(projections)}) x
    """)
    source_stats = con.execute("""
        SELECT source,mode,origin,count(DISTINCT sample_id),count(DISTINCT sample_id) FILTER(novel),count(*)
        FROM selected WHERE rendered GROUP BY ALL
        UNION ALL SELECT 'ALL','all','all',count(DISTINCT sample_id),count(DISTINCT sample_id) FILTER(novel),count(*)
        FROM selected WHERE rendered
    """).fetchall() if trace else []
    used = con.execute("SELECT DISTINCT source,mode,origin,instance,body,event,fact FROM selected WHERE rendered").fetchall() if trace else []
    con.execute(f"""
        CREATE OR REPLACE TEMP TABLE {name}_samples AS
        WITH per_sample AS (
          SELECT sample_id,bool_or(rendered) AS company,
              bool_or(mode='news') AS news,bool_or(mode='announcement') AS announcement,
              bool_or(novel AND rendered) AS novel,bool_or(novel AND mode='news') AS novel_news,
              bool_or(novel AND mode='announcement') AS novel_announcement,
              bool_or(classified AND NOT novel AND rendered) AS repeated_metric,
              count(DISTINCT fact) FILTER(rendered) AS independent_facts,
              count(DISTINCT fact) FILTER(novel AND rendered) AS novel_facts,
              count(*) FILTER(rendered)-count(DISTINCT fact) FILTER(rendered) AS repeated_refs
          FROM selected GROUP BY sample_id
        ) SELECT e.sample_id,e.split,e.exchange,i.sample_id IS NOT NULL AND {compatible} AS compatible,
               coalesce(i.industry_key IS NOT DISTINCT FROM e.industry_key AND {compatible},false) AS industry_compatible,
               p.* EXCLUDE(sample_id),coalesce(i.news_tokens,0) + coalesce(i.announcement_tokens,0) AS stand_alone_tokens
          FROM cohort e LEFT JOIN indexed i USING(sample_id) LEFT JOIN per_sample p USING(sample_id)
    """)
    return source_stats, used


def novel_in_input(part, document, fundamentals):
    if document["document_class"] == "periodic" and policy_template(part):
        return False
    concrete, measures = classify(part, document["title"], document["document_class"])
    for measure in measures:
        visible = fundamentals.get(measure["field"])
        if (not measure["comparable_window"] or measure["period"] != fundamentals.get("fiscal_period_end")
                or fundamentals.get("reporting_currency") != "CNY" or visible is None
                or abs(visible - measure["amount"]) > max(measure["precision"], abs(visible) * 0.000005)):
            return True
    return concrete


def measure(anchor, before, after, v3, network, cache, m2=None, progress=None, *, recognize_cumulative_header=False):
    numeric, _, _ = checked_anchor(anchor)
    base_m = read_json(before / "manifest.json")
    final_m = read_json(after / "manifest.json") if after else None
    if final_m and final_m["sample_manifest_sha256"] != base_m["sample_manifest_sha256"]:
        raise ValueError("Supervision manifest changed")
    m2_inputs = {}
    if m2:
        seal = read_json(m2 / "manifest.json")
        if not v3 or seal["source_v3_pool_manifest_sha256"] != file_hash(v3 / "manifest.json"):
            raise ValueError("The local M2 selection has a different source pool")
        m2_inputs = {kind: file_hash(m2 / (kind + ".parquet")) for kind in ("train", "validation")}
        for kind, digest in m2_inputs.items():
            if seal["files"][kind + ".parquet"]["sha256"] != digest:
                raise ValueError(f"Sealed M2 {kind} sample list changed")
    labels = ("company", "news", "announcement", "novel", "novel_news", "novel_announcement", "repeated_metric")
    metrics = ("eligible", "compatible", "industry_compatible", *labels, "independent_facts", "novel_facts",
               "repeated_refs", "stand_alone_tokens")
    network_hashes = set(network)
    pool_hash = file_hash(v3 / "pool.parquet") if v3 else None
    signature = None
    if progress:
        signature = {
            "numeric": file_hash(numeric / "manifest.json"),
            "before": file_hash(before / "manifest.json"),
            "after": file_hash(after / "manifest.json") if after else None,
            "v3_manifest": file_hash(v3 / "manifest.json") if v3 else None,
            "v3_pool": pool_hash,
            "m2": m2_inputs,
            "network": sha("\n".join(sorted(network_hashes)).encode()),
            "measure": file_hash(Path(__file__)),
            "fact_rules": file_hash(Path(getfile(policy_template))),
            "recognize_cumulative_header": recognize_cumulative_header,
        }
    counts = defaultdict(Counter)
    gains = Counter()
    transitions = Counter()
    gains_by_origin = Counter()
    removed_reasons = Counter()
    used_facts = set()
    m2_expected = {}
    years = sorted({int(p.name[6:10]) for p in (before / "sample_text_index").glob("month=*")})

    def collect(result):
        for key, values in result["counts"]:
            counts[tuple(key)].update(values)
        gains.update({tuple(k): v for k, v in result["gains"]})
        transitions.update({tuple(k): v for k, v in result["transitions"]})
        gains_by_origin.update({tuple(k): v for k, v in result["gains_by_origin"]})
        removed_reasons.update(result["removed_reasons"])
        used_facts.update(map(tuple, result["facts"]))

    cfg = {"threads": 3, "memory_limit": "2200MB", "temp_directory": str(cache)}
    with duckdb.connect(config=cfg) as con:
        old, previous = document_facts(con, "prior", before, (), (),
                                       recognize_cumulative_header=recognize_cumulative_header)
        new = document_facts(con, "updated", after, previous, network_hashes,
                             recognize_cumulative_header=recognize_cumulative_header)[0] if after else None
        if after:
            view(con, "current_source_states", after / "documents/**/*.parquet",
                 "raw_hash,available_at,published_local_day,document_class,parse_status,evidence_issuer_id,"
                 "input_text is not null AS packed")
        view(con, "anchor_eligibility", numeric / "reports/training_samples.parquet")
        view(con, "securities", numeric / "reference/security_history.parquet", "instrument_id,exchange")
        if v3:
            view(con, "pool", v3 / "pool.parquet", "sample_id,local_trade_date,security_id,exchange,split")
        for kind in m2_inputs:
            name = "m2_" + kind
            view(con, name, m2 / (kind + ".parquet"), "sample_id,local_trade_date,security_id,split")
            size, distinct = con.execute(f"SELECT count(*),count(DISTINCT sample_id) FROM {name}").fetchone()
            if size != distinct:
                raise ValueError(f"Sealed M2 list contains duplicate sample IDs: {kind}")
            mismatch = con.execute(f"""
                SELECT count(*) FROM {name} ANTI JOIN pool USING(sample_id,local_trade_date,security_id,split)
            """).fetchone()[0]
            if mismatch:
                raise ValueError(f"Sealed M2 rows differ from their V3 sample identities: {kind} ({mismatch})")
            m2_expected[name] = size
        cohorts = ["fixed", "v3"] if v3 else ["fixed"]
        for year in years:
            checkpoint = progress / f"{year}.json" if progress else None
            if checkpoint and checkpoint.is_file():
                result = read_json(checkpoint)
                if result["signature"] != signature or result["year"] != year:
                    raise ValueError(f"The coverage checkpoint does not match the current inputs: {checkpoint}")
                collect(result)
                print(f"Reused {year}", flush=True)
                continue
            year_counts = defaultdict(Counter)
            year_gains = Counter()
            year_transitions = Counter()
            year_gains_by_origin = Counter()
            year_removed = Counter()
            year_used_facts = set()
            view(con, "anchor_samples", numeric / f"samples/market_id=CN/year={year}/*.parquet")
            if v3:
                view(con, "points", v3 / f"points/{year}.parquet")
            for cohort in cohorts:
                if cohort == "fixed":
                    view(con, "finance", numeric / "stock_fundamental_asof/**/*.parquet")
                    population = """
                        SELECT s.sample_id,s.asof_utc,s.instrument_id,s.issuer_id,s.split,h.exchange,s.fundamental_snapshot_id,
                               classification_version || '|' || industry_code_asof AS industry_key
                        FROM anchor_samples s SEMI JOIN anchor_eligibility a USING(sample_id,local_trade_date,split)
                        LEFT JOIN securities h USING(instrument_id)
                    """
                else:
                    view(con, "finance", v3 / "context/stock_fundamental_asof/shared.parquet")
                    population = f"""
                        SELECT p.sample_id,t.asof_utc,p.security_id AS instrument_id,t.issuer_id,p.split,p.exchange,
                               t.fundamental_snapshot_id,t.identity.classification_version || '|' ||
                               t.identity.industry_code_asof AS industry_key
                        FROM (SELECT * FROM pool WHERE year(local_trade_date)={year}) p
                        LEFT JOIN points t USING(sample_id,local_trade_date)
                    """
                amounts = ",".join("f." + k for k in FINANCIALS)
                con.execute(f"""
                    CREATE OR REPLACE TEMP TABLE cohort AS SELECT p.*,f.fiscal_period_end,f.reporting_currency,
                        f.available_at AS fund_available_at,map({list(FINANCIALS)},[{amounts}]) AS amounts
                    FROM ({population}) p LEFT JOIN finance f USING(fundamental_snapshot_id,issuer_id)
                """)
                precision = 0.000005 if cohort == "fixed" else 0.005
                measure_selected(con, before, year, "prior", old, precision)
                if after:
                    if cohort == "fixed":
                        con.execute("""CREATE OR REPLACE TEMP TABLE old_sources AS
                            SELECT DISTINCT sample_id,raw,issuer,asof_utc FROM selected""")
                    sources, used = measure_selected(con, after, year, "updated", new, precision, trace=cohort == "fixed")
                    year_used_facts.update(used)
                    for source, mode, origin, n, novel_n, refs in sources:
                        for label, value in (("samples", n), ("novel_samples", novel_n), ("fact_refs", refs)):
                            year_gains[(source, mode, origin, label)] += value
                    flags = con.execute("""
                        SELECT count(*) FILTER (b.company AND NOT coalesce(a.company,false)),
                               count(*) FILTER (a.company AND NOT coalesce(b.company,false)),
                               count(*) FILTER (b.novel AND NOT coalesce(a.novel,false)),
                               count(*) FILTER (a.novel AND NOT coalesce(b.novel,false))
                        FROM prior_samples a JOIN updated_samples b USING(sample_id)
                    """).fetchone()
                    for label, value in zip(("company_gained", "company_removed", "novel_gained", "novel_removed"),
                                            flags, strict=True):
                        year_transitions[(cohort, label)] += value
                    if cohort == "fixed":
                        for origin, company_gain, novel_gain in con.execute("""
                            SELECT b.origin,count(DISTINCT b.sample_id) FILTER (NOT coalesce(a.company,false)),
                                   count(DISTINCT b.sample_id) FILTER (b.novel AND NOT coalesce(a.novel,false))
                            FROM selected b JOIN prior_samples a USING(sample_id) WHERE b.rendered GROUP BY b.origin
                        """).fetchall():
                            year_gains_by_origin[(origin, "company_gained")] += company_gain
                            year_gains_by_origin[(origin, "novel_gained")] += novel_gain
                        for reason, size in con.execute(f"""
                            WITH report AS (
                                SELECT p.sample_id,bool_or(d.raw_hash IS NOT NULL) AS reached,
                                       bool_or(d.parse_status='ok' AND d.available_at<=p.asof_utc) AS trusted,
                                       bool_or(d.parse_status IN ('ok', 'partial') AND d.available_at<=p.asof_utc AND d.packed
                                           AND d.evidence_issuer_id=p.issuer AND date_diff('day',d.published_local_day,
                                               CAST(p.asof_utc+INTERVAL '8 hours' AS DATE)) BETWEEN 0 AND CASE d.document_class
                                               WHEN 'news' THEN {LOOKBACK['company_news'] - 1}
                                               WHEN 'event' THEN {LOOKBACK['event'] - 1}
                                               ELSE {LOOKBACK['periodic'] - 1} END) AS had_excerpt
                                FROM old_sources p JOIN updated_samples b USING(sample_id)
                                LEFT JOIN current_source_states d ON d.raw_hash=p.raw
                                WHERE NOT coalesce(b.company,false) GROUP BY p.sample_id
                            ) SELECT CASE WHEN had_excerpt THEN 'available_excerpt_unselected'
                                         WHEN trusted THEN 'no_target_excerpt'
                                         WHEN reached THEN 'blocked_by_quality_or_time'
                                         ELSE 'no_current_effective_body' END AS reason,count(*)
                              FROM report GROUP BY ALL
                        """).fetchall():
                            year_removed[reason] += size
                populations = [cohort, *m2_expected] if cohort == "v3" else [cohort]
                for name in populations:
                    selection = f"SEMI JOIN {name} USING(sample_id)" if name in m2_expected else ""
                    for phase in ("prior", "updated") if after else ("prior",):
                        flags = ",".join(f"count(*) FILTER({key})" for key in ("compatible", "industry_compatible", *labels))
                        q = con.execute(f"""
                            SELECT split,exchange,count(*),{flags},coalesce(sum(independent_facts),0),
                                   coalesce(sum(novel_facts),0),coalesce(sum(repeated_refs),0),coalesce(sum(stand_alone_tokens),0)
                            FROM {phase}_samples {selection} GROUP BY GROUPING SETS ((split),(exchange),())
                        """)
                        for split, venue, *values in q.fetchall():
                            dimensions = [("split", split)] if split else [("exchange", venue)] if venue else [
                                ("overall", "all"), ("year", str(year))]
                            for dimension, key in dimensions:
                                year_counts[(name, phase, dimension, key)].update(dict(zip(metrics, values, strict=True)))
            result = dict(signature=signature, year=year, counts=list(year_counts.items()),
                          gains=list(year_gains.items()), transitions=list(year_transitions.items()),
                          gains_by_origin=list(year_gains_by_origin.items()), removed_reasons=year_removed,
                          facts=list(year_used_facts))
            if checkpoint:
                write_json(checkpoint, result)
            collect(result)
            print(f"Measured {year}", flush=True)
    for (cohort, phase, dimension, key), stats in counts.items():
        if cohort == "fixed" and dimension == "split" and stats["eligible"] != SPLIT_COUNTS[key]:
            raise AssertionError(f"Anchored supervision count changed in {phase}/{key}")
        if dimension == "overall" and cohort in m2_expected and stats["eligible"] != m2_expected[cohort]:
            raise AssertionError(f"The V3 pool join lost M2 sample keys in {phase}/{cohort}")
        stats["target_80"] = (4 * stats["eligible"] + 4) // 5
        for metric in ("company", "novel"):
            stats[f"{metric}_gap"] = max(0, stats["target_80"] - stats[metric])
    sources = defaultdict(lambda: [set(), set(), set(), set()])
    for source, mode, origin, instance, body, event, fact in used_facts:
        for key in ((source, mode, origin), ("ALL", "all", "all")):
            for collection, value in zip(sources[key], (body, event, fact, instance), strict=True):
                if value:
                    collection.add(value)
    return dict(before=base_m["text_version"], after=final_m["text_version"] if final_m else None,
                recognize_cumulative_header=recognize_cumulative_header,
                anchor_sample_sha256=base_m["sample_manifest_sha256"],
                v3_pool_sha256=pool_hash,
                m2_sample_lists_sha256=m2_inputs,
                transition_counts={cohort: {key: v for (scope, key), v in transitions.items() if scope == cohort}
                                   for cohort in sorted({scope for scope, _ in transitions})},
                gained_samples_by_origin=[dict(origin=origin, company=gains_by_origin[(origin, "company_gained")],
                                               novel=gains_by_origin[(origin, "novel_gained")])
                                          for origin in sorted({key for key, _ in gains_by_origin})],
                former_company_only_by_reason=dict(removed_reasons),
                strata=[dict(cohort=a, revision=b, dimension=c, group=d, **v)
                        for (a, b, c, d), v in sorted(counts.items())],
                source_use=[dict(source=a, modality=b, origin=c, unique_bodies=len(v[0]), identified_event_groups=len(v[1]),
                                 unique_facts=len(v[2]), document_versions=len(v[3]),
                                 **{k: gains[a, b, c, k] for k in ("samples", "novel_samples", "fact_refs")})
                            for (a, b, c), v in sorted(sources.items())])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("numeric", "before", "cache", "output"):
        parser.add_argument("--" + name, required=True, type=Path)
    for name in ("after", "v3", "m2", "acquired", "progress"):
        parser.add_argument("--" + name, type=Path)
    parser.add_argument("--recognize-cumulative-header", action="store_true",
                        help="Recognize explicitly printed year-to-date reporting-period columns")
    args = parser.parse_args()
    acquired = read_json(args.acquired)["new_raw_hashes"] if args.acquired else []
    results = measure(args.numeric, args.before, args.after, args.v3, acquired, args.cache, args.m2, args.progress,
                      recognize_cumulative_header=args.recognize_cumulative_header)
    write_json(args.output, results)


if __name__ == "__main__":
    main()
