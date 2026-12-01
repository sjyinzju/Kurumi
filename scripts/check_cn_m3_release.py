"""Read the installed M3 index and training bundle without access to its former raw library."""

import argparse
from pathlib import Path

import duckdb
from prepare_cn_m3_view import m2_runtime

from kurumi.cn_m3_event_fusion import EVENT_FUSION_SELECTIONS
from kurumi.cn_text_sources import file_hash, read_json, write_json
from kurumi.karpo_numeric import KarpoNumericEncoder
from kurumi.text_dataset import NumericTextDataset


def check(numeric, text, tokenizer, m2, *, publisher_readback=False):
    import torch

    m2_runtime(m2.resolve())
    from kurumi.cn_efficiency_train import View, physical_packs, validate_prepared_recipe

    torch.set_num_threads(1)
    manifest = read_json(text / "manifest.json")
    if manifest.get("dataset_status") != "TEXT_READY" or manifest.get("body_store"):
        raise ValueError("Expected the installed compact M3 data")
    loader = NumericTextDataset(numeric, text, _publisher_readback=publisher_readback)
    native = KarpoNumericEncoder.from_checkpoint(tokenizer)
    fusion = manifest["config"].get("selection") in EVENT_FUSION_SELECTIONS
    con = duckdb.connect(config={"threads": "2", "memory_limit": "1GB"})
    anchors = con.execute("""
        SELECT sample_id, split FROM read_parquet(?)
        WHERE split IN ('train','validation','calibration','test')
          AND len(news_refs)>0 AND len(announcement_refs)>0
        QUALIFY row_number() OVER (PARTITION BY split ORDER BY hash(sample_id))=1
    """, [str(text / "sample_text_index/*/*.parquet")]).fetchall()
    con.close()
    if len(anchors) != 4:
        raise ValueError("Missing one of the four release partitions in readback")
    context = []
    for sample_id, phase in anchors:
        groups = ("G0", "GN", "GA", "GNA") if phase == "train" else ("GNA",)
        for group in groups:
            batch = loader.load_research_batch([sample_id], group=group, phase=phase)
            modalities = batch.model_input[0]["Xstate"]["Xtext"]
            expected_announcements = group in ("GA", "GNA")
            actual_announcements = bool(modalities["announcements"])
            if fusion and group == "GNA" and not actual_announcements:
                # A complete joint event may render the filing with its original news evidence.
                standalone = loader.load_model_inputs([sample_id], condition="announcement")
                actual_announcements = bool(standalone[0]["Xstate"]["Xtext"]["announcements"])
            if (bool(modalities["news"]), actual_announcements) != (group in ("GN", "GNA"), expected_announcements):
                raise ValueError(f"Group passed wrong text for {sample_id}")
            plan = loader.plan_batch(native, batch)[0][0]
            context.append({"sample_id": sample_id, "split": phase, "group": group, "tokens": plan.length})
    folder = text / "training"
    cfg = read_json(folder / "GNA.training.json")
    view = View(folder / "GNA.sqlite")
    try:
        validate_prepared_recipe(view.manifest, cfg)
        packed = {}
        for split in ("fit", "confirm"):
            batch = next(view.rows(split, 4))
            groups = view.batches(batch, "compact", cfg["pack_tokens"], optimize=True)
            packed[split] = sum(len(physical_packs(view.decode(group), cfg["pack_tokens"])) for group in groups)
    finally:
        view.db.close()
    return {"manifest_sha256": file_hash(text / "manifest.json"), "text_version": manifest["text_version"],
            "m3_read_after_install": True, "gna_sqlite_read_after_install": True, "actual_inputs": context,
            "packed_groups": packed}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("numeric", "text", "tokenizer", "m2", "output"):
        parser.add_argument("--" + name, type=Path, required=True)
    args = parser.parse_args()
    write_json(args.output, check(args.numeric, args.text, args.tokenizer, args.m2))


if __name__ == "__main__":
    main()
