"""Stage reviewed original paragraphs of dated tariff decisions and changes."""

from __future__ import annotations

import argparse
import json
from collections import defaultdict
from pathlib import Path

import pyarrow as pa
import pyarrow.parquet as pq

from kurumi.cn_m3_facts import FACTS, catalog_row, fact_importance
from kurumi.cn_m3_qualify import industry_dictionary
from kurumi.cn_news_relevance import WINDOWS
from kurumi.cn_text_corpus import NativeBudget, publication
from kurumi.cn_text_facts import fact_key
from kurumi.cn_text_sources import sha

# Paragraph ordinals from the verified origin pages. Attachments are excluded.
DECISIONS = {
    "t20180408_2862844.htm": ((4, 6, 8), ("农林牧渔", "汽车", "化工", "基础化工")),
    "t20180616_2930325.htm": ((4, 6, 8, 10), ("CN",)),
    "t20180803_2980950.htm": ((4, 6, 8), ("CN",)),
    "t20180808_2983770.htm": ((2, 4), ("CN",)),
    "t20180918_3022592.htm": ((2, 4), ("CN",)),
    "t20181214_3093439.htm": ((2, 4), ("汽车",)),
    "t20190331_3209705.htm": ((2, 4), ("汽车",)),
    "t20190513_3256788.htm": ((4, 6), ("CN",)),
    "t20190823_3372928.htm": ((4, 6, 8, 10), ("CN",)),
    "t20190823_3372941.htm": ((6, 8), ("汽车",)),
    "t20191215_3441954.htm": ((4,), ("CN",)),
    "t20200206_3466540.htm": ((2, 4), ("CN",)),
}


def stage(source, output, numeric, tokenizer):
    dictionary = industry_dictionary(numeric)
    budget = NativeBudget(tokenizer)
    seen = set()
    years = defaultdict(list)
    with source.open(encoding="utf-8") as raw:
        for line in raw:
            entry = json.loads(line)
            url = entry["source_url"]
            source_id = url.rsplit("/", 1)[-1]
            if source_id not in DECISIONS:
                continue
            if source_id in seen or entry["publication_evidence"] != "publisher archive and dated article":
                raise ValueError(f"Missing or ambiguous publication evidence in {source_id}")
            seen.add(source_id)
            day, _, available, precision = publication(entry["published_raw"])
            if not day or not available or precision != "date":
                raise ValueError(f"Unverified date for {source_id}")
            ordinals, exposures = DECISIONS[source_id]
            lines = entry["body"].split("\n")
            parts = [lines[i].strip() for i in ordinals]
            costs = budget.counts(parts)
            if any(cost > 550 or cost < 8 for cost in costs) or not all("关税" in part for part in parts):
                raise ValueError(f"Source paragraph ordinals changed: {source_id}")
            targets = exposures if exposures == ("CN",) else tuple(sorted(
                {target for exposure in exposures for target in dictionary.get(exposure, ())}
            ))
            if not targets:
                raise ValueError(f"No dated industry vocabulary for {source_id}")
            ref = f"{day.year}:" + sha(("mof-trade\0" + url).encode())[:32]
            row = entry | dict(
                doc_version_id=ref, kind="news", document_class="news", publisher="财政部",
                published_local_day=day, available_at=available, time_precision=precision,
                correction_or_progress=any(word in entry["title"] for word in ("调整", "继续", "恢复", "暂不实施")),
            )
            facts = [(part, fact_key("other|external_shock", None, part), False, cost,
                      fact_importance(part, "news") + 9) for part, cost in zip(parts, costs, strict=True)]
            years[day.year].append(catalog_row(
                row, None, None, facts, budget, scope="other", topic="external_shock",
                targets=targets, age=WINDOWS["external_shock"],
            ))
    if seen != DECISIONS.keys():
        raise ValueError("One or more reviewed tariff decisions are missing")
    for year, rows in years.items():
        path = output / f"year={year}" / "part.parquet"
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        pq.write_table(pa.Table.from_pylist(rows, schema=FACTS), tmp, compression="zstd")
        tmp.replace(path)
    return len(seen), sum(len(row["input_parts"]) for rows in years.values() for row in rows)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for arg in ("source", "output", "numeric", "tokenizer"):
        parser.add_argument("--" + arg, type=Path, required=True)
    args = parser.parse_args()
    print(stage(args.source, args.output, args.numeric, args.tokenizer))
