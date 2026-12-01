"""Score actual V9 news input with the same financial relevance gates used for M3."""

from __future__ import annotations

import argparse
from collections import Counter, defaultdict
from pathlib import Path

import duckdb
import pyarrow as pa

from kurumi.cn_m3_qualify import industry_dictionary
from kurumi.cn_m3_text_index import SCOPE_BITS
from kurumi.cn_news_relevance import background_facts
from kurumi.cn_text_sources import file_hash, read_json, write_json


def assess(numeric, previous, m2, scratch):
    con = duckdb.connect(config={"threads": "5", "memory_limit": "3GB", "temp_directory": str(scratch)})
    con.execute("SET enable_progress_bar=false")
    industries = industry_dictionary(numeric)
    con.read_parquet(str(previous / "documents/*/*.parquet")).create_view("legacy_docs")
    con.execute("""
        CREATE TEMP TABLE model_docs AS SELECT doc_version_id,kind,evidence_issuer_id,evidence_keys
        FROM legacy_docs WHERE coalesce(input_text,'') <> ''
    """)
    shapes = set()
    for batch in con.execute("""
        SELECT doc_version_id,title,provider,input_text,published_local_day FROM legacy_docs
        WHERE kind='news' AND evidence_issuer_id IS NULL AND coalesce(input_text,'')<>''
    """).to_arrow_reader(4096):
        for row in batch.to_pylist():
            text = "\n".join(row["input_text"].splitlines()[2:])
            for fact in background_facts(row["title"], text, row["provider"], industries, row["published_local_day"]):
                for target in fact.targets:
                    shapes.add((row["doc_version_id"], SCOPE_BITS[fact.scope], target))
    relation = sorted(shapes)
    con.register("relevance", pa.table({
        "docid": pa.array((x[0] for x in relation), pa.string()),
        "bit": pa.array((x[1] for x in relation), pa.uint8()),
        "target": pa.array((x[2] for x in relation), pa.string()),
    }))
    con.execute("CREATE TEMP TABLE background AS SELECT * FROM relevance")
    con.read_parquet(str(numeric / "reports/training_samples.parquet")).project("sample_id").create_view("supervised")
    con.execute("""
        CREATE TEMP TABLE cohort AS SELECT sample_id,'train' AS phase FROM read_parquet(?)
        UNION ALL SELECT sample_id,'validation' AS phase FROM read_parquet(?)
    """, [str(m2 / "train.parquet"), str(m2 / "validation.parquet")])
    month_count = defaultdict(dict)
    strata = defaultdict(Counter)
    frozen_strata = defaultdict(Counter)
    for part in sorted((previous / "sample_text_index").glob("month=*/part.parquet")):
        month = part.parent.name.split("=")[1]
        con.read_parquet(str(part)).create_view("baseline", replace=True)
        con.execute("""
            CREATE OR REPLACE TEMP TABLE old_rows AS
            SELECT b.*,f.phase FROM baseline b LEFT JOIN cohort f USING(sample_id)
            SEMI JOIN supervised m USING(sample_id)
        """)
        con.execute("""
            CREATE OR REPLACE TEMP TABLE old_news AS
            SELECT sample_id,issuer_id,industry_key,unnest(news_refs) AS doc_id,
                   unnest(news_parts) AS parts FROM old_rows WHERE len(news_refs)>0
        """)
        con.execute("""
            CREATE OR REPLACE TEMP TABLE company AS
            SELECT n.*,d.evidence_keys FROM old_news n JOIN model_docs d ON n.doc_id=d.doc_version_id
            WHERE n.issuer_id=d.evidence_issuer_id AND len(d.evidence_keys)>0
        """)
        con.execute("""
            CREATE OR REPLACE TEMP TABLE ann_overlaps AS
            SELECT a.sample_id, unnest(
                CASE WHEN len(a.parts)=0 THEN d.evidence_keys
                     ELSE list_transform(a.parts,i->list_extract(d.evidence_keys,i+1)) END
            ) AS key
            FROM (
                SELECT sample_id,unnest(announcement_refs) AS doc_id,unnest(announcement_parts) AS parts
                FROM old_rows SEMI JOIN company USING(sample_id)
            ) a JOIN model_docs d ON d.doc_version_id=a.doc_id
        """)
        con.execute("""
            CREATE OR REPLACE TEMP TABLE old_qualified AS
            WITH company_fact AS (
                SELECT sample_id, 1 AS bit,
                   unnest(CASE WHEN len(parts)=0 THEN evidence_keys ELSE
                               list_transform(parts,i->list_extract(evidence_keys,i+1)) END) AS key
                FROM company
            ), qualified_any AS (
                SELECT sample_id,bit FROM company_fact a ANTI JOIN ann_overlaps b USING(sample_id,key)
                UNION ALL
                SELECT n.sample_id,b.bit FROM old_news n JOIN background b ON b.docid=n.doc_id
                WHERE b.target='CN' OR b.target=n.industry_key
            )
            SELECT sample_id,bit_or(bit) AS scopes FROM qualified_any GROUP BY 1
        """)
        for selected, key, restrict, target in (
            (strata, "split", "true", True), (frozen_strata, "phase", "phase IS NOT NULL", False)
        ):
            q = con.execute(f"""
                SELECT {key}, count(*) AS samples,count_if(len(news_refs)>0) AS has_news_field,
                       count_if(scopes>0) AS effective_news, count_if(len(announcement_refs)>0) AS announcement,
                       count_if(scopes>0 OR len(announcement_refs)>0) AS either,
                       {", ".join(f"count_if((scopes & {bit})<>0) AS {scope}_news" for scope, bit in SCOPE_BITS.items())}
                FROM old_rows LEFT JOIN old_qualified USING(sample_id)
                WHERE {restrict} GROUP BY 1 ORDER BY 1
            """)
            columns = [x[0] for x in q.description]
            for group, *values in q.fetchall():
                figures = {k: v or 0 for k, v in zip(columns[1:], values, strict=True)}
                selected[group].update(figures)
                if target:
                    month_count[month][group] = figures
        if month.endswith(("-06", "-12")):
            print(f"Checked actual old inputs through {month}", flush=True)
    con.close()
    manifest = read_json(previous / "manifest.json")
    return {
        "v9_manifest_sha256": file_hash(previous / "manifest.json"), "basis": manifest["sample_manifest_sha256"],
        "method": "actual old joint inputs with current evidence relevance and historical industry",
        "supervised_split": strata, "frozen": frozen_strata, "month": month_count,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("numeric", "previous", "m2", "scratch", "output"):
        parser.add_argument("--" + name, type=Path, required=True)
    args = parser.parse_args()
    args.scratch.mkdir(parents=True, exist_ok=True)
    write_json(args.output, assess(args.numeric, args.previous, args.m2, args.scratch))


if __name__ == "__main__":
    main()
