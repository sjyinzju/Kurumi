"""Allocate verified event evidence inside the frozen native input budget."""

from __future__ import annotations

import argparse
from collections import Counter, defaultdict
from itertools import zip_longest
from pathlib import Path

import duckdb
import pyarrow as pa
import pyarrow.parquet as pq

from compact_training_context import compact_section
from prepare_cn_m3_view import ORIGINAL_CAP, OVERLAY, SEGMENTS, section_or_empty
from kurumi.cn_m3_text_index import ENHANCED_JOINT_CAP
from kurumi.cn_text_corpus import NativeBudget
from kurumi.cn_text_sources import file_hash, read_json, write_json
from kurumi.text_dataset import NumericTextDataset
from kurumi.text_input import BUDGET, compact_evidence_applicable, material_keys, nonduplicate_news_parts


MODES = ("news", "announcements", "joint_news", "joint_announcements")
PRIORITY = {"company": 0, "industry": 1, "other": 2}
OTHER_PROVIDERS = (
    "FRASER-BLS-original-releases", "US-BLS-original-release", "Bank-of-Japan-original-policy",
    "EIA-WPSR-archived-original", "OPEC-MOMR-archived-original", "Eurostat-PEEI-GDP-vintages",
    "Eurostat-PEEI-industrial-vintages",
)


def read_by_id(path, columns=None):
    return {r["sample_id"]: r for batch in pq.ParquetFile(path).iter_batches(batch_size=2048, columns=columns)
            for r in batch.to_pylist()}


def indexed(directory, path, intake):
    stages = [str(intake.parent / item["path"])
              for group in read_json(intake)["issued_source_candidates"].values() for item in group["index"]]
    with duckdb.connect(config={"threads": 2, "memory_limit": "1100MB", "preserve_insertion_order": False,
                                "temp_directory": str(path / ".sql-scratch")}) as con:
        con.read_parquet(str(directory / "sample_text_index/month=*/part.parquet")).create_view("samples")
        con.read_parquet(str(directory / "documents/year=*/part.parquet")).create_view("library")
        con.read_parquet(stages).project("doc_version_id").create_view("collected")
        con.execute("""
            CREATE TEMP TABLE fresh AS
            SELECT doc_version_id,issuer_id,instrument_id,scope,topic,provider,version_group,published_local_day,
                   available_at,lifetime_days,targets,list_min(fact_tokens) AS minimum_cost,
                   list_max(fact_scores) AS score
              FROM library d
             WHERE kind='news' AND list_contains(usable_facts,true)
               AND (scope IN ('company','industry','other') AND EXISTS (
                    SELECT 1 FROM collected s WHERE s.doc_version_id=d.doc_version_id)
                  OR scope='other' AND provider IN (SELECT unnest(?)))
        """, [list(OTHER_PROVIDERS)])
        options = con.sql("""
            WITH related AS (
                SELECT i.sample_id,f.* FROM samples i JOIN fresh f USING(issuer_id,instrument_id)
                  WHERE f.scope='company' AND (i.combined_news_scope_bits & 1)=0
                UNION ALL
                SELECT i.sample_id,f.* FROM samples i JOIN fresh f
                  ON (list_contains(f.targets,i.industry_key) OR list_contains(f.targets,i.observed_industry_key))
                  WHERE f.scope='industry' AND (i.combined_news_scope_bits & 2)=0
                UNION ALL
                SELECT i.sample_id,f.* FROM samples i JOIN fresh f
                  ON date_diff('day',f.published_local_day,i.local_trade_date) BETWEEN 0 AND f.lifetime_days-1
                  WHERE f.scope='other' AND list_contains(f.targets,'CN') AND (i.combined_news_scope_bits & 16)=0
            ), best AS (
                SELECT o.sample_id,o.doc_version_id,o.scope,o.provider,o.score,o.minimum_cost
                  FROM related o JOIN samples i USING(sample_id)
                 WHERE o.available_at<=i.asof_utc
                   AND date_diff('day',o.published_local_day,i.local_trade_date) BETWEEN 0 AND o.lifetime_days-1
                   AND NOT list_contains(i.news_refs,o.doc_version_id)
                 QUALIFY row_number() OVER (
                     PARTITION BY o.sample_id,o.scope,o.provider
                     ORDER BY o.score DESC,o.minimum_cost,o.available_at DESC,o.doc_version_id
                 )=1
            )
            SELECT *
            FROM best
            QUALIFY row_number() OVER (PARTITION BY sample_id,scope
                ORDER BY score DESC,minimum_cost,provider,doc_version_id)<=5
        """).fetchall()
        rows = {row["sample_id"]: row for batch in con.sql("SELECT * FROM samples").to_arrow_reader(2048)
                for row in batch.to_pylist()}
    return rows, options


