"""Replay the original review pairs through both actual training inputs."""

from __future__ import annotations

import argparse
import hashlib
import re
from collections import Counter, defaultdict
from datetime import date
from pathlib import Path

import duckdb

from compare_cn_text_evidence import NOISE, benchmark, benchmark_ids, independent_anchors, quantiles
from kurumi.cn_text_corpus import IdentityHistory, NativeBudget
from kurumi.cn_text_facts import company_facts, normal_literal, policy_template
from kurumi.cn_text_index import LOOKBACK
from kurumi.cn_text_sources import read_json, write_json
from kurumi.cn_text_store import TextStore, readable_pdf_ranges
from kurumi.karpo_numeric import KarpoNumericEncoder
from kurumi.numeric_loader import NumericDataset
from kurumi.text_dataset import NumericTextDataset
from kurumi.text_input import fact_positions
from measure_cn_text_update import novel_in_input
from verify_cn_text import document_bodies, view


def as_text(value):
    # The historical rubric is literal. Ignore the extra row/column layout markers.
    return re.sub(r"[\s|]+", "", normal_literal(value))


def corpus_rows(con, directory, *, original_ids=None, hashes=None):
    view(con, "review_docs", directory / "documents/**/*.parquet")
    condition, values = ("doc_version_id", original_ids) if original_ids is not None else ("raw_hash", hashes)
    return con.execute(f"""
        SELECT * EXCLUDE(body_text) FROM review_docs WHERE {condition} IN (SELECT unnest(?))
    """, [list(values)]).to_arrow_table().to_pylist()


def restore_anchors(body, labels):
    original = as_text(body)
    by_length = defaultdict(set)
    for item in labels:
        by_length[item["character_count"]].add(item["sha256"])
    result = {}
    for size, expected in by_length.items():
        for offset in range(len(original) - size + 1):
            text = original[offset:offset + size]
            digest = hashlib.sha256(text.encode()).hexdigest()
            if digest in expected:
                result[digest] = text
                expected.remove(digest)
                if not expected:
                    break
        if expected:
            raise ValueError("A fixed literal anchor is absent from the verified baseline text")
    return [result[item["sha256"]] for item in labels]


