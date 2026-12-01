"""Compare the M3 output to the unchanged fixed financial evidence and V9 native rendering."""

from __future__ import annotations

import argparse
import re
from collections import Counter, defaultdict
from pathlib import Path

import duckdb
import pyarrow as pa
import pyarrow.parquet as pq

from kurumi.cn_m3_qualify import industry_dictionary
from kurumi.cn_m3_facts import compact_fact
from kurumi.cn_news_relevance import fact_relation
from kurumi.cn_text_corpus import NativeBudget
from kurumi.cn_text_facts import fact_key, normal_literal
from kurumi.cn_text_sources import file_hash, read_json, write_json
from kurumi.cn_text_store import TextStore
from kurumi.karpo_numeric import KarpoNumericEncoder
from kurumi.numeric_loader import NumericDataset
from kurumi.text_dataset import NumericTextDataset
from kurumi.text_input import fact_positions, nonduplicate_news_parts
from measure_cn_text_update import novel_in_input
from review_cn_text_update import as_text, corpus_rows, restore_anchors


def comparison_text(text):
    # Interpret adjacent table punctuation consistently. Keep every signed amount, date and qualifier.
    return re.sub(r"(?<!\d)[，、,：:；;。！？“”‘’\"'（()）]|[，、,：:；;。！？“”‘’\"'（()）](?!\d)", "", as_text(text))


def owned_blocks(loader, entry, docs, issuer):
    combined = loader.render_text(entry, docs, "both")
    keys = ("evidence_issuer_id", "issuer_id")
    owned = defaultdict(list)
    announcement_keys = set()
    for kind in ("announcement", "news"):
        refs = entry[kind + "_refs"]
        for ref, parts in zip(refs, entry[kind + "_parts"], strict=True):
            doc = docs[ref]
            if doc.get(keys[loader._compact]) != issuer or not doc["evidence_keys"]:
                continue
            if kind == "news":
                parts = nonduplicate_news_parts(doc, parts, announcement_keys)
            if parts is None:
                continue
            spans = list(fact_positions(doc, parts))
            if kind == "announcement":
                announcement_keys.update(doc["evidence_keys"][i] for i in spans)
            owned[kind].extend(doc["input_parts"][i] for i in spans)
    return owned, combined


def census_parts(entry, docs, combined, issuer, fundamentals, industries, budget):
    keys = Counter()
    novel = set()
    same = {}
    excluded_tokens = raw_parts = 0
    for kind in ("announcement", "news"):
        blocks = combined["announcements" if kind == "announcement" else kind]
        text = "\n".join(blocks)
        for ref, mask in zip(entry[kind + "_refs"], entry[kind + "_parts"], strict=True):
            d = docs[ref]
            owner = d.get("issuer_id") or d.get("evidence_issuer_id")
            if d.get("evidence_keys"):
                pairs = [(d["input_parts"][pos], d["evidence_keys"][pos]) for pos in fact_positions(d, mask)]
            else:
                paragraphs = [s for p in (d["input_text"] or "").splitlines()[2:]
                              for s in re.findall(r"[^。！？]+[。！？]*", p) if s]
                pairs = []
                for t in paragraphs:
                    if rel := fact_relation(d["title"], t, d["provider"], industries, d["published_local_day"]):
                        pairs.append((t, fact_key(rel[0] + "|" + rel[1], None, t)))
                    elif t in text:
                        excluded_tokens += budget.count(t)
            for part, key in pairs:
                if part not in text:
                    continue
                raw_parts += 1
                if not compact_fact(part):
                    excluded_tokens += budget.count(part)
                    continue
                keys[key] += 1
                heading = d.get("input_heading") or "\n".join((d["input_text"] or "").splitlines()[:2])
                same[key] = (part, heading, kind, ref)
                if (owner == issuer and novel_in_input(part, d, fundamentals)) or (kind == "news" and owner is None):
                    novel.add(key)
    retained = []
    for key, value in sorted(same.items(), key=lambda x: -len(x[1][0])):
        normalized = normal_literal(value[0])
        if any(len(normalized) >= 18 and normalized in old for old in retained):
            continue
        retained.append(normalized)
    duplicates = sum(keys.values()) - len(retained)
    return dict(unique_facts=len(retained), novel_candidates=len(novel), duplicates=duplicates,
                inspected_facts=raw_parts, excluded_tokens=excluded_tokens), same


