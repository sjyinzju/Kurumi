"""Reassess the fixed M3 evidence without relying on the retired original downloads."""

from __future__ import annotations

import argparse
import re
from collections import Counter, defaultdict
from pathlib import Path

import duckdb
import pyarrow.parquet as pq
from measure_cn_text_update import novel_in_input
from review_cn_m3_text import comparison_text, docs_for_ids
from review_cn_text_update import as_text

from kurumi.cn_m3_context import CONTEXT_FORMAT
from kurumi.cn_m3_event_fusion import (
    DATED_EVENT_FUSION_SELECTIONS,
    EVENT_DETAIL_COLUMN,
    EVENT_FUSION_SELECTIONS,
    RETAIN_V1_COLUMN,
    SHARED_FINANCIAL_VALUES_COLUMN,
    fuse_sections,
)
from kurumi.cn_m3_semantics import (
    eligible_language,
    event_identity,
    financial_normal_form,
    material_identity,
    numeric_marks,
)
from kurumi.cn_text_corpus import NativeBudget
from kurumi.cn_text_sources import file_hash, write_json
from kurumi.karpo_numeric import KarpoNumericEncoder
from kurumi.numeric_loader import NumericDataset
from kurumi.text_dataset import NumericTextDataset
from kurumi.text_input import (
    compact_evidence_applicable,
    fact_positions,
    material_keys,
    nonduplicate_news_parts,
    render_evidence,
)

_NEWSPAPER_BYLINE = re.compile(
    r"^[\s⊙○●]*(?:本报)?(?:见习记者|实习记者|特约记者|记者)\s*[\u4e00-\u9fff]{2,4}"
    r"(?:\s*(?:见习记者|实习记者|记者)\s*[\u4e00-\u9fff]{2,4}){0,2}"
    r"(?=\s*(?:随着|\d{1,2}月\d{1,2}日|20\d{2}年))"
)


def selected(entry, documents):
    announced = set()
    for mode in ("announcement", "news"):
        for ref, positions in zip(entry[mode + "_refs"], entry[mode + "_parts"], strict=True):
            doc = documents[ref]
            if mode == "news":
                positions = nonduplicate_news_parts(doc, positions, announced)
                if positions is None:
                    continue
            for i in fact_positions(doc, positions):
                if mode == "announcement":
                    announced.add(material_keys(doc)[i])
                yield ref, i, doc, doc["input_parts"][i]


def semantic_present(anchor, text):
    normal = financial_normal_form(anchor)
    if not normal or normal not in financial_normal_form(text):
        return False
    values = numeric_marks(anchor, normalize_precision=True)
    if not values:
        return True
    other = numeric_marks(text, normalize_precision=True)
    return any(other[i:i + len(values)] == values for i in range(len(other) - len(values) + 1))


def support(anchor, texts, rendered=None):
    context = " ".join(texts)
    if anchor in as_text(context if rendered is None else rendered):
        return "literal"
    if comparison_text(anchor) in comparison_text(context):
        return "same_format_normalized"
    if any(semantic_present(anchor, part) for part in texts) or semantic_present(anchor, context):
        return "equivalent_rewrite"
    # The attached article retains its publisher. A reporter's byline carries no
    # financial qualifier. Preserve the entire dated statement that follows it.
    without_byline = _NEWSPAPER_BYLINE.sub("", anchor).strip()
    if without_byline != anchor and (
        comparison_text(without_byline) in comparison_text(context)
        or any(semantic_present(without_byline, part) for part in texts)
    ):
        return "equivalent_byline"
    return None


def best_neighbours(anchor, sources, chosen, maximum=3):
    def shingles(text):
        text = financial_normal_form(text)
        return set(text[i:i + 2] for i in range(len(text) - 1))
    base = shingles(anchor)
    numbers = numeric_marks(anchor, normalize_precision=True)
    candidates = []
    for location, texts in (("selected", chosen), ("catalog", sources)):
        for part in set(texts):
            overlap = len(base & shingles(part)) / max(1, len(base))
            if overlap >= .34:
                contained = set(numbers).issubset(numeric_marks(part, normalize_precision=True))
                candidates.append((location == "selected", contained, overlap, part))
    candidates.sort(reverse=True)
    return [{"selected": selected_, "contains_all_numbers": all_numbers, "overlap": round(share, 3), "text": text[:1000]}
            for selected_, all_numbers, share, text in candidates[:maximum]]


