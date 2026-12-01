"""Measure event depth and the candidate funnel on the unchanged M3 frozen samples."""

from __future__ import annotations

import argparse
from pathlib import Path

import duckdb

from kurumi.cn_m3_event_fusion import EVENT_FUSION_SELECTIONS
from kurumi.cn_m3_industry import OBSERVED_INDUSTRY_COLUMN
from kurumi.cn_text_sources import file_hash, read_json, write_json

SEMANTIC_SELECTIONS = {"cn-m3-joint-events.v2", *EVENT_FUSION_SELECTIONS}


def records(con, sql, args=()):
    rows = con.execute(sql, args)
    names = [d[0] for d in rows.description]
    return [dict(zip(names, values, strict=True)) for values in rows.fetchall()]


def read_table(con, name, pattern):
    con.read_parquet(str(pattern)).create_view(name, replace=True)


def text_uses(con, release, enhanced_catalog, frozen):
    read_table(con, "index", release / "sample_text_index/*/part.parquet")
    read_table(con, "documents", release / "documents/*/part.parquet")
    read_table(con, "catalog", enhanced_catalog / "year=*/part.parquet")
    con.execute("""
        CREATE TEMP TABLE anchors AS
        SELECT i.*, f.phase FROM "index" i JOIN (
            SELECT sample_id,'train' AS phase FROM read_parquet(?)
            UNION ALL SELECT sample_id,'validation' AS phase FROM read_parquet(?)
        ) f USING(sample_id)
    """, [str(frozen / "train.parquet"), str(frozen / "validation.parquet")])
    if con.execute("SELECT count(*) FROM anchors").fetchone()[0] != 63_000:
        raise ValueError("The event audit needs the unchanged 63,000 frozen anchors")
    enhanced = read_json(release / "manifest.json")["config"]["selection"] in SEMANTIC_SELECTIONS
    emitted = "c.semantic_keys" if enhanced else "d.evidence_keys"
    con.execute(f"""
        CREATE TEMP TABLE requested AS SELECT r.phase,r.sample_id,r.local_trade_date,r.kind,r.docref,d.scope,
             d.provider,d.topic,d.published_local_day,d.heading_tokens,d.fact_tokens,
             {emitted} AS renderer_keys,c.semantic_keys,c.event_keys,c.usable_facts,unnest(r.parts) AS pos
        FROM (
            SELECT phase,sample_id,local_trade_date,'news' AS kind,
                unnest(news_refs) AS docref,unnest(news_parts) AS parts FROM anchors
            UNION ALL
            SELECT phase,sample_id,local_trade_date,'announcement' AS kind,
                unnest(announcement_refs),unnest(announcement_parts) FROM anchors
        ) r JOIN documents d ON r.docref=d.doc_version_id JOIN catalog c ON r.docref=c.doc_version_id
    """)
    if con.execute("""
        SELECT (SELECT sum(facts_news+facts_announcement) FROM anchors)=(SELECT count(*) FROM requested)
    """).fetchone() != (True,):
        raise ValueError("The selected corpus and frozen index disagree on fact count")
    con.execute("""
        CREATE TEMP TABLE used AS SELECT phase,sample_id,kind,docref,scope,provider,topic,
            renderer_keys[pos+1] AS renderer_key,semantic_keys[pos+1] AS material,event_keys[pos+1] AS event,
            usable_facts[pos+1] AS usable,local_trade_date-published_local_day AS age,
            heading_tokens,fact_tokens[pos+1] AS tokens
        FROM requested r
        WHERE kind='announcement' OR NOT EXISTS (
            SELECT 1 FROM requested a WHERE a.kind='announcement' AND a.sample_id=r.sample_id
                AND a.renderer_keys[a.pos+1]=r.renderer_keys[r.pos+1]
        )
    """)
    con.execute("""
        CREATE TEMP TABLE distinct_uses AS SELECT * FROM used WHERE usable
        QUALIFY row_number() OVER(PARTITION BY sample_id,material ORDER BY kind,tokens,docref)=1
    """)