def from_common_facts(keys, pieces):
    blocks = {"announcement": {}, "news": {}}
    for key, (text, heading, kind, ref) in pieces.items():
        if key in keys:
            blocks[kind].setdefault(ref, [heading]).append(text)
    return {"news": tuple("\n".join(parts) for parts in blocks["news"].values()),
            "announcements": tuple("\n".join(parts) for parts in blocks["announcement"].values())}


def docs_for_ids(con, text, entries, *, mode):
    refs = {doc for e in entries.values() for key in ("news_refs", "announcement_refs") for doc in e[key]}
    if not refs:
        return {}
    if mode == "before":
        return {d["doc_version_id"]: d for d in corpus_rows(con, text, original_ids=refs)}
    return {d["doc_version_id"]: d for d in con.execute("""
        SELECT * FROM read_parquet(?) WHERE doc_version_id IN (SELECT unnest(?))
    """, [str(text / "documents/*/*.parquet"), sorted(refs)]).to_arrow_table().to_pylist()}


def review(numeric, previous, current, checkpoint, fixed, scratch, pilot, reference_output=None):
    import torch

    torch.set_num_threads(1)
    con = duckdb.connect(config={"threads": "3", "memory_limit": "2GB", "temp_directory": str(scratch)})
    fixed_data = read_json(fixed)["fixed_basis"]
    all_pairs = fixed_data["pairs"]
    months = {d.name.split("=")[-1] for d in (current / "sample_text_index").glob("month=*")}
    pairs = [p for p in all_pairs if p["sample_id"].split("|")[-1][:7] in months]
    if not pairs or not pilot and len(pairs) != len(all_pairs):
        raise ValueError("Frozen evidence pairs are missing from the new release")
    sources = {p["original_sha256"] for p in pairs}
    originals = {d["raw_hash"]: d for d in corpus_rows(con, previous, hashes=sources)}
    old_meta = read_json(previous / "manifest.json")
    store = TextStore(previous / old_meta["body_store"])
    body_lru = {}
    ids = tuple(sorted({p["sample_id"] for p in pairs}))
    mid = NumericDataset(numeric)
    left = NumericTextDataset(mid, previous)
    right = NumericTextDataset(mid, current)
    before = left._index_rows(ids)
    after = right._index_rows(ids)
    old_docs, new_docs = docs_for_ids(con, previous, before, mode="before"), docs_for_ids(con, current, after, mode="after")
    shared_library = defaultdict(list)
    for doc in con.execute("""
        SELECT source_url,kind,issuer_id,available_at,input_parts FROM read_parquet(?)
        WHERE source_url IN (SELECT unnest(?)) AND scope='company'
    """, [str(current / "documents/*/*.parquet"), [d["source_url"] for d in originals.values()]]) \
            .to_arrow_table().to_pylist():
        shared_library[doc["source_url"]].append(doc)
    budget = NativeBudget(checkpoint)
    encoder = KarpoNumericEncoder.from_checkpoint(checkpoint)
    industries = industry_dictionary(numeric)
    contexts = {}
    density = {"before": Counter(), "after": Counter()}
    common = Counter()
    for start in range(0, len(ids), 16):
        batch_ids = ids[start:start + 16]
        batch = mid.load_batch(batch_ids)
        for sid, base, row in zip(batch_ids, batch.model_input, batch.audit, strict=True):
            issuer = row["issuer_id"]
            fundamentals = base["Xstate"]["Xstock"]["fundamentals"]
            sizes = {}
            state = base["Xstate"]
            empty = base | {"Xstate": state | {"Xtext": {"news": (), "announcements": ()}}}
            base_len = encoder.plan(empty)[0].length
            facts = {}
            for name, loader, index, docs in (
                ("before", left, before, old_docs), ("after", right, after, new_docs)
            ):
                entry = index[sid]
                if (entry["asof_utc"], entry["issuer_id"], entry["instrument_id"]) != (
                    row["asof_utc"], issuer, row["instrument_id"]
                ):
                    raise ValueError(f"Unchanged structured state check failed at {sid}")
                owned, combined = owned_blocks(loader, entry, docs, issuer)
                attached = base | {"Xstate": state | {"Xtext": combined}}
                weight = encoder.plan(attached)[0].length - base_len
                stage_counts, pieces = census_parts(entry, docs, combined, issuer, fundamentals, industries, budget)
                density[name].update(tokens=weight, **stage_counts)
                sizes[name] = (owned, "\n".join((*combined["news"], *combined["announcements"])))
                facts[name] = pieces
            shared = facts["before"].keys() & facts["after"].keys()
            common.update(matched_facts=len(shared),
                          part_tokens_before=sum(budget.count(facts["before"][k][0]) for k in shared),
                          part_tokens_after=sum(budget.count(facts["after"][k][0]) for k in shared))
            if shared:
                for label in ("before", "after"):
                    same_facts = from_common_facts(shared, facts[label])
                    same_model = base | {"Xstate": state | {"Xtext": same_facts}}
                    common[f"native_matched_fact_tokens_{label}"] += encoder.plan(same_model)[0].length - base_len
            contexts[sid] = sizes, row["asof_utc"]
    coverage = defaultdict(Counter)
    deltas = []
    reference = []
    for pair in pairs:
        sid, raw, kind = pair["sample_id"], pair["original_sha256"], pair["modality"]
        doc = originals[raw]
        body = body_lru.get(raw)
        if body is None:
            body = body_lru[raw] = store.read(doc["body_hash"])
        anchors = restore_anchors(body, pair["anchors"])
        stages, cutoff = contexts[sid]
        row = {"sample_id": sid, "source": doc["source_url"], "kind": kind, "asof": cutoff.isoformat()}
        if reference_output is not None:
            reference.extend((row | {"fingerprint": key["sha256"], "text": anchor})
                             for key, anchor in zip(pair["anchors"], anchors, strict=True))
        catalog = comparison_text(" ".join(
            part for source in shared_library.get(doc["source_url"], ())
            if source["issuer_id"] == before[sid]["issuer_id"] and source["available_at"] <= cutoff
            for part in source["input_parts"]
        ))
        coverage["shared_catalog"].update(total=len(anchors),
                                          semantic_lower_bound=sum(comparison_text(a) in catalog for a in anchors))
        flags = {}
        for label, (pieces, rendered) in stages.items():
            literal = as_text(rendered)
            same_content = comparison_text(" ".join(pieces["announcement"] + pieces["news"]))
            exact = [a in literal for a in anchors]
            semantic_lower_bound = [comparison_text(a) in same_content for a in anchors]
            flags[label] = exact, semantic_lower_bound
            coverage[label].update(total=len(anchors), literal=sum(exact),
                                   semantic_lower_bound=sum(semantic_lower_bound))
            coverage[label + "." + kind].update(total=len(anchors), literal=sum(exact),
                                                semantic_lower_bound=sum(semantic_lower_bound))
        messages = []
        for i, anchor in enumerate(anchors):
            if flags["before"][0][i] == flags["after"][0][i] and flags["before"][1][i] == flags["after"][1][i]:
                continue
            messages.append(dict(index=i, before_literal=flags["before"][0][i], after_literal=flags["after"][0][i],
                                 before_supported=flags["before"][1][i], after_supported=flags["after"][1][i]))
        if messages:
            deltas.append(row | {"changes": messages})
    con.close()
    if reference_output is not None:
        pq.write_table(pa.Table.from_pylist(reference), reference_output, compression="zstd")
    return {"fixed_pairs": len(pairs), "fixed_full_pairs": len(all_pairs), "fixed_unique_samples": len(ids),
            "text_version": read_json(current / "manifest.json")["text_version"],
            "manifest_sha256": file_hash(current / "manifest.json"),
            "basis_sha256": file_hash(fixed), "samples_preserve_structured_inputs": True,
            "literal_and_supported_lower_bound": dict(coverage), "actual_input_density": density,
            "same_fact_native_comparison": common, "changes": deltas}


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    for name in ("numeric", "previous", "current", "tokenizer", "fixed", "scratch", "output"):
        cli.add_argument("--" + name, type=Path, required=True)
    cli.add_argument("--pilot", action="store_true")
    cli.add_argument("--reference-output", type=Path)
    args = cli.parse_args()
    args.scratch.mkdir(parents=True, exist_ok=True)
    write_json(args.output, review(args.numeric, args.previous, args.current, args.tokenizer, args.fixed,
                                   args.scratch, args.pilot,
                                   args.reference_output or (None if args.pilot else args.current / "fixed_reference.parquet")))


if __name__ == "__main__":
    main()