def review(con, numeric, before, after, checkpoint, *, examples=None, fixed_statistics=None):
    import torch

    torch.set_num_threads(1)
    if fixed_statistics:
        historical = read_json(fixed_statistics)["fixed_basis"]
        pairs = historical["pairs"]
        before_key = "raw_hash"
        documents = corpus_rows(con, before, hashes={p["original_sha256"] for p in pairs})
    else:
        historical = read_json(before / "evidence-comparison.json")
        pairs = historical["review"]
        before_key = "doc_version_id"
        documents = corpus_rows(con, before, original_ids={p["doc_version_id"] for p in pairs})
    identity = IdentityHistory(con, numeric)
    before_rows = {row[before_key]: row for row in documents}
    before_bodies = dict(document_bodies(before, {r["body_owner_ref"] for r in before_rows.values()}))
    after_rows = defaultdict(list)
    for row in corpus_rows(con, after, hashes={p["original_sha256"] for p in pairs}):
        after_rows[row["raw_hash"]].append(row)
    after_bodies = dict(document_bodies(after, {r["body_owner_ref"] for rows in after_rows.values() for r in rows}))
    ids = sorted({p["sample_id"] for p in pairs})
    numeric_loader = NumericDataset(numeric)
    loader_before = NumericTextDataset(numeric_loader, before)
    loader_after = NumericTextDataset(numeric_loader, after)
    encoder = KarpoNumericEncoder.from_checkpoint(checkpoint)
    budget = NativeBudget(checkpoint)
    store_path = loader_after.manifest.get("body_store")
    text_store = TextStore(after / store_path) if store_path else None
    inputs = {}
    fact_density = defaultdict(Counter)
    actual_after_facts = {}
    for offset in range(0, len(ids), 16):
        subset = ids[offset:offset + 16]
        same = numeric_loader.load_batch(subset)
        start, base_audit = same.model_input, same.audit
        prior, prior_audit = loader_before._attach(start, subset, base_audit, "both")
        current, audit = loader_after._attach(start, subset, base_audit, "both")
        assert all(a["Xchoice"] == b["Xchoice"] and {k: v for k, v in a["Xstate"].items() if k != "Xtext"}
                   == {k: v for k, v in b["Xstate"].items() if k != "Xtext"}
                   for a, b in zip(prior, current, strict=True))
        empty = [x | {"Xstate": x["Xstate"] | {"Xtext": {"news": (), "announcements": ()}}} for x in start]
        for key, left, right, zero, clock in zip(subset, prior, current, empty, audit, strict=True):
            z, p, n = (encoder.plan(x)[0].length for x in (zero, left, right))
            inputs[key] = (left["Xstate"]["Xtext"], right["Xstate"]["Xtext"], clock, z, p, n)
        for label, directory, models, rows in (("before", before, prior, prior_audit), ("after", after, current, audit)):
            refs = {ref for item in rows for mode in ("news", "announcement") for ref in item["text"][mode + "_refs"]}
            docs = {r["doc_version_id"]: r for r in corpus_rows(con, directory, original_ids=refs)} if refs else {}
            for model, item in zip(models, rows, strict=True):
                observed, novel = set(), set()
                duplicate = 0
                facts = model["Xstate"]["Xstock"]["fundamentals"]
                for mode in ("news", "announcement"):
                    selected = item["text"][mode + "_refs"]
                    channel = "news" if mode == "news" else "announcements"
                    rendered = "\n".join(model["Xstate"]["Xtext"][channel])
                    masks = item["text"].get(mode + "_parts", [()] * len(selected))
                    for ref, mask in zip(selected, masks, strict=True):
                        doc = docs[ref]
                        if doc["evidence_issuer_id"] != item["issuer_id"]:
                            continue
                        parts = doc.get("input_parts") or doc["input_text"].split("\n", 2)[-1].splitlines()
                        for pos in fact_positions(doc, mask):
                            part = parts[pos]
                            if part not in rendered:
                                continue
                            generic_policy = doc["document_class"] == "periodic" and policy_template(part)
                            if generic_policy or NOISE.search(part):
                                fact_density[label]["identified_template_tokens"] += budget.count(part)
                                continue
                            fact = doc["evidence_keys"][pos]
                            duplicate += fact in observed
                            observed.add(fact)
                            if novel_in_input(part, doc, facts):
                                novel.add(fact)
                fact_density[label].update(facts=len(observed), novel=len(novel), duplicate=duplicate)
                if label == "after":
                    actual_after_facts[item["sample_id"]] = observed
    totals = defaultdict(Counter)
    reasons = defaultdict(Counter)
    rows = []
    seen = set()
    example_rows = []
    for pair in pairs:
        sid, key, mode = (pair[k] for k in ("sample_id", "doc_version_id", "modality"))
        previous = before_rows[pair["original_sha256"] if fixed_statistics else key]
        instrument = sid.split("|")[1]
        asof = date.fromisoformat(sid.rsplit("|", 1)[1])
        previous_body = before_bodies[previous["body_owner_ref"]]
        if fixed_statistics:
            anchors = restore_anchors(previous_body, pair["anchors"])
        else:
            name = identity.name_at(instrument, previous["published_local_day"])
            anchors = independent_anchors(previous, previous_body, name)
            anchors = [a for a in anchors if (instrument, normal_literal(a)) not in seen]
            seen.update((instrument, normal_literal(a)) for a in anchors)
            if len(anchors) != pair["anchors"]:
                raise AssertionError(f"Historical reference anchors changed for {key}")
        left, right, audit, base, old_tokens, new_tokens = inputs[sid]
        source_docs = after_rows[pair["original_sha256"]]
        allowed = [d for d in source_docs if d["available_at"] and d["available_at"] <= audit["asof_utc"]
                   and 0 <= (asof-d["published_local_day"]).days < LOOKBACK[
                       "company_news" if d["kind"] == "news" else d["document_class"]]]
        safe_bodies = [after_bodies[d["body_owner_ref"]] for d in source_docs]
        readable = {}
        for doc, body in zip(source_docs, safe_bodies, strict=True):
            spans = [(0, len(body), 1)] if doc["parse_status"] == "ok" else ()
            if doc["parse_status"] == "partial" and text_store and (receipt := text_store.original(doc["raw_hash"])):
                spans = readable_pdf_ranges(body, receipt)
            readable[doc["doc_version_id"]] = spans
        eligible_bodies = [body[lo:hi] for doc, body in zip(source_docs, safe_bodies, strict=True)
                           for lo, hi, _ in readable[doc["doc_version_id"]]]
        attributed = []
        linked_bodies = []
        timed_bodies = []
        for d in allowed:
            spans = readable[d["doc_version_id"]]
            if not spans:
                continue
            row = d | {"symbol": d["source_symbol"], "exchange": d["source_exchange"], "section": d["source_section"]}
            body = after_bodies[d["body_owner_ref"]]
            eligible = [body[lo:hi] for lo, hi, _ in spans]
            timed_bodies.extend(eligible)
            links = identity.associate(row, body if d["parse_status"] == "ok" else "", d["published_local_day"])
            if d["parse_status"] == "partial":
                row["_readable_ranges"] = spans
            resolved = any(link[:2] == ("instrument", instrument) for link in links)
            for (candidate, _), spans in company_facts(row, body, identity, d["published_local_day"], links).items():
                if candidate == instrument:
                    attributed.extend(s[-1] for s in spans)
                    resolved = True
            if resolved:
                linked_bodies.extend(eligible)
        issuer = identity.issuers[instrument]
        packaged = [d["input_text"] for d in allowed if d["evidence_issuer_id"] == issuer and d["input_text"]]
        left_text = as_text("\n".join((*left["news"], *left["announcements"])))
        right_text = as_text("\n".join((*right["news"], *right["announcements"])))
        stages = {"full_text": [as_text(b) for b in safe_bodies], "quality_valid": [as_text(b) for b in eligible_bodies],
                  "time_valid": [as_text(b) for b in timed_bodies], "subject_linked": [as_text(b) for b in linked_bodies],
                  "attributed": [as_text(s) for s in attributed],
                  "document_packed": [as_text(b) for b in packaged]}
        channel = "news" if mode == "news" else "announcements"
        left_channel = as_text("\n".join(left[channel]))
        right_channel = as_text("\n".join(right[channel]))
        trace = Counter()
        for anchor in anchors:
            target = as_text(anchor)
            trace["anchors"] += 1
            trace["before_model"] += target in left_text
            trace["after_model"] += target in right_text
            trace["before_same_channel"] += target in left_channel
            trace["after_same_channel"] += target in right_channel
            for phase, bodies in stages.items():
                trace[phase] += any(target in b for b in bodies)
            if target not in right_text:
                reason = next((phase for phase, bodies in stages.items() if not any(target in b for b in bodies)), None)
                if reason is None:
                    keys = {key for d in allowed if d["evidence_issuer_id"] == issuer
                            for key, piece in zip(d["evidence_keys"], d["input_parts"], strict=True)
                            if target in as_text(piece)}
                    reason = "same_fact_key_already_rendered" if keys & actual_after_facts[sid] else "sample_selection"
                reasons[mode][reason] += 1
                trace[f"lost.{reason}"] += 1
        trace["before_empty"] = int(not left[channel])
        trace["after_empty"] = int(not right[channel])
        trace["before_empty_recovered"] = int(not left[channel] and trace["after_same_channel"] > 0)
        totals[mode].update(trace)
        rows.append(dict(sample_id=sid, original_sha256=pair["original_sha256"], modality=mode,
                         source=previous["provider"], split=audit["split"], **trace))
        if examples and mode == "news" and (not left[channel] or not right[channel]):
            example_rows.append(dict(sample_id=sid, original_sha256=pair["original_sha256"], title=previous["title"],
                                     labels=anchors, before=left[channel], after=right[channel], trace=dict(trace),
                                     new_attributed=attributed[:8]))
    if examples:
        write_json(examples, example_rows)
    token_buckets = {k: [value[part] for value in inputs.values()] for k, part in (("base", 3), ("before", 4), ("after", 5))}
    return dict(seed=historical["seed"], pairs=dict(Counter(p["modality"] for p in pairs)), unique_samples=len(ids),
                modalities=dict(totals),
                literal_loss_reasons=dict(reasons), review=rows, actual_selected_fact_counts=dict(fact_density),
                native_tokens={k: quantiles(v) for k, v in token_buckets.items()},
                native_marginal={k: dict(sum=sum(v), **quantiles(v)) for k, v in (
                    (k, [x-z for x, z in zip(token_buckets[k], token_buckets["base"], strict=True)])
                    for k in ("before", "after"))})


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("numeric", "before", "after", "tokenizer", "cache", "output"):
        parser.add_argument("--" + name, required=True, type=Path)
    parser.add_argument("--examples", type=Path)
    parser.add_argument("--fixed-statistics", type=Path, help="Prior publication statistics with frozen anchor digests")
    parser.add_argument("--cpu", action="store_true")
    args = parser.parse_args()
    with duckdb.connect(config={"threads": 2, "memory_limit": "1600MB"}) as con:
        data = review(con, args.numeric, args.before, args.after, args.tokenizer, examples=args.examples,
                      fixed_statistics=args.fixed_statistics)
        write_json(args.output, data)
        if args.cpu:
            ids = benchmark_ids(con, args.numeric, args.before)
            data["cpu"] = {label: benchmark(con, args.numeric, text, args.tokenizer, args.cache / label, ids=ids)
                           for label, text in (("before", args.before), ("after", args.after))}
            write_json(args.output, data)


if __name__ == "__main__":
    main()
