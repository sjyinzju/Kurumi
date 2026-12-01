"""Measure dated industry membership on the frozen M2 V3 training anchors."""

from __future__ import annotations

import argparse
import json
from pathlib import Path

import duckdb


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    for name in ("numeric", "formal", "frozen", "memberships", "output"):
        cli.add_argument("--" + name, type=Path, required=True)
    args = cli.parse_args()
    args.output.mkdir(parents=True, exist_ok=True)
    with duckdb.connect(config={"threads": "4", "memory_limit": "3GB",
                                "temp_directory": str(args.output / "spill")}) as con:
        con.execute("SET TimeZone='UTC'")
        con.execute("""
            CREATE TEMP TABLE anchors AS
            SELECT i.sample_id,i.instrument_id,i.issuer_id,i.local_trade_date,i.asof_utc,i.industry_key,
                   (i.combined_news_scope_bits & 2)>0 AS selected_industry
            FROM read_parquet(?) AS i SEMI JOIN read_parquet(?) AS f USING(sample_id)
        """,[str(args.formal / "sample_text_index/*/part.parquet"), str(args.frozen / "train.parquet")])
        con.execute("""
            CREATE TEMP TABLE identified AS
            SELECT a.*,s.symbol_asof FROM anchors a
            JOIN read_parquet(?) s USING(instrument_id,issuer_id,local_trade_date)
        """,[str(args.numeric / "stock_daily/market_id=CN/year=*/*.parquet")])
        if con.execute("""SELECT count(*)=60000 AND count(DISTINCT sample_id)=60000 FROM identified""").fetchone() != (True,):
            raise ValueError("The security identity join changed the frozen population")
        con.execute("""
            CREATE TEMP TABLE dated_member AS
            SELECT i.sample_id,i.instrument_id,i.issuer_id,i.local_trade_date,i.asof_utc,
                   i.symbol_asof AS stock_code,m.industry_code,m.industry_name,m.published_date,m.first_local_day,
                   m.next_local_day,m.quarter,m.source,m.attachment,m.page,m.attachment_sha256,m.status
            FROM identified i
            JOIN read_parquet(?) m ON m.stock_code=i.symbol_asof
                 AND timezone('Asia/Shanghai', i.asof_utc)::DATE >= m.first_local_day
                 AND timezone('Asia/Shanghai', i.asof_utc)::DATE < m.next_local_day
            WHERE m.status='dated_original'
        """,[str(args.memberships)])
        if con.execute("""SELECT count(*)=count(DISTINCT sample_id) AND
                          count_if(published_date>=timezone('Asia/Shanghai',asof_utc)::DATE)=0
                          FROM dated_member""").fetchone() != (True,):
            raise ValueError("Industry membership has ambiguous or future evidence")
        cur = con.execute("""
            SELECT CASE WHEN grouping(year(i.local_trade_date))=1 THEN 'all' ELSE year(i.local_trade_date)::VARCHAR END AS year,
              count(*) AS frozen_samples, count_if(i.industry_key IS NOT NULL) AS existing_strict_sw,
              count_if(m.sample_id IS NOT NULL) AS dated_csrc,
              count_if(m.sample_id IS NOT NULL AND i.industry_key IS NULL) AS missing_sw_with_dated_csrc,
              count_if(m.sample_id IS NOT NULL OR i.industry_key IS NOT NULL) AS either,
              count_if(i.selected_industry) AS published_industry_news,
              count_if(m.sample_id IS NOT NULL AND NOT i.selected_industry) AS has_csrc_missing_industry_news
            FROM identified i LEFT JOIN dated_member m USING(sample_id)
            GROUP BY GROUPING SETS ((year(i.local_trade_date)),()) ORDER BY 1
        """)
        headings = [d[0] for d in cur.description]
        summary = [dict(zip(headings, row, strict=True)) for row in cur.fetchall()]
        con.table("dated_member").write_parquet(str(args.output / "frozen_train_memberships.parquet"), compression="zstd")
        result = {"proof": "day-cutoff join with stored symbol_asof and dated original classification",
                  "training": summary}
    (args.output / "frozen_industry_audit.json").write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(result, ensure_ascii=False))


if __name__ == "__main__":
    main()
