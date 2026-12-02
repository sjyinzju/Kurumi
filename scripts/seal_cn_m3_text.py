"""Seal the accepted M3 candidate without carrying forward the raw-source library."""

from __future__ import annotations

import argparse
import shutil
from pathlib import Path

import duckdb
import pyarrow.parquet as pq

from kurumi.cn_m3_event_fusion import EVENT_FUSION_SELECTIONS
from kurumi.cn_m3_facts import compact_fact
from kurumi.cn_m3_periodic_cells import original_repair_matches, signed_restorations
from kurumi.cn_m3_semantics import compact_language, numeric_marks
from kurumi.cn_text_facts import normal_literal
from kurumi.cn_text_sources import file_hash, read_json, write_json
from kurumi.text_input import COMPACT_TEXT_FORMAT


def migration_receipt(candidate, legacy):
    """Check every previously attributed model fact across the storage migration."""
    if read_json(legacy / "manifest.json")["format"] == COMPACT_TEXT_FORMAT:
        return compact_migration_receipt(candidate, legacy)
    con = duckdb.connect(config={"threads": "5", "memory_limit": "4GB"})
    con.read_parquet(str(legacy / "documents/*/*.parquet")).create_view("previous")
    con.read_parquet(str(candidate / "documents/*/*.parquet")).create_view("compact")
    counts = con.execute("""
        SELECT count(*) FILTER (WHERE len(a.evidence_keys)>0 AND a.evidence_issuer_id IS NOT NULL),
               sum(len(a.evidence_keys)) FILTER (WHERE a.evidence_issuer_id IS NOT NULL)
        FROM previous a
    """).fetchone()
    missing = con.execute("""
        SELECT a.doc_version_id, a.title, a.kind, a.provider, a.source_url, ordinal, parts[ordinal] AS old_fact,
               b.input_parts AS converted_parts
        FROM (
           SELECT doc_version_id,title,kind,provider,source_url,input_parts AS parts,
                  unnest(evidence_keys) AS fact, generate_subscripts(evidence_keys,1) AS ordinal
           FROM previous WHERE len(evidence_keys)>0 AND evidence_issuer_id IS NOT NULL
        ) a
        LEFT JOIN compact b USING(doc_version_id)
        WHERE b.evidence_keys IS NULL OR NOT list_contains(b.evidence_keys,a.fact)
    """).to_arrow_table().to_pylist()
    lost, removed, collapsed = [], 0, 0
    for row in missing:
        if not (converted := compact_fact(row["old_fact"])):
            removed += 1
        elif normal_literal(converted) in {normal_literal(part) for part in row["converted_parts"] or ()}:
            collapsed += 1
        else:
            lost.append(row)
    con.close()
    return {
        "old_attributed_document_versions": counts[0],
        "old_attributed_facts": counts[1],
        "explicitly_removed_nonfinancial_passages": removed, "confirmed_exact_duplicate_passages": collapsed,
        "untransferred_attributed_facts": len(lost),
        "untransferred_examples": [{k: v for k, v in row.items() if k not in {"old_fact", "converted_parts"}}
                                    for row in lost[:20]],
    }