def candidate_funnel(con, release):
    config = read_json(release / "manifest.json")["config"]
    enhanced = config["selection"] in SEMANTIC_SELECTIONS
    eligible = "len(list_filter(usable_facts,v->v))" if enhanced else "len(input_parts)"
    con.execute(f"""
        CREATE TEMP TABLE eligible_docs AS SELECT doc_version_id,scope,kind,issuer_id,instrument_id,targets,
             available_at,published_local_day,lifetime_days,title,provider,is_update,
             version_group,topic,{eligible} AS eligible_facts, len(input_parts) AS part_count
        FROM documents
    """)
    base = """
        CREATE OR REPLACE TEMP TABLE {table} AS SELECT x.sample_id,x.phase,d.scope,d.kind,d.eligible_facts,d.doc_version_id,
           row_number() OVER(PARTITION BY x.sample_id,d.kind,d.scope,
             CASE WHEN d.topic IN ('national_output','prices','pmi','employment','external_trade','national_credit')
                  THEN d.topic ELSE d.version_group END
             ORDER BY d.available_at DESC,d.is_update DESC, NOT contains(d.title,'报告摘要') DESC,
               d.provider IN ('CNINFO','SSE-disclosure','SZSE-disclosure','BSE-disclosure') DESC,
               d.part_count DESC,d.doc_version_id DESC) AS current_version
        FROM anchors x JOIN {relation}
        WHERE d.available_at<=x.asof_utc AND x.local_trade_date-d.published_local_day BETWEEN 0 AND d.lifetime_days-1
    """
    con.execute(base.format(table="company_candidates",
                relation="eligible_docs d ON d.scope='company' AND d.issuer_id=x.issuer_id AND d.instrument_id=x.instrument_id"))
    added_industry = f"OR d.target=x.{OBSERVED_INDUSTRY_COLUMN}" if config.get("observed_industry") else ""
    con.execute(base.format(table="context_candidates", relation=f"""
        (SELECT *, unnest(targets) AS target FROM eligible_docs WHERE scope<>'company') d
        ON d.target=x.industry_key OR d.target='CN' {added_industry}
    """))
    return records(con, """
        WITH all_refs AS (SELECT * FROM company_candidates UNION ALL SELECT * FROM context_candidates),
        eligible AS (
          SELECT phase,kind,scope,count(DISTINCT sample_id) AS samples,count(DISTINCT doc_version_id) AS documents,
             sum(eligible_facts) AS fact_opportunities FROM all_refs
          WHERE current_version=1 AND eligible_facts>0 GROUP BY ALL
        ),
        used_counts AS (
          SELECT phase,kind,scope,count(DISTINCT sample_id) AS selected_samples,
             count(DISTINCT docref) AS selected_versions,count(*) AS selected_fact_uses
          FROM distinct_uses GROUP BY ALL
        )
        SELECT * FROM eligible LEFT JOIN used_counts USING(phase,kind,scope) ORDER BY 1,2,3
    """)


COVERAGE = """
       count(*) AS samples,
       count_if(combined_news_scope_bits>0) AS news,
       count_if((combined_news_scope_bits&1)<>0) AS company,
       count_if((combined_news_scope_bits&2)<>0) AS industry,
       count_if((combined_news_scope_bits&4)<>0) AS market,
       count_if((combined_news_scope_bits&8)<>0) AS macro,
       count_if((combined_news_scope_bits&16)<>0) AS other,
       count_if(combined_news_scope_bits=8) AS only_macro,
       count_if(bit_count(combined_news_scope_bits)>1) AS multiple_news_scopes,
       count_if(company_news_7d) AS company_7d,
       count_if(len(announcement_refs)>0) AS announcements,
       count_if(combined_news_scope_bits>0 OR len(announcement_refs)>0) AS either
"""


