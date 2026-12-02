"""Measure the delivered original samples and verify restored facts in rendered model inputs."""

import argparse
from collections import defaultdict
from pathlib import Path

import numpy as np
import pyarrow.parquet as pq

from kurumi.cn_m3_semantics import financial_normal_form
from kurumi.cn_text_corpus import NativeBudget
from kurumi.cn_text_sources import file_hash, read_json, write_json


def distribution(values):
    v = np.array(values, dtype="int32")
    return {"sum": int(v.sum()), "mean": float(v.mean()), "min": int(v.min()),
            "p50": float(np.quantile(v,.5)), "p95": float(np.quantile(v,.95)),
            "max": int(v.max())}


def summarize(view, baseline, tokenizer, contracts, exported, output):
    payload = read_json(view / "payload.json")
    frozen = read_json(view / "frozen.json")
    native = read_json(view / "native_audit.json")
    export = read_json(exported)
    if (file_hash(view / "payload.json") != frozen["text_manifest_sha256"]
            or not export["m2_trainer_cache_validated"] or not export["targets_weights_order_checked"]
            or any(not native[k] for k in ("m2_encoded_baseline_equal","labels_masks_weight_equal",
                                         "all_conditions_keep_native_branches_and_readout"))):
        raise ValueError("The actual sample path was not fully checked")
    old = {r["sample_id"]: r for r in pq.read_table(baseline / "training/native_token_counts.parquet").to_pylist()}
    new = {r["sample_id"]: r for r in pq.read_table(view / "native_token_counts.parquet").to_pylist()}
    if old.keys() != new.keys() or len(new) != 63_000:
        raise ValueError("The original comparison population changed")
    if any(row["G0"] != old[sid]["G0"] for sid,row in new.items()):
        raise ValueError("The structured original no longer matches native M2")
    grouped = defaultdict(list)
    recovered = read_json(contracts)["records"]
    packets = {r["doc_version_id"]: r["positions"] for r in recovered}
    actual_source = {(r["doc_version_id"],r["position"]):r
                     for r in pq.read_table(view / "source_facts.parquet").to_pylist()
                     if r["doc_version_id"] in packets and r["position"] in packets[r["doc_version_id"]]}
    for row in pq.read_table(view / "sample_evidence.parquet").to_pylist():
        for ref in row["announcement_sources"]:
            d = ref["doc"]
            if d in packets:
                grouped[row["sample_id"]].extend(actual_source[d,i]["fact"] for i in ref["parts"] if (d,i) in actual_source)
    results = {}
    missing_written_roles = []
    native_budget = NativeBudget(tokenizer)
    for phase in ("train","validation"):
        metrics = payload["cohort_metrics"][phase]
        token_groups = defaultdict(list)
        seen = 0
        for part in pq.ParquetFile(view / (phase+"_text.parquet")).iter_batches(batch_size=1024):
            rows = part.to_pylist()
            news = native_budget.counts(["\n\n"+r["joint_news"] if r["joint_news"] else "" for r in rows])
            for item,n in zip(rows,news,strict=True):
                sid = item["sample_id"]
                candidate, previous = new[sid], old[sid]
                total, numeric = candidate["GNA"], candidate["G0"]
                size = total-numeric
                announcement = size-n
                if (candidate["split"] != phase or announcement < 0
                        or candidate["GNA"] > previous["GNA"] + 96 or total > 5200):
                    raise ValueError(f"The original native budget changed unexpectedly at {sid}")
                values = (numeric,n,announcement,size,total,previous["GNA"],total-numeric)
                for col,value in zip(("m2_native","news_area","announcement_area","text_total","m3_native",
                                       "prior_m3_native","m3_increase_vs_m2"),values,strict=True):
                    token_groups[col].append(value)
                if sid in grouped:
                    context = "\n\n".join([item["joint_news"],item["joint_announcements"]])
                    normal = financial_normal_form(context)
                    for fact in grouped[sid]:
                        if financial_normal_form(fact) not in normal:
                            missing_written_roles.append({"sample":sid,"requested_part":fact})
                        else:
                            seen += 1
        priced = {key:distribution(v) for key,v in token_groups.items()}
        prev, new_total = priced["prior_m3_native"]["sum"], priced["m3_native"]["sum"]
        if (new_total > prev or metrics["final_joined_text_tokens"] != priced["text_total"]["sum"]
                or len(token_groups["m3_native"]) != metrics["rows"]):
            raise ValueError(f"The physical training budget changed for {phase}")
        results[phase] = {"samples":metrics["rows"],"tokens":priced,
                          "net_increase_vs_m2_percent":100*priced["m3_increase_vs_m2"]["sum"]/priced["m2_native"]["sum"],
                          "prior_m3_to_delivered_total_change":new_total-prev,
                          "restored_contract_fact_occurrences_verified_in_context":seen,
                          "fact_references_per_1000_text_tokens":1000*metrics["distinct_fact_occurrences"]/priced["text_total"]["sum"],
                          "evidence":metrics}
    if missing_written_roles:
        write_json(output.with_name("restored-term-render-check.json"), missing_written_roles)
        raise ValueError(f"{len(missing_written_roles)} restored payment packages lack exact rendered support")
    answer = {"release":frozen["text_release"],"asset_binding_sha256":frozen["text_manifest_sha256"],
              "native_audit_sha256":file_hash(view/"native_audit.json"),
              "m2_package_manifest_sha256":frozen["m2_package_manifest_sha256"],
              "source_catalog_manifest_sha256":frozen["source_replay_manifest_sha256"],
              "cohorts":results,"training_export":export,
              "input_components":{"history_sessions":60,"forecast_horizons":[1,5,20],"choices_per_horizon":7,
                                  "monitor_train_group":"GNA","m2_state_choices_labels_weights_verified":True},
              "selected_source_fact_slots":payload["registered_source_facts"],"used_source_versions":payload["sources_used"]}
    write_json(output, answer)
    print({phase:{"tokens":row["tokens"],"verified_contracts":row["restored_contract_fact_occurrences_verified_in_context"],
                  "density":row["fact_references_per_1000_text_tokens"]} for phase,row in results.items()},flush=True)


if __name__ == "__main__":
    p=argparse.ArgumentParser(description=__doc__)
    for name in ("view","baseline","tokenizer","contracts","exported","output"):
        p.add_argument("--"+name,type=Path,required=True)
    summarize(**vars(p.parse_args()))