def joint_text(row):
    parts = [row[k] for k in MODES[2:] if row[k]]
    return ("\n\n" + "\n\n".join(parts)) if parts else ""


def load_originals(catalog, ids):
    with duckdb.connect(config={"threads": 2, "memory_limit": "900MB", "preserve_insertion_order": False}) as con:
        con.register("required_ids", pa.table({"doc_version_id": sorted(ids)}))
        con.read_parquet(str(catalog / "documents/year=*/part.parquet")).create_view("library")
        reader = con.sql("SELECT d.* FROM library d SEMI JOIN required_ids USING(doc_version_id)").to_arrow_reader(1024)
        found = {row["doc_version_id"]: row for group in reader for row in group.to_pylist()}
    if found.keys() != ids:
        raise ValueError("One of the candidate document versions is missing")
    return found


def rendered(dataset, index, docs):
    gn = dataset.render_text(index, docs, "news")["news"]
    ga = dataset.render_text(index, docs, "announcement")["announcements"]
    combined = dataset.render_text(index, docs, "both")
    raw = [section_or_empty("news", gn), section_or_empty("announcement", ga),
           section_or_empty("news", combined["news"]), section_or_empty("announcement", combined["announcements"])]
    return {"sample_id": index["sample_id"]} | {key: compact_section(value) for key, value in zip(MODES, raw, strict=True)}


def active_context(row, target, positions):
    kind = "announcement" if target["kind"] == "announcement" else "news"
    refs, parts = kind + "_refs", kind + "_parts"
    staged = dict(zip(row[refs], row[parts], strict=True))
    key = target["doc_version_id"]
    staged[key] = sorted(set(staged.get(key, [])).union(positions))
    return row | {refs: list(staged), parts: list(staged.values())}


def evidence(row, docs):
    a = [(docs[r], p) for r, p in zip(row["announcement_refs"], row["announcement_parts"], strict=True)]
    k = {material_keys(d)[i] for d, positions in a for i in positions}
    n = [(docs[r], kept) for r, p in zip(row["news_refs"], row["news_parts"], strict=True)
         if (kept := nonduplicate_news_parts(docs[r], p, k)) is not None]
    return n, a


def evidence_keysets(row, docs):
    news, announcements = evidence(row, docs)
    refs = []
    keys = set()
    for d, positions in (*news, *announcements):
        selected = list(positions)
        if not selected:
            continue
        refs.append((d, selected))
        for p in selected:
            keys.add(d["evidence_keys"][p])
            keys.add(d["semantic_keys"][p])
    return refs, keys


def in_view(rows, sid):
    sample = rows[sid]
    if sample["split"] not in {"train", "validation"}:
        raise ValueError(f"Unexpected supervised split {sample['split']}")
    return sample["split"]