def summarize(con, release, semantic_catalog, frozen, numeric=None, slices=None):
    text_uses(con, release, semantic_catalog, frozen)
    result = dict(version=read_json(release / "manifest.json")["text_version"],
                  manifest_sha256=file_hash(release / "manifest.json"))
    result["selected_modalities"] = records(con, """
        SELECT phase,kind,scope,count(*) AS independent_fact_uses,count(DISTINCT docref) AS unique_versions,
               count(DISTINCT event) AS distinct_events,count(DISTINCT sample_id) AS samples,
               sum(tokens) AS isolated_native_fact_tokens,
               quantile_disc(age,[.5,.9,.95,.99]) AS age_p50_p90_p95_p99
        FROM distinct_uses GROUP BY ALL ORDER BY 1,2,3
    """)
    result["input_redundancy"] = records(con, """
        SELECT a.phase,a.kind,a.n AS actual_fact_uses,a.bad AS excluded_or_unreliable,
             a.n-a.bad-b.n AS same_material_repetitions,
             a.t AS isolated_native_fact_tokens,a.d AS displayed_header_tokens
        FROM (
            SELECT phase,kind,sum(n) AS n,sum(bad) AS bad,sum(t) AS t,sum(h) AS d
            FROM (SELECT phase,kind,sample_id,docref,count(*) AS n,count_if(NOT usable) AS bad,
                  sum(tokens) AS t,max(heading_tokens) AS h FROM used GROUP BY ALL)
            GROUP BY ALL
        ) a JOIN (SELECT phase,kind,count(*) AS n FROM distinct_uses GROUP BY ALL) b USING(phase,kind)
        ORDER BY 1,2
    """)
    result["unique"] = records(con, """
        SELECT phase,kind,count(DISTINCT event) AS unique_events,count(DISTINCT material) AS unique_facts,
               count(DISTINCT docref) AS unique_versions,count(*) AS fact_uses
        FROM distinct_uses GROUP BY ALL ORDER BY 1,2
    """)
    result["events_by_type"] = records(con, """
        SELECT phase,kind,split_part(event,':',1) AS event_type,count(DISTINCT event) AS unique_events,
               count(*) AS independent_fact_uses,count(DISTINCT sample_id) AS samples
        FROM distinct_uses GROUP BY ALL ORDER BY 1,2,3
    """)
    result["by_provider"] = records(con, """
        SELECT provider,scope,count(DISTINCT docref) AS used_versions,count(DISTINCT sample_id) AS used_samples,
               count(DISTINCT event) AS events
        FROM distinct_uses WHERE phase='train' AND kind='news' GROUP BY ALL ORDER BY 1,2
    """)
    result["per_sample"] = records(con, """
        WITH measured AS (
          SELECT sample_id,count(*) AS facts,count(DISTINCT event) AS events,
                 count(DISTINCT event) FILTER(WHERE kind='news') AS news_events,
                 count_if(kind='news') AS news_facts
          FROM distinct_uses GROUP BY 1
        ) SELECT a.phase,avg(facts) AS mean_facts,avg(events) AS mean_events,avg(news_events) AS mean_news_events,
            avg(news_facts) AS mean_news_facts,quantile_disc(facts,[0,.5,.9,.95,.99,1]) AS fact_distribution,
            quantile_disc(news_events,[0,.5,.9,.95,.99,1]) AS news_event_distribution
          FROM anchors a LEFT JOIN measured USING(sample_id) GROUP BY 1 ORDER BY 1
    """)
    result["repeated_news_events"] = records(con, """
        WITH uses AS (
            SELECT phase,event,count(DISTINCT sample_id) AS appearances FROM distinct_uses WHERE kind='news' GROUP BY ALL
        ) SELECT phase,count(*) AS unique_events,sum(appearances) AS event_appearances,
              max(appearances) AS most_shared,quantile_disc(appearances,[.5,.9,.95,.99]) AS uses_p50_p90_p95_p99,
              count_if(appearances>=100) AS events_used_at_least_100_times,
              sum(appearances) FILTER(WHERE appearances>=100) AS appearances_from_high_frequency_events
           FROM uses GROUP BY 1 ORDER BY 1
    """)
    result["distinct_sample_news_combinations"] = records(con, """
        SELECT phase,count(*) AS samples,count(DISTINCT events) AS unique_combinations
        FROM (SELECT phase,sample_id,list_sort(list_distinct(list(event))) AS events
              FROM distinct_uses WHERE kind='news' GROUP BY phase,sample_id)
        GROUP BY 1 ORDER BY 1
    """)
    result["news_event_age"] = records(con, """
        SELECT phase,scope,quantile_disc(age,[.5,.9,.95,.99]) AS age_p50_p90_p95_p99
        FROM (SELECT phase,scope,sample_id,event,min(age) AS age
              FROM distinct_uses WHERE kind='news' GROUP BY ALL)
        GROUP BY 1,2 ORDER BY 1,2
    """)
    result["catalog_events"] = records(con, """
        SELECT d.kind,count(DISTINCT t.event) AS unique_events
        FROM documents d JOIN (
           SELECT doc_version_id,unnest(event_keys) AS event FROM catalog
        ) t USING(doc_version_id) GROUP BY 1 ORDER BY 1
    """)
    result["candidate_funnel"] = candidate_funnel(con, release)
    result["frozen_coverage"] = records(con, f"SELECT phase,{COVERAGE} FROM anchors GROUP BY 1 ORDER BY 1")
    if slices:
        if not numeric:
            raise ValueError("A numeric release is required for supervised coverage slices")
        read_table(con, "supervised", numeric / "reports/training_samples.parquet")
        con.execute(f"""
            CREATE TEMP TABLE slices AS
            SELECT split,year(local_trade_date) AS year,industry_key,instrument_id,{COVERAGE}
            FROM "index" i SEMI JOIN supervised s USING(sample_id)
            GROUP BY GROUPING SETS ((split,year),(split,industry_key),(split,instrument_id))
        """)
        con.table("slices").write_parquet(str(slices), compression="zstd")
        result["supervised_by_year"] = records(con, """
            SELECT * EXCLUDE (industry_key,instrument_id) FROM slices WHERE year IS NOT NULL ORDER BY 1,2
        """)
        result["supervised_by_sector"] = records(con, """
            SELECT * EXCLUDE (year,instrument_id) FROM slices WHERE industry_key IS NOT NULL ORDER BY 1,2
        """)
    return result


