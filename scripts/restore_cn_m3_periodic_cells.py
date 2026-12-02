
"""Apply source-validated and budget-checked financial-table cells to a staged catalog."""

import argparse
import json
from collections import defaultdict
from pathlib import Path

import duckdb
import pyarrow as pa
import pyarrow.parquet as pq

from kurumi.cn_m3_periodic_cells import original_repair_matches, part_sha256, signed_restorations
from kurumi.cn_m3_semantics import event_identity, material_identity
from kurumi.cn_text_corpus import NativeBudget
from kurumi.cn_text_sources import file_hash, write_json


def update_documents(directory, baseline, proposal, tokenizer, report):
    directory, baseline = directory.resolve(), baseline.resolve()
    if directory.is_relative_to(baseline) or not directory.is_dir() or report.exists():
        raise ValueError("Please supply a separate staged catalog and unused repair receipt")
    sources = signed_restorations(baseline)
    budget = NativeBudget(tokenizer)
    jobs = defaultdict(dict)
    for line in proposal.read_text(encoding="utf-8").splitlines():
        item = json.loads(line)
        ref, ordinal = item["doc_version_id"], item["ordinal"]
        if (ref, ordinal) not in sources or ordinal in jobs[ref]:
            raise ValueError(f"Unexpected or repeated original evidence slot {ref}:{ordinal}")
        jobs[ref][ordinal] = item
    years = {key.split(":", 1)[0] for key in jobs}
    applied = []
    for year in sorted(years):
        path = directory / f"year={year}" / "part.parquet"
        pending = path.with_name("cell-repair.tmp")
        with pq.ParquetFile(path) as src, pq.ParquetWriter(
            pending, src.schema_arrow, compression="zstd", compression_level=8
        ) as writer:
            for batch in src.iter_batches(batch_size=1024):
                rows = batch.to_pylist()
                for document in rows:
                    ref = document["doc_version_id"]
                    for i, item in jobs.pop(ref, {}).items():
                        before, after = document["input_parts"][i], item["processed_text"]
                        if (part_sha256(before) != item["installed_slot_sha256"]
                                or not original_repair_matches(document, i, before, after, sources)):
                            raise ValueError(f"Incorrect original PDF or target slot {ref}:{i}")
                        cost = budget.count(after)
                        if cost > budget.count(before):
                            raise ValueError(f"The repaired table exceeds its previous span price: {ref}:{i}")
                        document["input_parts"][i] = after
                        document["fact_tokens"][i] = cost
                        document["semantic_keys"][i] = material_identity(document, after, document["evidence_keys"][i])
                        document["event_keys"][i] = event_identity(document, after)
                        applied.append({"doc_version_id": ref, "ordinal": i, "source": document["source_url"],
                                        "before_sha256": part_sha256(before), "after_sha256": part_sha256(after)})
                writer.write_table(pa.Table.from_pylist(rows, schema=src.schema_arrow))
        pending.replace(path)
    if jobs or not applied:
        raise ValueError("Some planned repairs are absent from the staged catalog")
    write_json(report, {"baseline": file_hash(baseline / "manifest.json"), "repaired_slots": len(applied),
                        "proposal_sha256": file_hash(proposal), "repaired": applied})
    return applied


def affected_rows(baseline, repaired, output):
    with duckdb.connect(config={"threads": "4", "memory_limit": "2GB"}) as con:
        con.register("repairs", pa.Table.from_pylist(repaired))
        con.read_parquet(str(baseline / "sample_text_index/*/part.parquet")).project(
            "sample_id,announcement_refs,announcement_parts"
        ).create_view("idx")
        con.execute("""
            COPY (
                WITH matched AS (
                    SELECT sample_id,unnest(announcement_refs) AS doc_version_id,unnest(announcement_parts) AS positions
                    FROM idx WHERE list_has_any(announcement_refs, (SELECT list(distinct doc_version_id) FROM repairs))
                )
                SELECT DISTINCT sample_id FROM matched i JOIN repairs r USING(doc_version_id)
                WHERE list_contains(positions,r.ordinal) ORDER BY sample_id
            ) TO ? (FORMAT 'PARQUET',COMPRESSION 'ZSTD')
        """, [str(output)])


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for field in ("catalog", "baseline", "proposal", "tokenizer", "report", "affected"):
        parser.add_argument("--" + field, type=Path, required=True)
    args = parser.parse_args()
    repaired = update_documents(args.catalog, args.baseline, args.proposal, args.tokenizer, args.report)
    affected_rows(args.baseline, repaired, args.affected)
    print(f"Restored {len(repaired)} verified table fact slots", flush=True)
