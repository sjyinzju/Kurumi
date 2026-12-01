"""Point-in-time industry evidence from dated CSRC classification releases."""

from pathlib import Path

OBSERVED_INDUSTRY_FILE = "observed_industries.parquet"
OBSERVED_INDUSTRY_COLUMN = "observed_industry_key"
OBSERVED_INDUSTRY_CONTRACT = "csrc2012-quarterly.v1"

OBSERVED_INDUSTRY_KEY = "'CSRC2012|' || m.industry_code"
OBSERVED_INDUSTRY_JOIN = """
    LEFT JOIN csrc_members m ON m.stock_code=q.symbol_asof
     AND timezone('Asia/Shanghai',y.asof_utc)::DATE >= m.first_local_day
     AND timezone('Asia/Shanghai',y.asof_utc)::DATE < m.next_local_day
"""


def load_csrc_members(con, source):
    con.read_parquet(str(source)).filter("status='dated_original'").project(
        "stock_code,industry_code,published_date,first_local_day,next_local_day"
    ).create_view("csrc_members")
    checked = con.execute("""
        SELECT count(*),count_if(
            stock_code IS NULL OR industry_code IS NULL
            OR NOT regexp_full_match(stock_code,'[0-9]{6}') OR NOT regexp_full_match(industry_code,'[0-9]{2}')
            OR published_date IS NULL OR first_local_day IS NULL OR next_local_day IS NULL
            OR first_local_day <> published_date+1 OR first_local_day>=next_local_day
            OR previous_end>first_local_day
        )
        FROM (
            SELECT *,lag(next_local_day) OVER(PARTITION BY stock_code ORDER BY first_local_day) AS previous_end
            FROM csrc_members
        )
    """).fetchone()
    if not checked[0] or checked[1]:
        raise ValueError("Invalid or overlapping dated industry observations")


def observed_industry_file(directory, manifest):
    selector = manifest["config"].get("observed_industry")
    if selector is None:
        return None
    if selector != OBSERVED_INDUSTRY_CONTRACT or OBSERVED_INDUSTRY_FILE not in manifest["files"]:
        raise ValueError("Missing or unknown observed industry evidence")
    return Path(directory) / OBSERVED_INDUSTRY_FILE