def source_contribution(con, baseline, release, frozen, numeric):
    read_table(con, "previous_documents", baseline / "documents/*/part.parquet")
    read_table(con, "documents", release / "documents/*/part.parquet")
    read_table(con, "index", release / "sample_text_index/*/part.parquet")
    read_table(con, "supervised", numeric / "reports/training_samples.parquet")
    con.execute("""
        CREATE TEMP TABLE extra AS SELECT d.doc_version_id,d.kind,d.provider,d.scope,
            CASE WHEN EXISTS(SELECT 1 FROM previous_documents p WHERE d.source_url=p.source_url)
                 THEN 'existing_source_reassociated' ELSE 'verified_new_page' END AS provenance,
            len(list_filter(d.usable_facts,v->v)) AS facts,d.event_keys,d.semantic_keys,d.usable_facts
        FROM documents d ANTI JOIN previous_documents p USING(doc_version_id)
    """)
    con.execute("""
        CREATE TEMP TABLE extra_events AS
        SELECT kind,scope,provenance,event FROM (
            SELECT kind,scope,provenance,unnest(event_keys) AS event,unnest(usable_facts) AS usable FROM extra
        ) WHERE usable GROUP BY ALL
    """)
    con.execute("""
        CREATE TEMP TABLE new_events AS
        SELECT DISTINCT event FROM extra_events ANTI JOIN (
            SELECT unnest(event_keys) AS event FROM documents SEMI JOIN previous_documents USING(doc_version_id)
        ) prior USING(event)
    """)
    con.execute("""
        CREATE TEMP TABLE frozen_ids AS
        SELECT sample_id,'train' AS phase FROM read_parquet(?)
        UNION ALL SELECT sample_id,'validation' AS phase FROM read_parquet(?)
    """, [str(frozen / "train.parquet"), str(frozen / "validation.parquet")])
    con.execute("""
        CREATE TEMP TABLE hits AS SELECT raw.sample_id,e.doc_version_id,e.provider,e.scope,e.kind,e.provenance,
             f.phase,e.event_keys,e.semantic_keys,raw.parts FROM (
            SELECT i.sample_id,unnest(list_concat(news_refs,announcement_refs)) AS doc_version_id,
                   unnest(list_concat(news_parts,announcement_parts)) AS parts
            FROM "index" i SEMI JOIN supervised USING(sample_id)
        ) raw JOIN extra e USING(doc_version_id) LEFT JOIN frozen_ids f USING(sample_id)
    """)
    con.execute("""
        CREATE TEMP TABLE selected_extra AS SELECT sample_id,doc_version_id,provider,scope,kind,provenance,phase,
            unnest(list_transform(parts,p->event_keys[p+1])) AS event,
            unnest(list_transform(parts,p->semantic_keys[p+1])) AS fact FROM hits
    """)
    return {
        "manifest_sha256": file_hash(release / "manifest.json"),
        "new_library": records(con, """
            SELECT kind,provider,scope,provenance,count(*) AS documents,sum(facts) AS facts
            FROM extra GROUP BY ALL ORDER BY 1,2,3,4
        """),
        "unique_added_events": records(con, """
            SELECT kind,scope,provenance,count(DISTINCT event) AS events,
                   count(DISTINCT event) FILTER(WHERE n.event IS NOT NULL) AS previously_unseen_events
            FROM extra_events LEFT JOIN new_events n USING(event)
            GROUP BY ALL ORDER BY 1,2,3
        """),
        "actual_supervised_use": records(con, """
            SELECT kind,provider,scope,provenance,count(DISTINCT doc_version_id) AS selected_versions,
                 count(DISTINCT sample_id) AS samples,count(DISTINCT sample_id) FILTER(WHERE phase='train') AS frozen_train,
                 count(DISTINCT sample_id) FILTER(WHERE phase='validation') AS frozen_validation,
                 count(DISTINCT fact) AS unique_facts,count(DISTINCT event) AS unique_events
            FROM selected_extra GROUP BY ALL ORDER BY 1,2,3,4
        """),
        "selection_totals": records(con, """
            SELECT count(DISTINCT s.doc_version_id) AS selected_versions,count(DISTINCT s.sample_id) AS samples,
                   count(DISTINCT s.sample_id) FILTER(WHERE phase='train') AS frozen_train,
                   count(DISTINCT s.sample_id) FILTER(WHERE phase='validation') AS frozen_validation,
                   count(DISTINCT s.fact) AS unique_facts, count(DISTINCT s.event) AS unique_events,
                   count(DISTINCT s.event) FILTER(WHERE n.event IS NOT NULL) AS previously_unseen_events,
                   (SELECT count(*) FROM new_events) AS previously_unseen_catalog_events
            FROM selected_extra s LEFT JOIN new_events n USING(event)
        """)[0],
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("text", "catalog", "frozen", "output", "scratch"):
        parser.add_argument("--" + name, type=Path, required=True)
    parser.add_argument("--numeric", type=Path)
    parser.add_argument("--slices", type=Path)
    parser.add_argument("--baseline", type=Path)
    parser.add_argument("--source-contribution", type=Path)
    args = parser.parse_args()
    args.scratch.mkdir(parents=True, exist_ok=True)
    con = duckdb.connect(config={"threads": "4", "memory_limit": "3GB", "temp_directory": str(args.scratch)})
    con.execute("SET TimeZone='UTC'")
    result = summarize(con, args.text, args.catalog, args.frozen, args.numeric, args.slices)
    write_json(args.output, result)
    if args.source_contribution:
        if args.baseline is None or args.numeric is None:
            parser.error("source contribution requires the baseline text and numeric releases")
        write_json(args.source_contribution, source_contribution(con, args.baseline, args.text, args.frozen, args.numeric))


if __name__ == "__main__":
    main()