def render_pairs(keys, documents, *, fusion=False, cross_day=False, detail=False, shared_values=False,
                 compact_context=False):
    groups = {"news": {}, "announcement": {}}
    for ref, i in keys:
        groups[documents[ref]["kind"]].setdefault(ref, []).append(i)
    if fusion:
        return fuse_sections(*(
            tuple((documents[ref], sorted(positions)) for ref, positions in groups[mode].items())
            for mode in ("news", "announcement")
        ), cross_day=cross_day, detail=detail, shared_values=shared_values, compact_context=compact_context)
    return {label: tuple(render_evidence(documents[ref], sorted(positions)) for ref, positions in groups[mode].items())
            for label, mode in (("news", "news"), ("announcements", "announcement"))}


def verify_origin(before, after, i):
    if not before or before["evidence_keys"][i] != after["evidence_keys"][i]:
        return None
    old, new = before["input_parts"][i], after["input_parts"][i]
    if financial_normal_form(old) == financial_normal_form(new) and numeric_marks(old) == numeric_marks(new):
        return old
    return None


def verify_reference(previous, current, numeric, tokenizer, reference, output, diagnostics=None):
    import torch

    torch.set_num_threads(1)
    anchor_rows = pq.read_table(reference).to_pylist()
    ids = sorted({a["sample_id"] for a in anchor_rows})
    if len(anchor_rows) != 308 or len(ids) != 198:
        raise ValueError("Fixed M3 audit population changed")
    con = duckdb.connect(config={"threads": "3", "memory_limit": "2GB"})
    base = NumericDataset(numeric)
    loaders = {"before": NumericTextDataset(base, previous), "after": NumericTextDataset(base, current)}
    entries = {k: v._index_rows(ids) for k, v in loaders.items()}
    docs = {k: docs_for_ids(con, loaders[k].directory, entries[k], mode="after") for k in loaders}
    supplements = defaultdict(list)
    paths = str(current / "documents/*/*.parquet")
    urls = sorted({row["source"] for row in anchor_rows})
    original_sources = {}
    for d in con.execute("""
        SELECT * FROM read_parquet(?) WHERE source_url IN (SELECT unnest(?)) AND scope='company'
    """, [str(previous / "documents/*/*.parquet"), urls]).to_arrow_table().to_pylist():
        original_sources[d["doc_version_id"]] = d
    for d in con.execute("""
        SELECT * FROM read_parquet(?) WHERE source_url IN (SELECT unnest(?)) AND scope='company'
    """, [paths, urls]).to_arrow_table().to_pylist():
        supplements[d["source_url"]].append(d)
    if missing := set(docs["before"]) - set(docs["after"]):
        for d in con.execute("""
            SELECT * FROM read_parquet(?) WHERE doc_version_id IN (SELECT unnest(?))
        """, [paths, sorted(missing)]).to_arrow_table().to_pylist():
            docs["after"][d["doc_version_id"]] = d
    con.close()
    budget = NativeBudget(tokenizer)
    encoder = KarpoNumericEncoder.from_checkpoint(tokenizer)
    aggregate = {k: Counter() for k in loaders}
    by_kind = {k: defaultdict(Counter) for k in loaders}
    comparable = Counter()
    chosen_by_sample = {k: defaultdict(lambda: defaultdict(list)) for k in loaders}
    rendered_by_sample = {k: {} for k in loaders}
    fusion_metrics = Counter()
    certified_origins = defaultdict(list)
    semantic_audit = defaultdict(Counter)
    difference = []

    for begin in range(0, len(ids), 16):
        batch = base.load_batch(ids[begin:begin + 16])
        for sid, core, checked in zip(ids[begin:begin + 16], batch.model_input, batch.audit, strict=True):
            stock = core["Xstate"]
            empty = {"news": (), "announcements": ()}

            def native(text):
                return encoder.plan(core | {"Xstate": stock | {"Xtext": text}})[0].length

            base_size = native(empty)
            matches = {}
            for stage, loader in loaders.items():
                entry = entries[stage][sid]
                if (entry["asof_utc"], entry["instrument_id"], entry["issuer_id"]) != (
                    checked["asof_utc"], checked["instrument_id"], checked["issuer_id"]
                ):
                    raise ValueError(f"Text anchor changed at {sid}")
                doc_map = docs[stage]
                rendered = loader.render_text(entry, doc_map, "both")
                rendered_by_sample[stage][sid] = "\n".join((*rendered["news"], *rendered["announcements"]))
                aggregate[stage]["tokens"] += native(rendered) - base_size
                for field, key in (("news", "news"), ("announcement", "announcements")):
                    standalone = loader.render_text(entry, doc_map, field)
                    by_kind[stage][field]["native_tokens"] += native(standalone) - base_size
                matches[stage] = []
                seen = set()
                per_kind = defaultdict(set)
                selected_parts = list(selected(entry, doc_map))
                if stage == "after" and loader.manifest["config"].get("selection") in EVENT_FUSION_SELECTIONS:
                    plain = render_pairs(((ref, i) for ref, i, _, _ in selected_parts), doc_map)
                    plain_cost = native(plain)
                    fusion_metrics["same_refs_plain_native_tokens"] += plain_cost - base_size
                    fusion_metrics["same_refs_fused_native_tokens"] += native(rendered) - base_size
                    separate = sum(map(len, plain.values()))
                    grouped = sum(map(len, rendered.values()))
                    fusion_metrics["documents_coalesced"] += max(0, separate - grouped)
                    fusion_metrics["samples_with_coalesced_documents"] += separate > grouped
                    source_values = {value for _, _, _, phrase in selected_parts
                                     for value in numeric_marks(phrase, normalize_precision=True)}
                    rendered_values = set(numeric_marks(rendered_by_sample[stage][sid], normalize_precision=True))
                    fusion_metrics["samples_with_missing_numeric_values"] += not source_values <= rendered_values
                for ref, i, d, phrase in selected_parts:
                    mode = d["kind"]
                    if d["issuer_id"] == checked["issuer_id"]:
                        chosen_by_sample[stage][sid][mode].append(phrase)
                        if stage == "after" and (old := verify_origin(
                            docs["before"].get(ref) or original_sources.get(ref), d, i
                        )):
                            certified_origins[sid].append(old)
                    if not eligible_language(d, phrase):
                        aggregate[stage]["nonusable_tokens"] += budget.count(phrase)
                        by_kind[stage][mode]["nonusable_facts"] += 1
                        continue
                    key = material_identity(d, phrase, d["evidence_keys"][i])
                    if key in seen:
                        aggregate[stage]["duplicated_facts"] += 1
                        continue
                    seen.add(key)
                    family = event_identity(d, phrase)
                    per_kind[mode].add(family)
                    matches[stage].append((ref, i))
                    by_kind[stage][mode]["independent_facts"] += 1
                    if (d["issuer_id"] == checked["issuer_id"]
                            and novel_in_input(phrase, d, stock["Xstock"]["fundamentals"])
                            or mode == "news" and d["issuer_id"] is None):
                        aggregate[stage]["structured_novelty_candidates"] += 1
                        by_kind[stage][mode]["structured_novelty_candidates"] += 1
                aggregate[stage]["unique_facts"] += len(seen)
                for mode, events in per_kind.items():
                    by_kind[stage][mode]["independent_events"] += len(events)
                aggregate[stage]["independent_events"] += len(set().union(*per_kind.values()))
            keys = set(matches["after"]).intersection(matches["before"])
            comparable["matched_facts"] += len(keys)
            for stage, selected_parts in matches.items():
                selection = loaders[stage].manifest["config"].get("selection")
                rerendered = render_pairs((pair for pair in selected_parts if pair in keys), docs[stage],
                                          fusion=selection in EVENT_FUSION_SELECTIONS,
                                          cross_day=selection in DATED_EVENT_FUSION_SELECTIONS
                                          and not entries[stage][sid].get(RETAIN_V1_COLUMN),
                                          detail=bool(entries[stage][sid].get(EVENT_DETAIL_COLUMN)),
                                          shared_values=bool(entries[stage][sid].get(SHARED_FINANCIAL_VALUES_COLUMN)),
                                          compact_context=loaders[stage].manifest["config"].get("context_format")
                                          == CONTEXT_FORMAT)
                comparable["native_matched_fact_tokens_" + stage] += native(rerendered) - base_size
            comparable["replayed_baseline_facts"] += len(matches["before"])
            for stage in loaders:
                selection = loaders[stage].manifest["config"].get("selection")
                rerendered = render_pairs(matches["before"], docs[stage],
                                          fusion=selection in EVENT_FUSION_SELECTIONS,
                                          cross_day=selection in DATED_EVENT_FUSION_SELECTIONS
                                          and not entries[stage][sid].get(RETAIN_V1_COLUMN),
                                          detail=bool(entries[stage][sid].get(EVENT_DETAIL_COLUMN)),
                                          shared_values=bool(entries[stage][sid].get(SHARED_FINANCIAL_VALUES_COLUMN)),
                                          compact_context=loaders[stage].manifest["config"].get("context_format")
                                          == CONTEXT_FORMAT)
                comparable["native_replayed_fact_tokens_" + stage] += native(rerendered) - base_size

    for a in anchor_rows:
        sid, kind, anchor = (a[k] for k in ("sample_id", "kind", "text"))
        licensed = entries["after"][sid]
        available = [d for d in supplements[a["source"]]
                     if d["issuer_id"] == licensed["issuer_id"] and d["available_at"] <= licensed["asof_utc"]]
        suitable = [part for d in available if compact_evidence_applicable(d, licensed)
                    for i, part in enumerate(d["input_parts"])
                    if d.get("usable_facts", [True] * len(d["input_parts"]))[i]]
        suitable_original = [old for d in available if compact_evidence_applicable(d, licensed)
                             for i, allowed in enumerate(d.get("usable_facts", [True] * len(d["input_parts"])))
                             if allowed and (old := verify_origin(original_sources.get(d["doc_version_id"]), d, i))]
        shared = [phrase for d in available for phrase in d["input_parts"]]
        for stage in loaders:
            chosen = chosen_by_sample[stage][sid]
            seen = chosen["announcement"] + chosen["news"]
            result = support(anchor, seen, rendered_by_sample[stage][sid])
            if not result and stage == "after" and support(anchor, certified_origins[sid]):
                result = "equivalent_verified_origin"
            semantic_audit[stage]["total"] += 1
            group = semantic_audit[stage + "." + kind]
            group["total"] += 1
            if result:
                semantic_audit[stage][result] += 1
                group[result] += 1
            elif stage == "after":
                reason = ("eligible_not_selected" if support(anchor, suitable) or support(anchor, suitable_original) else
                          "shared_but_outdated_or_scope" if support(anchor, shared) else "not_found_in_catalog")
                semantic_audit[stage][reason] += 1
                group[reason] += 1
                if diagnostics:
                    difference.append({
                        "sample_id": sid, "kind": kind, "source": a["source"], "fingerprint": a["fingerprint"],
                        "anchor": anchor, "reason": reason, "nearby": best_neighbours(anchor, suitable, seen),
                    })
    for bucket in semantic_audit.values():
        bucket["prior_matching_method"] = bucket["literal"] + bucket["same_format_normalized"]
        bucket["semantic_lower_bound"] = (bucket["prior_matching_method"] + bucket["equivalent_rewrite"]
                                          + bucket["equivalent_verified_origin"] + bucket["equivalent_byline"])
    result = dict(fixed_pairs=200, fixed_full_pairs=200, fixed_unique_samples=len(ids),
                  manifest_sha256=file_hash(current / "manifest.json"), basis_sha256=file_hash(reference),
                  samples_preserve_structured_inputs=True, literal_and_supported_lower_bound=dict(semantic_audit),
                  actual_input_density=aggregate, by_modality=by_kind, same_fact_native_comparison=comparable,
                  event_fusion=fusion_metrics)
    write_json(output, result)
    if diagnostics:
        write_json(diagnostics, difference)
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("previous", "current", "numeric", "tokenizer", "reference", "output"):
        parser.add_argument("--" + name, type=Path, required=True)
    parser.add_argument("--diagnostics", type=Path)
    args = parser.parse_args()
    verify_reference(args.previous, args.current, args.numeric, args.tokenizer, args.reference,
                     args.output, args.diagnostics)


if __name__ == "__main__":
    main()
