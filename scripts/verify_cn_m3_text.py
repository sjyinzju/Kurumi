"""Census the compact M3 release against the complete unchanged supervision universe."""

from __future__ import annotations

import argparse
from collections import Counter, defaultdict
from datetime import date
from pathlib import Path

import duckdb

from kurumi.cn_m3_event_fusion import EVENT_FUSION_SELECTIONS
from kurumi.cn_m3_industry import (
    OBSERVED_INDUSTRY_COLUMN,
    OBSERVED_INDUSTRY_JOIN,
    OBSERVED_INDUSTRY_KEY,
    load_csrc_members,
    observed_industry_file,
)
from kurumi.cn_m3_text_index import CAPS, ENHANCED_JOINT_CAP, JOINT_CAP, RECURRING, SCOPE_BITS
from kurumi.cn_text_index import checked_anchor
from kurumi.cn_text_sources import file_hash, read_json, write_json
from kurumi.text_input import BUDGET, COMPACT_TEXT_FORMAT

BASE_COLUMNS = (
    "sample_id", "instrument_id", "issuer_id", "local_trade_date", "asof_utc", "split", "industry_key",
)
EVIDENCE_CHECKS = """
    doc.app_kind IS NULL OR doc.app_kind<>ref.mode
    OR doc.available_at>ref.asof_utc
    OR date_diff('day',doc.published_local_day,ref.local_trade_date) NOT BETWEEN 0 AND doc.lifetime_days-1
    OR (doc.scope='company' AND (doc.issuer_id IS DISTINCT FROM ref.issuer_id OR
                                 doc.instrument_id IS DISTINCT FROM ref.instrument_id))
    OR (doc.scope='industry' AND NOT (coalesce(list_contains(doc.targets,ref.industry_key),false) OR
                                    coalesce(list_contains(doc.targets,ref.observed_industry_key),false)))
    OR (doc.scope IN ('market','macro') AND (doc.targets <> ['CN'] OR NOT starts_with(ref.instrument_id,'CN-')))
    OR (doc.scope='other' AND NOT (coalesce(list_contains(doc.targets,ref.industry_key),false) OR
                                  coalesce(list_contains(doc.targets,ref.observed_industry_key),false) OR
                                  list_contains(doc.targets,'CN') AND starts_with(ref.instrument_id,'CN-')))
    OR (doc.next_available_at<=ref.asof_utc AND
        date_diff('day',doc.next_published_day,ref.local_trade_date) BETWEEN 0 AND doc.next_lifetime_days-1)
    OR ref.parts IS NULL OR len(ref.parts)=0 OR len(list_distinct(ref.parts))<>len(ref.parts)
    OR list_min(ref.parts)<0 OR list_max(ref.parts)>=len(doc.evidence_keys)
    OR list_contains(list_transform(ref.parts,i->list_extract(doc.usable_facts,i+1)),false)
"""
SCOPES = "CASE scope " + " ".join(f"WHEN '{s}' THEN {v}" for s, v in SCOPE_BITS.items()) + " END"


def read_view(con, name, path, **kwargs):
    con.read_parquet(str(path), **kwargs).create_view(name, replace=True)


def counts(con, sql, params=None):
    cur = con.execute(sql, params or [])
    names = [d[0] for d in cur.description]
    return [dict(zip(names, row, strict=True)) for row in cur.fetchall()]


def bad(con, sql, issue, params=None):
    found = con.execute(sql, params or []).fetchone()
    if found:
        raise ValueError(f"{issue}: {found[0]}")