def compact_migration_receipt(candidate, legacy):
    """Require the same source, clock, issuer and evidence slots across a compressed upgrade."""
    con = duckdb.connect(config={"threads": "4", "memory_limit": "3GB"})
    fields = ("kind", "scope", "topic", "title", "provider", "source_url", "published_local_day", "available_at",
              "time_precision", "instrument_id", "issuer_id", "targets", "lifetime_days", "document_class",
              "version_group", "event_thread", "is_update", "duplicate_group", "evidence_keys")
    changed = " OR ".join(f"a.{c} IS DISTINCT FROM b.{c}" for c in fields)
    original_cells = signed_restorations(legacy)
    documents = facts = revised = verified_cells = violations = 0
    try:
        for path in sorted((legacy / "documents").glob("year=*/part.parquet")):
            other = candidate / "documents" / path.parent.name / path.name
            con.read_parquet(str(path)).create_view("old", replace=True)
            con.read_parquet(str(other)).create_view("new", replace=True)
            count, volume = con.execute("SELECT count(*),sum(len(evidence_keys)) FROM old").fetchone()
            documents += count
            facts += volume
            mismatch = con.execute(f"""
                SELECT a.doc_version_id FROM old a LEFT JOIN new b USING(doc_version_id)
                WHERE b.doc_version_id IS NULL OR {changed} LIMIT 1
            """).fetchone()
            if mismatch:
                raise ValueError(f"Missing or changed original evidence binding in {path.parent.name}: {mismatch[0]}")
            for batch in con.execute("""
                SELECT a.doc_version_id,a.kind,a.document_class,a.source_url,
                       a.input_parts AS before,b.input_parts AS after
                FROM old a JOIN new b USING(doc_version_id) WHERE a.input_parts<>b.input_parts
            """).to_arrow_reader(2048):
                for row in batch.to_pylist():
                    for ordinal, (before, after) in enumerate(zip(row["before"], row["after"], strict=True)):
                        if before == after:
                            continue
                        if compact_language(before) == after and numeric_marks(before) == numeric_marks(after):
                            revised += 1
                        elif original_repair_matches(row, ordinal, before, after, original_cells):
                            verified_cells += 1
                        else:
                            violations += 1
    finally:
        con.close()
    return {
        "old_attributed_document_versions": documents, "old_attributed_facts": facts,
        "verified_rewritten_facts": revised, "verified_original_table_repairs": verified_cells,
        "untransferred_attributed_facts": violations,
        "source_time_issuer_and_evidence_slots_equal": True,
    }


def native_capacity(previous, candidate):
    """Compare all original encoder requests under the unchanged cohort contract."""
    with duckdb.connect(config={"threads": "2", "memory_limit": "1GB"}) as con:
        for name, root in (("previous", previous), ("candidate", candidate)):
            path = root / "training" / "native_token_counts.parquet"
            con.read_parquet(str(path)).create_view(name)
            if con.sql(f"""
                SELECT count(*),count(DISTINCT sample_id),count(G0),count(GNA) FROM {name}
            """).fetchone() != (63_000,) * 4:
                raise ValueError("The native comparison requires the same unique 63,000 samples")
        cursor = con.sql("""
            SELECT p.split,count(*) AS originals,count_if(p.G0<>c.G0 OR p.split<>c.split) AS changes,
                   count_if(c.GNA>p.GNA) AS longer_joint_rows,max(c.GNA-p.GNA) AS maximum_growth,
                   sum(p.GNA) AS prior_tokens,sum(c.GNA) AS new_tokens,
                   sum(p.GNA-p.G0) AS prior_text_tokens,sum(c.GNA-c.G0) AS new_text_tokens
            FROM previous p JOIN candidate c USING(sample_id) GROUP BY 1 ORDER BY 1
        """)
        names = [field[0] for field in cursor.description]
        rows = [dict(zip(names, row, strict=True)) for row in cursor.fetchall()]
    if {r["split"]: r["originals"] for r in rows} != {"train": 60_000, "validation": 3_000}:
        raise ValueError("The compared native sample IDs or cohorts changed")
    return rows


