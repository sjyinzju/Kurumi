"""Measure statement detail and event fusion on the unchanged M2 V3 cohorts."""

from __future__ import annotations

import argparse
import re
from collections import Counter, defaultdict
from pathlib import Path

import duckdb
from review_cn_m3_enhancement import render_pairs, selected
from review_cn_m3_text import docs_for_ids

from kurumi.cn_text_corpus import NativeBudget
from kurumi.cn_text_sources import file_hash, write_json
from kurumi.numeric_loader import NumericDataset
from kurumi.text_dataset import NumericTextDataset
from kurumi.text_input import section_text

DETAILS = tuple(re.compile(pattern) for pattern in (
    r"\d[\d.,]*\s*(?:亿元|万元|元|万美元|美元|亿港元)",
    r"(?:占|同比|环比|较上年|比例).{0,25}\d[\d.,]*%",
    r"\d+[年月日]|(?:两|三|四|五|六|七|八|九|十)年内|\d+个工作日|至.{1,14}(?:日|期末)",
    r"尚需|仍需|验收|前置条件|只有|方可|取决于|以.{2,20}为准",
    r"主要原因|主要由于|导致|受.{2,16}影响|系由于",
    r"更正|修订|调整为|撤回|终止|取消|尚未|未完成|延长",
    r"预计|拟增|拟减|拟投资|拟收购|可能|不确定|预告",
))


def cohort(con, text, source):
    rows = con.execute("""
        SELECT m.* FROM read_parquet(?) m SEMI JOIN read_parquet(?) a USING(sample_id)
    """, [str(text / "sample_text_index/*/*.parquet"), str(source)]).to_arrow_table().to_pylist()
    by_id = {row["sample_id"]: row for row in rows}
    if len(by_id) != len(rows) or len(rows) != con.execute("SELECT count(*) FROM read_parquet(?)", [str(source)]).fetchone()[0]:
        raise ValueError(f"The audited sample list changed: {source.name}")
    return by_id


def event_details(evidence):
    events = defaultdict(int)
    for _, i, doc, phrase in evidence:
        event = doc["event_keys"][i]
        events[event] |= sum(1 << j for j, pattern in enumerate(DETAILS) if pattern.search(phrase))
    return {key: value.bit_count() for key, value in events.items()}


def section_cost(groups, budget):
    return sum(budget.count(section_text(key, groups[label])) for key, label in
               (("news", "news"), ("announcement", "announcements")) if groups[label])


def audit(baseline, candidate, numeric, m2, tokenizer, output):
    middle = NumericDataset(numeric)
    current = NumericTextDataset(middle, candidate)
    budget = NativeBudget(tokenizer)
    verified = {}
    with duckdb.connect(config={"threads": "3", "memory_limit": "3GB"}) as con:
        for split in ("train", "validation"):
            before = cohort(con, baseline, m2 / f"{split}.parquet")
            after = cohort(con, candidate, m2 / f"{split}.parquet")
            if before.keys() != after.keys():
                raise ValueError("The two releases do not cover the same frozen sample IDs")
            older = docs_for_ids(con, baseline, before, mode="after")
            newer = docs_for_ids(con, candidate, after, mode="after")
            result = Counter()
            examples = []
            cross_examples = []
            for sid, source in before.items():
                revised = after[sid]
                same_points = ("instrument_id", "issuer_id", "asof_utc", "industry_key", "split")
                if any(source[k] != revised[k] for k in same_points):
                    raise ValueError(f"Structured point in time changed at {sid}")
                original = tuple(selected(source, older))
                chosen = tuple(selected(revised, newer))
                a, b = event_details(original), event_details(chosen)
                result["samples"] += 1
                for label, details, statements in (("before", a, original), ("after", b, chosen)):
                    result[label + "_events"] += len(details)
                    result[label + "_detail_types"] += sum(details.values())
                    result[label + "_distinct_fact_refs"] += len(statements)
                common = a.keys() & b.keys()
                result["matched_events"] += len(common)
                result["matched_event_types_before"] += sum(a[k] for k in common)
                result["matched_event_types_after"] += sum(b[k] for k in common)
                result["common_events_with_more_detail"] += sum(b[k] > a[k] for k in common)
                result["common_events_with_less_detail"] += sum(b[k] < a[k] for k in common)
                plain = render_pairs(((ref, i) for ref, i, _, _ in chosen), newer)
                rendered = current.render_text(revised, newer, "both")
                plain_blocks, fused_blocks = sum(map(len, plain.values())), sum(map(len, rendered.values()))
                result["fused_document_blocks"] += plain_blocks - fused_blocks
                result["samples_with_event_fusion"] += plain_blocks > fused_blocks
                if len(plain["announcements"]) > len(rendered["announcements"]):
                    announcement_only = current.render_text(revised, newer, "announcement")
                    if len(announcement_only["announcements"]) > len(rendered["announcements"]):
                        result["samples_with_cross_modality_fusion"] += 1
                        if len(cross_examples) < 6:
                            cross_examples.append(sid)
                result["same_refs_plain_section_tokens"] += section_cost(plain, budget)
                result["same_refs_fused_section_tokens"] += section_cost(rendered, budget)
                if plain_blocks > fused_blocks and len(examples) < 6:
                    examples.append({"sample_id": sid, "plain_blocks": plain_blocks, "fused_blocks": fused_blocks,
                                     "documents": sorted({ref for ref, _, _, _ in chosen})})
            verified[split] = {"counts": dict(result), "example_index_rows": examples,
                               "confirmed_cross_modality_samples": cross_examples}
    result = {
        "baseline": file_hash(baseline / "manifest.json"),
        "candidate": file_hash(candidate / "manifest.json"),
        "detail_types": ["amount", "relative_size", "timing", "condition", "cause", "revision", "forecast"],
        "cohorts": verified,
    }
    write_json(output, result)
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("baseline", "candidate", "numeric", "m2", "tokenizer", "output"):
        parser.add_argument("--" + name, required=True, type=Path)
    args = parser.parse_args()
    audit(args.baseline, args.candidate, args.numeric, args.m2, args.tokenizer, args.output)