def allocate(numeric, catalog, rendered_view, baseline, intake, recovered, tokenizer, output):
    output.mkdir(exist_ok=False)
    dataset = NumericTextDataset(numeric, catalog, document_cache=0)
    native = NativeBudget(tokenizer)
    rows, options = indexed(catalog, output, intake)
    recovered_items = read_json(recovered)["records"]
    recovered_refs = {r["doc_version_id"] for r in recovered_items}
    retained = {ref for row in rows.values() for key in ("news_refs", "announcement_refs") for ref in row[key]}
    docs = load_originals(catalog, retained | {o[1] for o in options} | recovered_refs)
    if not set(docs).issuperset(retained | recovered_refs):
        raise ValueError("The linked evidence library does not contain every selected original")
    old = read_by_id(baseline / "training/native_token_counts.parquet", columns=["sample_id", "G0", "GNA"])
    if set(old) != rows.keys() or len(rows) != sum(n for _, _, n in SEGMENTS):
        raise ValueError("The frozen original IDs changed")
    overlays, costs = {}, {}
    used, cap, formatting = Counter(), Counter(), Counter()
    for phase, _, n in SEGMENTS:
        source = read_by_id(rendered_view / (phase + "_text.parquet"))
        if len(source) != n:
            raise ValueError("The saved text overlays were incomplete")
        for sid in source:
            if in_view(rows, sid) != phase:
                raise ValueError("An original changed supervised split")
            cap[phase] += old[sid]["GNA"] - old[sid]["G0"]
        candidate = [r | {k: compact_section(r[k]) for k in MODES} for r in source.values()]
        previous = native.counts([joint_text(r) for r in source.values()])
        tightened = native.counts([joint_text(r) for r in candidate])
        for record, prior, size in zip(candidate, previous, tightened, strict=True):
            sid = record["sample_id"]
            if size > prior:
                record, size = source[sid], prior
            if old[sid]["G0"] + size > min(ORIGINAL_CAP, old[sid]["GNA"] + 96):
                raise ValueError(f"The starting selection exceeds the permitted size at {sid}")
            formatting[phase] += prior - size
            overlays[sid], costs[sid] = record, size
            used[phase] += size
    if any(used[phase] > cap[phase] for phase in cap):
        raise ValueError(f"Starting selections exceed the comparable release capacity: {used} vs {cap}")
    per_scope = Counter()
    admitted_ref = Counter()
    supplement_pairs = set()
    errors = Counter()

    def admit(sid, doc, positions, payment=False):
        index = rows[sid]
        phase = in_view(rows, sid)
        if not compact_evidence_applicable(doc, index) or not all(doc["usable_facts"][p] for p in positions):
            raise ValueError(f"Unavailable material was proposed for {sid}")
        current, known = evidence_keysets(index, docs)
        identity = doc["doc_version_id"]
        matching = [d for d, _ in current if d["doc_version_id"] != identity and (
            d["version_group"] == doc["version_group"] or d["source_url"] == doc["source_url"]
        ) and d["kind"] == doc["kind"] and d["scope"] == doc["scope"]]
        if matching:
            return False
        remaining = [p for p in positions if doc["evidence_keys"][p] not in known and doc["semantic_keys"][p] not in known]
        if not remaining or min(doc["fact_tokens"][i] for i in remaining) + 8 > cap[phase] - used[phase] + 55:
            return False
        trial = active_context(index, doc, remaining)
        proposal = rendered(dataset, trial, docs)
        if joint_text(proposal) == joint_text(overlays[sid]):
            return False
        joint, gn, ga, jn, ja = native.counts([joint_text(proposal), *(proposal[k] for k in MODES)])
        if (joint > ENHANCED_JOINT_CAP or max(gn, ga, jn, ja) > BUDGET
                or joint + old[sid]["G0"] > min(ORIGINAL_CAP, old[sid]["GNA"] + 96)
                or used[phase] + joint - costs[sid] > cap[phase]):
            errors["budget"] += 1
            return False
        n, a = evidence(trial, docs)
        chosen = next((selected for d, selected in (*n, *a) if d["doc_version_id"] == identity), [])
        if not set(remaining).issubset(chosen):
            return False
        used[phase] += joint - costs[sid]
        costs[sid] = joint
        overlays[sid] = proposal
        rows[sid] = trial
        scope = "recovered_contract" if payment else doc["scope"]
        per_scope[phase, scope] += 1
        admitted_ref[phase, doc["provider"]] += 1
        supplement_pairs.update((sid, identity, p) for p in remaining)
        return True

    # Restore the verified economic terms under their own original announcement.
    by_issuer = defaultdict(list)
    for sid, row in rows.items():
        by_issuer[row["issuer_id"]].append(sid)
    for packet in recovered_items:
        document = docs[packet["doc_version_id"]]
        for sid in by_issuer[document["issuer_id"]]:
            if compact_evidence_applicable(document, rows[sid]):
                admit(sid, document, packet["positions"], payment=True)

    # Prefer verified issuer and sector evidence, then diversify the external events.
    options.sort(key=lambda r: (PRIORITY[r[2]], -r[4] / max(24, r[5] + 14), r[0], r[3], r[1]))
    priority_options, external_by_provider = [], defaultdict(list)
    for option in options:
        if option[2] == "other":
            external_by_provider[option[3]].append(option)
        else:
            priority_options.append(option)
    ordered_external = (item for round_ in zip_longest(*external_by_provider.values()) for item in round_ if item)
    filled, tried = set(), Counter()
    for sid, ref, scope, provider, score, cost in (*priority_options, *ordered_external):
        marker = (sid, scope)
        if marker in filled or tried[marker] >= 3:
            continue
        tried[marker] += 1
        document = docs[ref]
        positions = sorted((j for j, ok in enumerate(document["usable_facts"]) if ok),
                           key=lambda j: (-document["fact_scores"][j], document["fact_tokens"][j], j))
        # A concise original issue can add two independent measurements with one dated source heading.
        whole = positions[:2] if scope in {"industry", "other"} else positions[:1]
        if admit(sid, document, whole) or len(whole) == 2 and admit(sid, document, whole[:1]):
            filled.add(marker)

    files = {}
    phase_metrics = {}
    source_use = Counter()
    role_counts = Counter()
    restored_positions = {x["doc_version_id"]: set(x["positions"]) for x in recovered_items}
    all_selected = set()
    selected_rows = []
    for phase, _, n in SEGMENTS:
        ids = pq.read_table(rendered_view / (phase + ".parquet"), columns=["sample_id"])["sample_id"].to_pylist()
        name = phase + ".parquet"
        (output / name).hardlink_to(rendered_view / name)
        files[name] = file_hash(output / name)
        name = phase + "_text.parquet"
        pq.write_table(pa.Table.from_pylist([overlays[sid] for sid in ids], schema=OVERLAY),
                       output / name, compression="zstd", compression_level=8)
        files[name] = file_hash(output / name)
        counts = Counter()
        for sid in ids:
            index = rows[sid]
            news, announcements = evidence(index, docs)
            found = {d["scope"] for d, pos in news if pos}
            for k in found:
                counts[k] += 1
            counts["any_news"] += bool(found)
            counts["announcement"] += bool(announcements)
            counts["combined"] += bool(found or announcements)
            seen = set()
            typed_events = set()
            for d, positions in (*news, *announcements):
                identity = d["doc_version_id"]
                if not compact_evidence_applicable(d, index) or not all(d["usable_facts"][p] for p in positions):
                    raise ValueError(f"Final selected evidence violates the available original at {sid}")
                for p in positions:
                    all_selected.add((identity,p))
                    key = d["semantic_keys"][p]
                    if key not in seen:
                        counts["distinct_fact_occurrences"] += 1
                        source_use[phase,d["provider"]] += 1
                        seen.add(key)
                    typed_events.add(d["event_keys"][p])
                    if identity in restored_positions and p in restored_positions[identity]:
                        role_counts[phase,identity] += 1
            counts["event_occurrences"] += len(typed_events)
            selected_rows.append({
                "sample_id": sid, "asof_utc": index["asof_utc"], "split": phase,
                "news_sources": [{"doc": d["doc_version_id"], "parts": list(p)} for d,p in news],
                "announcement_sources": [{"doc": d["doc_version_id"], "parts": list(p)} for d,p in announcements],
            })
        phase_metrics[phase] = {"rows": n, **dict(counts), "preserved_native_view_capacity": cap[phase],
                                "final_joined_text_tokens": used[phase], "formatting_tokens_saved": formatting[phase]}
    selection = output / "sample_evidence.parquet"
    pq.write_table(pa.Table.from_pylist(selected_rows), selection, compression="zstd")
    facts = []
    for ref, pos in sorted(all_selected):
        d = docs[ref]
        facts.append({k:d[k] for k in ("doc_version_id","kind","scope","provider","title","source_url",
                                      "published_local_day","available_at","time_precision","issuer_id","instrument_id",
                                      "targets","version_group")} | {"position":pos,"evidence_key":d["evidence_keys"][pos],
        "fact":d["input_parts"][pos]})
    pq.write_table(pa.Table.from_pylist(facts), output / "source_facts.parquet", compression="zstd")
    files[selection.name] = file_hash(selection)
    files["source_facts.parquet"] = file_hash(output / "source_facts.parquet")
    payload = {
        "kind": "frozen-m2-samples-with-m3-evidence",
        "originals": 63_000, "text_index_manifest_sha256": file_hash(catalog / "manifest.json"),
        "prior_manifest_sha256": file_hash(baseline / "manifest.json"),
        "source_intake_sha256": file_hash(intake), "original_contracts_sha256": file_hash(recovered),
        "cohort_metrics": phase_metrics, "files": files, "registered_source_facts": len(facts),
        "sources_used": len({k[0] for k in all_selected}), "source_overlaps_checked": True,
        "restored_contract_samples": [{"split":a,"doc_version_id":b,"samples":v} for (a,b),v in sorted(role_counts.items())],
        "added_scope_samples": [{"split":a,"scope":b,"samples":v} for (a,b),v in sorted(per_scope.items())],
        "provider_facts": [{"split":a,"provider":b,"fact_occurrences":v} for (a,b),v in sorted(source_use.items())],
        "admitted_event_sources": [{"split":a,"provider":b,"records":v} for (a,b),v in sorted(admitted_ref.items())],
        "new_source_options": len(options),"rejected_by_real_text_limits": errors["budget"],
        "distinct_supplemental_fact_occurrences": len(supplement_pairs),
    }
    write_json(output / "payload.json", payload)
    digest = file_hash(output / "payload.json")
    marker = read_json(rendered_view / "frozen.json") | {
        "text_release": "cn-m3-train60-" + digest[:16], "text_manifest_sha256": digest,
        "source_replay_manifest_sha256": file_hash(catalog / "manifest.json"),
    }
    write_json(output / "frozen.json", marker)
    print({"prepared":marker["text_release"],"metrics":phase_metrics,"joined":dict(per_scope),
           "contract_samples":sum(role_counts.values()),"budget_rejections":errors["budget"]},flush=True)


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    for name in ("numeric","catalog","rendered-view","baseline","intake","recovered","tokenizer","output"):
        p.add_argument("--" + name, type=Path, required=True)
    allocate(**vars(p.parse_args()))