def verify_evidence(candidate, legacy, coverage, semantic, native, migration):
    m = read_json(candidate / "manifest.json")
    digest = file_hash(candidate / "manifest.json")
    if m["format"] != COMPACT_TEXT_FORMAT:
        raise ValueError("Not a compact candidate")
    if file_hash(legacy / "manifest.json") != m["legacy_manifest_sha256"]:
        raise ValueError("The previous release changed before migration")
    census = read_json(coverage)
    review = read_json(semantic)
    audit = read_json(native)
    view = read_json(candidate / "training/frozen.json")
    storage = read_json(migration)
    if not census["compact_full_index_verified"] or (
        census["manifest_sha256"], census["indexed_samples"]
    ) != (digest, m["sample_count"]):
        raise ValueError("Full structured alignment and source selection must match the candidate")
    if review["manifest_sha256"] != digest or review["fixed_pairs"] != review["fixed_full_pairs"]:
        raise ValueError("An incomplete or different fixed-review sample set")
    benchmark = candidate / "fixed_reference.parquet"
    if pq.ParquetFile(benchmark).metadata.num_rows != review["literal_and_supported_lower_bound"]["before"]["total"]:
        raise ValueError("Original benchmark evidence was not transferred")
    prior_benchmark = legacy / "fixed_reference.parquet"
    if prior_benchmark.is_file() and file_hash(benchmark) != file_hash(prior_benchmark):
        raise ValueError("The frozen benchmark changed")
    if view["status"] != "frozen" or view["text_manifest_sha256"] != digest or audit["sample_count"] != 63_000 or not (
        audit["m2_encoded_baseline_equal"] and audit["labels_masks_weight_equal"]
        and audit["all_conditions_keep_native_branches_and_readout"]
    ):
        raise ValueError("Missing actual full M2 V3 native encoding and label checks")
    exported = candidate / "training/GNA.sqlite"
    export = read_json(candidate / "training/GNA.export.json")
    if (export["group"] != "GNA" or not export["m2_trainer_cache_validated"]
            or not export["targets_weights_order_checked"] or export["sha256"] != file_hash(exported)):
        raise ValueError("The bundled trainer view did not pass its audit")
    if storage["untransferred_attributed_facts"]:
        raise ValueError("Previously attributed useful facts are missing from the shared M3 library")
    if m["config"].get("selection") in EVENT_FUSION_SELECTIONS and (
        review["event_fusion"].get("samples_with_missing_numeric_values") != 0
    ):
        raise ValueError("The fixed event-fusion replay did not preserve all selected numerical values")
    if m["config"].get("selection") in EVENT_FUSION_SELECTIONS:
        fusion = read_json(candidate / "event_fusion_audit.json")
        capacity = fusion["native_capacity"]
        if (fusion["candidate"] != digest or sum(row["originals"] for row in capacity) != 63_000
                or any(r["changes"] for r in capacity)):
            raise ValueError("The frozen event audit differs from these original samples")
        if m.get("frozen_native_budget") == "cohort_tokens.v1":
            proof = read_json(candidate / "frozen_text_budget_reallocation.json")
            actual = native_capacity(legacy, candidate)
            native_files = {"train.parquet", "validation.parquet", "train_text.parquet", "validation_text.parquet",
                            "native_token_counts.parquet", "native_audit.json"}
            if (proof["reference_manifest_sha256"] != file_hash(legacy / "manifest.json")
                    or proof["candidate_manifest_sha256"] != digest or capacity != actual
                    or not proof["exact_requests_match_audited_source"] or set(proof["native_files"]) != native_files
                    or any(file_hash(candidate / "training" / name) != proof["native_files"][name]
                           for name in native_files)
                    or any(r["changes"] or r["new_tokens"] > r["prior_tokens"]
                           or r["maximum_growth"] > proof["maximum_per_sample_growth"] for r in actual)):
                raise ValueError("The reallocated native requests exceed the verified cohort or per-sample cap")
        elif any(r["longer_joint_rows"] for r in capacity):
            raise ValueError("The frozen event inputs exceed the compared native sample budgets")
    return m, digest, census, review, audit, storage