def check_docs(con, enhanced=False):
    bad(con, """
        SELECT doc_version_id FROM documents
        WHERE doc_version_id IS NULL OR title IS NULL OR title='' OR source_url IS NULL
          OR available_at IS NULL OR published_local_day IS NULL OR lifetime_days<=0
          OR kind NOT IN ('announcement','news') OR scope NOT IN ('company','industry','market','macro','other')
          OR kind='announcement' AND scope<>'company'
          OR input_heading IS NULL OR input_heading='' OR len(input_parts)=0
          OR len(input_parts)<>len(evidence_keys) OR len(evidence_keys)<>len(list_distinct(evidence_keys))
          OR len(input_parts)<>len(fact_tokens) OR list_min(fact_tokens)<=0
          OR len(input_parts)<>len(fact_scores) OR len(input_parts)<>len(same_fact_as_v9)
          OR scope='company' AND (issuer_id IS NULL OR instrument_id IS NULL OR len(targets)<>0)
          OR scope<>'company' AND (issuer_id IS NOT NULL OR instrument_id IS NOT NULL OR len(targets)=0)
          OR scope='industry' AND list_contains(targets,'CN')
          OR scope IN ('market','macro') AND targets<>['CN']
          OR time_precision='date' AND available_at <>
               (published_local_day+1)::TIMESTAMP - INTERVAL 8 HOURS
          OR CASE WHEN starts_with(time_precision,'date@') THEN
                available_at<>timezone(substr(time_precision,6),(published_local_day+1)::TIMESTAMP)
             ELSE false END
        LIMIT 1
    """, "Invalid shared evidence")
    bad(con, "SELECT doc_version_id FROM documents GROUP BY 1 HAVING count(*)<>1 LIMIT 1",
        "Repeated evidence reference")
    if enhanced:
        bad(con, """
            SELECT doc_version_id FROM documents WHERE len(semantic_keys) IS DISTINCT FROM len(input_parts)
               OR len(event_keys) IS DISTINCT FROM len(input_parts)
               OR len(usable_facts) IS DISTINCT FROM len(input_parts)
               OR len(list_filter(semantic_keys,k->k IS NULL OR k=''))>0
               OR len(list_filter(event_keys,k->k IS NULL OR k=''))>0
               OR len(list_filter(usable_facts,v->v IS NULL))>0 LIMIT 1
        """, "Semantic identity or usability metadata does not match evidence")
    keys = "semantic_keys" if enhanced else "evidence_keys"
    usable = "usable_facts" if enhanced else "list_transform(input_parts,p->true)"
    recurring = ", ".join(f"'{kind}'" for kind in sorted(RECURRING))
    con.execute(f"""
        CREATE TEMP TABLE doc AS
        SELECT doc_version_id, kind AS app_kind, scope, {SCOPES} AS coverage_bit, targets,
            issuer_id,instrument_id,lifetime_days,published_local_day,available_at,
            provider,{keys} AS evidence_keys,{usable} AS usable_facts,fact_tokens,version_group,topic,
            lead(available_at) OVER editions AS next_available_at,
            lead(published_local_day) OVER editions AS next_published_day,
            lead(lifetime_days) OVER editions AS next_lifetime_days
        FROM documents
        WINDOW editions AS (
            PARTITION BY kind,scope,issuer_id,instrument_id,CASE WHEN topic IN ({recurring}) THEN topic ELSE version_group END
            ORDER BY available_at,is_update,NOT contains(title,'报告摘要'),
                 provider IN ('CNINFO','SSE-disclosure','SZSE-disclosure','BSE-disclosure'),
                 len(input_parts),doc_version_id
        )
    """)


def check_month(con, path, numeric_year, month, enhanced=False, *, observed_stock=None, pilot=False):
    limits = (BUDGET, BUDGET, ENHANCED_JOINT_CAP) if enhanced else (CAPS["news"][1], CAPS["announcement"][1], JOINT_CAP)
    read_view(con, "raw_idx", path)
    read_view(con, "num_parts", numeric_year)
    observed_joins = ""
    observed_projection = "NULL::VARCHAR"
    index_columns = f"*,NULL::VARCHAR AS {OBSERVED_INDUSTRY_COLUMN}"
    if observed_stock is not None:
        read_view(con, "observed_stock", observed_stock)
        observed_joins = f"LEFT JOIN observed_stock q USING(instrument_id,issuer_id,local_trade_date) {OBSERVED_INDUSTRY_JOIN}"
        observed_projection = OBSERVED_INDUSTRY_KEY
        index_columns = "*"
    con.execute(f"CREATE OR REPLACE TEMP VIEW idx AS SELECT {index_columns} FROM raw_idx")
    month_start = date.fromisoformat(month + "-01")
    anchor_filter = "SEMI JOIN idx USING(sample_id)" if pilot else ""
    con.execute(f"""
        CREATE OR REPLACE TEMP TABLE num AS SELECT y.sample_id,y.instrument_id,y.issuer_id,y.local_trade_date,
               y.asof_utc,y.split,y.classification_version || '|' || y.industry_code_asof AS industry_key,
               {observed_projection} AS {OBSERVED_INDUSTRY_COLUMN}
        FROM num_parts y {anchor_filter} {observed_joins} WHERE y.local_trade_date>=?
           AND y.local_trade_date<date_trunc('month', ?::DATE + INTERVAL 1 MONTH)
    """, [month_start, month_start])
    bad(con, "SELECT sample_id FROM idx GROUP BY 1 HAVING count(*)<>1 LIMIT 1", "Repeated sample index row")
    diff = " OR ".join(f"i.{k} IS DISTINCT FROM n.{k}" for k in (*BASE_COLUMNS, OBSERVED_INDUSTRY_COLUMN))
    bad(con, f"""SELECT coalesce(i.sample_id,n.sample_id) FROM idx i FULL JOIN num n USING(sample_id)
                WHERE {diff} LIMIT 1""", "Missing sample or structured identity/cutoff/split mismatch")
    bad(con, """
        SELECT sample_id FROM idx
        WHERE len(news_refs)<>len(news_parts) OR len(announcement_refs)<>len(announcement_parts)
           OR len(news_refs)<>len(list_distinct(news_refs)) OR len(announcement_refs)<>len(list_distinct(announcement_refs))
           OR len(news_refs)>0 AND news_tokens<=0 OR len(news_refs)=0 AND news_tokens<>0
           OR len(announcement_refs)>0 AND announcement_tokens<=0 OR len(announcement_refs)=0 AND announcement_tokens<>0
           OR news_tokens>? OR announcement_tokens>? OR news_tokens+announcement_tokens>?
           OR news_status NOT IN ('present','unavailable') OR (news_status='present')<>(len(news_refs)>0)
           OR announcement_status NOT IN ('present','unavailable') OR (announcement_status='present')<>(len(announcement_refs)>0)
        LIMIT 1
    """, "Invalid condition, token budget, or selection array", limits)
    con.execute("""
        CREATE OR REPLACE TEMP TABLE reference_rows AS
        SELECT sample_id,instrument_id,issuer_id,local_trade_date,asof_utc,industry_key,observed_industry_key,
               'news' AS mode,unnest(news_refs) AS docref,unnest(news_parts) AS parts FROM idx
        UNION ALL
        SELECT sample_id,instrument_id,issuer_id,local_trade_date,asof_utc,industry_key,observed_industry_key,
               'announcement' AS mode,unnest(announcement_refs) AS docref,unnest(announcement_parts) AS parts FROM idx
    """)
    bad(con, f"""SELECT ref.sample_id FROM reference_rows ref LEFT JOIN doc ON doc_version_id=ref.docref
                WHERE {EVIDENCE_CHECKS} LIMIT 1""", "Future, stale, wrong-subject, or invalid selected evidence")
    con.execute("""
        CREATE OR REPLACE TEMP TABLE chosen AS
        SELECT r.sample_id, r.mode, r.docref, d.scope, d.coverage_bit, r.local_trade_date, d.published_local_day,
               d.provider, unnest(list_transform(parts, i->list_extract(d.evidence_keys,i+1))) AS fkey,
               unnest(list_transform(parts, i->list_extract(d.fact_tokens,i+1))) AS fact_tokens
        FROM reference_rows r JOIN doc d ON d.doc_version_id=r.docref
    """)
    con.execute("""
        CREATE OR REPLACE TEMP TABLE effective AS
        SELECT a.*, (mode='announcement' OR NOT EXISTS (
              SELECT 1 FROM chosen b WHERE b.sample_id=a.sample_id AND b.mode='announcement' AND b.fkey=a.fkey
        )) AS in_joint FROM chosen a
    """)
    if enhanced:
        bad(con, """
            SELECT sample_id FROM chosen GROUP BY sample_id,fkey HAVING count(*)>1 LIMIT 1
        """, "Repeated semantic material in the jointly selected input")
    bad(con, """
        WITH summary AS (
          SELECT sample_id, count_if(mode='news') AS n_facts, count_if(mode='announcement') AS a_facts,
             bit_or(coverage_bit) FILTER(WHERE mode='news') AS news_bits,
             bit_or(coverage_bit) FILTER(WHERE mode='news' AND in_joint) AS joint_bits,
             bool_or(mode='news' AND scope='company' AND local_trade_date-published_local_day BETWEEN 0 AND 6) AS company_week
          FROM effective GROUP BY 1
        )
        SELECT i.sample_id FROM idx i LEFT JOIN summary s USING(sample_id)
        WHERE i.facts_news<>coalesce(s.n_facts,0) OR i.facts_announcement<>coalesce(s.a_facts,0)
           OR i.news_scope_bits<>coalesce(s.news_bits,0) OR i.combined_news_scope_bits<>coalesce(s.joint_bits,0)
           OR i.company_news_7d<>coalesce(s.company_week,false)
        LIMIT 1
    """, "Actual selected facts and stored coverage differ")
    con.execute("""
        CREATE OR REPLACE TEMP TABLE qualified AS
        SELECT i.*, s.sample_id IS NOT NULL AS is_supervised, f.phase AS frozen
        FROM idx i LEFT JOIN supervised s USING(sample_id) LEFT JOIN frozen_samples f USING(sample_id)
    """)
    coverage = """
      SELECT {group},count(*) AS samples,
          count_if(len(announcement_refs)>0) AS announcement,
          count_if(news_scope_bits>0) AS news_only,
          count_if(combined_news_scope_bits>0) AS news_in_joint,
          count_if(combined_news_scope_bits=8) AS only_macro_news_in_joint,
          count_if(bit_count(combined_news_scope_bits)>1) AS multiple_news_scopes,
          count_if((combined_news_scope_bits>0) OR len(announcement_refs)>0) AS any_in_joint,
          count_if(company_news_7d) AS company_news_7d,
          sum(news_tokens+announcement_tokens) AS section_tokens_without_joint_dedup,
          sum(facts_news+facts_announcement) AS section_facts_without_joint_dedup,
          {by_scope}
      FROM qualified
      WHERE {restrict}
      GROUP BY 1 ORDER BY 1
    """
    dims = ", ".join(f"count_if((combined_news_scope_bits & {bit})<>0) AS {scope}_news"
                     for scope, bit in SCOPE_BITS.items())
    overall = counts(con, coverage.format(group="split", restrict="is_supervised", by_scope=dims))
    frozen = counts(con, coverage.format(group="frozen", restrict="frozen IS NOT NULL", by_scope=dims))
    con.execute("""
         INSERT INTO chosen_news_docs
         SELECT DISTINCT docref,provider FROM effective SEMI JOIN supervised USING(sample_id)
         WHERE mode='news' AND in_joint
    """)
    providers = counts(con, """
         SELECT provider, count(DISTINCT sample_id) AS samples, count(DISTINCT docref) AS selected_documents
         FROM effective SEMI JOIN supervised USING(sample_id)
         WHERE mode='news' AND in_joint GROUP BY 1 ORDER BY 1
    """)
    selected = counts(con, """
        SELECT 'supervised_split' AS population, i.split AS phase, e.mode, e.scope,
               count(*) AS facts, sum(e.fact_tokens) AS isolated_native_fact_tokens
        FROM effective e JOIN qualified i USING(sample_id)
        WHERE e.in_joint AND i.is_supervised GROUP BY ALL
        UNION ALL
        SELECT 'frozen', f.phase, e.mode, e.scope, count(*), sum(e.fact_tokens)
        FROM effective e JOIN frozen_samples f USING(sample_id) WHERE e.in_joint GROUP BY ALL
    """)
    n = con.execute("SELECT count(*) FROM idx").fetchone()[0]
    return overall, frozen, providers, selected, n