def seal(candidate, legacy, coverage, semantic, native, migration):
    manifest, digest, census, review, audit, storage = verify_evidence(
        candidate, legacy, coverage, semantic, native, migration)
    files = manifest["files"]
    for name, path in (("coverage.json", coverage), ("quality.json", semantic), ("conversion.json", migration)):
        target = candidate / name
        if target.resolve() != path.resolve():
            shutil.copyfile(path, target)
        files[name] = {"sha256": file_hash(target), "bytes": target.stat().st_size}
    if manifest.get("frozen_native_budget") == "cohort_tokens.v1":
        budget_proof = candidate / "frozen_text_budget_reallocation.json"
        files[budget_proof.name] = {"sha256": file_hash(budget_proof), "bytes": budget_proof.stat().st_size}
    benchmark = candidate / "fixed_reference.parquet"
    files[benchmark.name] = {"sha256": file_hash(benchmark), "bytes": benchmark.stat().st_size}
    identity = candidate / "identity_migration.json"
    if identity.is_file():
        files[identity.name] = {"sha256": file_hash(identity), "bytes": identity.stat().st_size}
    selection = manifest["config"].get("selection")
    measured_events = selection in {"cn-m3-joint-events.v2", *EVENT_FUSION_SELECTIONS}
    if measured_events:
        for name in ("event_metrics.json", "supervised_slices.parquet", "source_contribution.json"):
            path = candidate / name
            files[name] = {"sha256": file_hash(path), "bytes": path.stat().st_size}
    for name in (
        "train.parquet", "validation.parquet", "train_text.parquet", "validation_text.parquet", "frozen.json",
        "native_token_counts.parquet", "native_audit.json", "GNA.sqlite", "GNA.training.json", "GNA.export.json",
    ):
        path = candidate / "training" / name
        files["training/" + name] = {"sha256": file_hash(path), "bytes": path.stat().st_size}
    splits = census["supervised_split"].values()
    count = sum(p["samples"] for p in splits)
    news = sum(p["news_in_joint"] for p in splits)
    if measured_events:
        events = read_json(candidate / "event_metrics.json")
        if events["manifest_sha256"] != digest or events["version"] != manifest["text_version"]:
            raise ValueError("Event audit does not match the selected text")
    if selection in EVENT_FUSION_SELECTIONS:
        for name in ("acquisition.json", "event_fusion_audit.json"):
            path = candidate / name
            files[name] = {"sha256": file_hash(path), "bytes": path.stat().st_size}
    ann = sum(p["announcement"] for p in splits)
    quality = review["literal_and_supported_lower_bound"].get("after", {})
    manifest.update(
        dataset_status="TEXT_READY", audited_candidate_manifest_sha256=digest,
        modality_readiness={"news": "ready", "announcement": "ready"},
        metrics=dict(samples=count, effective_news=news, announcement=ann,
                     news_target_met=10 * news >= 9 * count,
                     literal_financial_facts=quality.get("literal"),
                     qualified_semantic_lower_bound=quality.get("semantic_lower_bound"),
                     fixed_financial_facts=quality.get("total")),
        native_frozen={"train_samples": 60_000, "validation_samples": 3_000, "m2_matched": True,
                       "training_view": "training/frozen.json", "native_gna": "training/GNA.sqlite"},
    )
    if selection in EVENT_FUSION_SELECTIONS:
        populations = dict(census["supervised_split"]) | {
            "frozen_" + k: v for k, v in census["frozen"].items()
        }
        scopes = ("company", "industry", "market", "macro", "other")
        manifest["metrics"]["news_scope_80_percent"] = {
            name: {scope: 5 * values[scope + "_news"] >= 4 * values["samples"] for scope in scopes}
            for name, values in populations.items()
        }
    write_json(candidate / "manifest.json", manifest)
    return {
        "text_version": manifest["text_version"], "manifest_sha256": file_hash(candidate / "manifest.json"),
        "compact_full_index_verified": True, "migration_retained": storage["untransferred_attributed_facts"] == 0,
        "native": {"numerics_choices_and_supervision_identical": audit["m2_encoded_baseline_equal"] and
                   audit["labels_masks_weight_equal"] and audit["all_conditions_keep_native_branches_and_readout"]},
        "news_coverage_minimum_met": manifest["metrics"]["news_target_met"],
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("candidate", "legacy", "migration"):
        parser.add_argument("--" + name, type=Path, required=True)
    parser.add_argument("--coverage", type=Path)
    parser.add_argument("--semantic", type=Path)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    if not args.migration.is_file():
        write_json(args.migration, migration_receipt(args.candidate, args.legacy))
    if args.output:
        if args.coverage is None or args.semantic is None:
            parser.error("Sealing requires verified coverage and a full fixed-fact review")
        result = seal(args.candidate, args.legacy, args.coverage, args.semantic,
                      args.candidate / "training/native_audit.json", args.migration)
        write_json(args.output, result)


if __name__ == "__main__":
    main()