def add_strata(total, rows, key):
    for row in rows:
        total[row[key]].update({k: v or 0 for k, v in row.items() if k != key})


def verify(numeric, text, view, scratch, *, pilot=False):
    start = read_json(text / "manifest.json")
    if start["format"] != COMPACT_TEXT_FORMAT or file_hash(numeric / "manifest.json") != start["numeric_manifest_sha256"]:
        raise ValueError("Wrong M3 format or incompatible numeric release")
    pinned = numeric / "reports/training_samples.parquet"
    if file_hash(pinned) != start["sample_manifest_sha256"]:
        raise ValueError("Fixed supervision manifest changed")
    if not pilot:
        checked_anchor(numeric)
    for name, record in start["files"].items():
        p = (text / name).resolve()
        if not p.is_relative_to(text.resolve()) or p.stat().st_size != record["bytes"] or file_hash(p) != record["sha256"]:
            raise ValueError(f"Candidate file changed or leaves the release: {name}")
    scratch.mkdir(parents=True, exist_ok=True)
    con = duckdb.connect(config={"threads": "5", "memory_limit": "4GB", "temp_directory": str(scratch)})
    con.execute("SET enable_progress_bar=false")
    con.execute("SET TimeZone='UTC'")
    read_view(con, "documents", text / "documents/*/*.parquet")
    observed = observed_industry_file(text, start)
    if observed:
        load_csrc_members(con, observed)
    con.read_parquet(str(pinned)).project("sample_id").create_view("supervised")
    if view:
        con.execute("CREATE TEMP TABLE frozen_samples AS SELECT sample_id,'train' AS phase FROM read_parquet(?) "
                    "UNION ALL SELECT sample_id,'validation' AS phase FROM read_parquet(?)",
                    [str(view / "train.parquet"), str(view / "validation.parquet")])
    else:
        con.execute("CREATE TEMP TABLE frozen_samples (sample_id VARCHAR,phase VARCHAR)")
    enhanced = start["config"].get("selection") in {"cn-m3-joint-events.v2", *EVENT_FUSION_SELECTIONS}
    check_docs(con, enhanced)
    con.execute("CREATE TEMP TABLE chosen_news_docs (docref VARCHAR, provider VARCHAR)")
    overall = defaultdict(Counter)
    frozen = defaultdict(Counter)
    providers = defaultdict(Counter)
    selected = defaultdict(Counter)
    months = {}
    exact = 0
    for path in sorted((text / "sample_text_index").glob("month=*/part.parquet")):
        month = path.parent.name.split("=")[1]
        named = numeric / "samples" / "market_id=CN" / f"year={month[:4]}" / "*.parquet"
        stock = numeric / "stock_daily" / "market_id=CN" / f"year={month[:4]}" / "*.parquet" if observed else None
        aggregate, chosen, source, parts, n = check_month(con, path, named, month, enhanced,
                                                         observed_stock=stock, pilot=pilot)
        exact += n
        add_strata(overall, aggregate, "split")
        add_strata(frozen, chosen, "frozen")
        add_strata(providers, source, "provider")
        for row in parts:
            key = tuple(row[field] for field in ("population", "phase", "mode", "scope"))
            selected[key].update(facts=row["facts"], isolated_native_fact_tokens=row["isolated_native_fact_tokens"])
        months[month] = {r["split"]: {k: v for k, v in r.items() if k != "split"} for r in aggregate}
        print(f"Verified {month}: {n:,} index rows, all selected evidence checked", flush=True)
    if exact != start["sample_count"]:
        raise ValueError("Manifest sample count differs from verified anchor count")
    if not pilot:
        expected = con.execute("SELECT count(*) FROM supervised").fetchone()[0]
        if sum(v["samples"] for v in overall.values()) != expected:
            raise ValueError("M3 supervision denominator changed")
        if view and (frozen["train"]["samples"], frozen["validation"]["samples"]) != (60_000, 3_000):
            raise ValueError("Frozen M3 sample size changed")
    report = {
        "text_version": start["text_version"], "manifest_sha256": file_hash(text / "manifest.json"),
        "compact_full_index_verified": not pilot, "indexed_samples": exact,
        "sample_manifest_sha256": start["sample_manifest_sha256"], "numeric_manifest_sha256": start["numeric_manifest_sha256"],
        "eligibility": "all references checked for cutoff, vintage clock, issuer, instrument, historical industry and lifetime",
        "supervised_split": overall, "frozen": frozen, "month": months,
        "selected_facts_and_token_mass": [
            dict(population=population, phase=phase, mode=mode, scope=scope, **values)
            for (population, phase, mode, scope), values in sorted(selected.items())
        ],
        "source_sample_month_appearances": providers,
        "distinct_selected_news_documents_per_source": counts(con,
            "SELECT provider, count(DISTINCT docref) AS documents FROM chosen_news_docs GROUP BY 1 ORDER BY 1"),
        "documents_by_kind_scope_provider": counts(con,
            "SELECT app_kind AS kind,scope,provider,count(*) AS documents,sum(len(evidence_keys)) AS facts "
            "FROM doc GROUP BY ALL ORDER BY 1,2,3"),
    }
    con.close()
    return report


def main():
    p = argparse.ArgumentParser(description=__doc__)
    for name in ("numeric", "text", "scratch", "output"):
        p.add_argument("--" + name, required=True, type=Path)
    p.add_argument("--view", type=Path)
    p.add_argument("--pilot", action="store_true")
    args = p.parse_args()
    write_json(args.output, verify(args.numeric, args.text, args.view, args.scratch, pilot=args.pilot))


if __name__ == "__main__":
    main()
