"""Freeze M2 V3 anchors with M3 text and audit or export real Karpo plans on CPU."""

from __future__ import annotations

import argparse
import hashlib
import json
import shutil
import sqlite3
import zlib
from collections import defaultdict
from pathlib import Path
from tempfile import TemporaryDirectory

import duckdb
import numpy as np
import pyarrow as pa
import pyarrow.parquet as pq

import kurumi
from kurumi.cn_text_sources import file_hash, read_json, write_json
from kurumi.karpo_numeric import KarpoNumericEncoder
from kurumi.text_dataset import NumericTextDataset
from kurumi.text_input import COMPACT_TEXT_FORMAT, TRAIN_CONDITIONS, section_text

SEGMENTS = (("train", "fit", 60_000), ("validation", "confirm", 3_000))
ORIGINAL_CAP = 5_200
OVERLAY = pa.schema([
    ("sample_id", pa.string()), ("news", pa.string()), ("announcements", pa.string()), ("joint_news", pa.string()),
    ("joint_announcements", pa.string()),
])
TOKEN_TABLE = pa.schema([
    ("sample_id", pa.string()), ("split", pa.string()), ("G0", pa.int16()), ("GN", pa.int16()),
    ("GA", pa.int16()), ("GNA", pa.int16()),
])


def m2_runtime(package):
    from sys import modules

    if "kurumi.cn_efficiency_train" in modules:
        origin = Path(modules["kurumi.cn_efficiency_train"].__file__).resolve()
        if not origin.is_relative_to(package.resolve()):
            raise ValueError("A different prepared M2 runtime is already loaded")
    path = str(package / "src" / "kurumi")
    if path not in kurumi.__path__:
        kurumi.__path__.append(path)


def section_or_empty(modality, blocks):
    return section_text(modality, blocks) if blocks else ""


def freeze(numeric, text, m2, output, *, limit=None):
    dataset = NumericTextDataset(numeric, text, document_cache=0)
    ledger = read_json(m2 / "manifest.json")
    if dataset.manifest["format"] != COMPACT_TEXT_FORMAT:
        raise ValueError("Frozen M3 view requires compact evidence")
    folder = output
    folder.mkdir(parents=True, exist_ok=True)
    con = duckdb.connect(config={"threads": "4", "memory_limit": "2GB", "temp_directory": str(folder / ".scratch")})
    con.read_parquet(str(text / "sample_text_index/*/*.parquet")).create_view("text_indices")
    counts = {}
    for part, _, expected in SEGMENTS:
        src = m2 / (part + ".parquet")
        checksum = file_hash(src)
        if ledger["files"][src.name]["sha256"] != checksum:
            raise ValueError(f"The frozen M2 sample file changed: {src.name}")
        original = pq.ParquetFile(src)
        if original.metadata.num_rows != expected:
            raise ValueError(f"Unexpected frozen cohort size: {part}")
        columns = pq.read_table(src, columns=["sample_id", "view_split", "local_trade_date"])
        if limit is not None:
            con.read_parquet(str(src)).create_view("all_wanted")
            filtered = con.execute("""
                SELECT s.sample_id, s.view_split, s.local_trade_date FROM all_wanted s
                SEMI JOIN text_indices i USING(sample_id)
                ORDER BY s.local_trade_date, s.sample_id LIMIT ?
            """, [limit]).to_arrow_table()
            selected_ids = filtered["sample_id"].to_pylist()
            columns = filtered
            if not selected_ids:
                raise ValueError(f"No shared indexes in {part} pilot")
        con.register("wanted", columns)
        rows = con.execute("""
            SELECT i.* FROM wanted w INNER JOIN text_indices i USING(sample_id)
            WHERE i.split=w.view_split AND i.local_trade_date=w.local_trade_date
        """).to_arrow_table().to_pylist()
        by_id = {row["sample_id"]: row for row in rows}
        ids = columns["sample_id"].to_pylist()
        if len(rows) != len(by_id) or len(ids) != len(set(ids)) or set(by_id) != set(ids):
            raise ValueError(f"M3 is missing one or more unique frozen {part} anchors")
        documents = dataset._document_rows(ref for row in rows for k in ("news_refs", "announcement_refs")
                                           for ref in row[k])
        overlays = []
        metrics = defaultdict(int)
        for sid in ids:
            row = by_id[sid]
            news = dataset.render_text(row, documents, "news")["news"]
            announcements = dataset.render_text(row, documents, "announcement")["announcements"]
            both = dataset.render_text(row, documents, "both")
            overlays.append({
                "sample_id": sid,
                "news": section_or_empty("news", news),
                "announcements": section_or_empty("announcement", announcements),
                "joint_news": section_or_empty("news", both["news"]),
                "joint_announcements": section_or_empty("announcement", both["announcements"]),
            })
            metrics["news"] += bool(news)
            metrics["announcement"] += bool(announcements)
            metrics["news_in_joint"] += bool(both["news"])
        out = folder / (part + "_text.parquet")
        pq.write_table(pa.Table.from_pylist(overlays, schema=OVERLAY), out, compression="zstd", compression_level=8)
        if limit is None:
            base = folder / src.name
            shutil.copyfile(src, base)
            if file_hash(base) != checksum:
                raise ValueError(f"Frozen sample list changed while copying: {part}")
        counts[part] = dict(samples=len(overlays), **metrics)
        con.unregister("wanted")
    con.close()
    result = {
        "status": "pilot" if limit is not None else "frozen",
        "text_release": dataset.text_version, "text_manifest_sha256": file_hash(text / "manifest.json"),
        "numeric_manifest_sha256": dataset.manifest["numeric_manifest_sha256"],
        "m2_package_manifest_sha256": file_hash(m2 / "manifest.json"),
        "counts": counts, "train_text_condition": TRAIN_CONDITIONS, "inference_text_condition": "both",
    }
    write_json(folder / "frozen.json", result)
    return result


def append_sections(request, overlay, condition):
    names = {"none": (), "news": ("news",), "announcement": ("announcements",),
             "both": ("joint_news", "joint_announcements" if "joint_announcements" in overlay else "announcements")
             }[condition]
    blocks = [overlay[name] for name in names if overlay[name]]
    if not blocks:
        return request
    return request | {"state": request["state"] + "\n\n" + "\n\n".join(blocks)}


def structural_match(base, new):
    import torch

    idx_base = int((base.segment_ids == 0).sum())
    idx_new = int((new.segment_ids == 0).sum())
    added = idx_new - idx_base
    return (added >= 0 and base.keys == new.keys and base.counts == new.counts
            and torch.equal(base.input_ids[idx_base:], new.input_ids[idx_new:])
            and torch.equal(base.segment_ids[idx_base:], new.segment_ids[idx_new:])
            and torch.equal(base.positions[idx_base:] + added, new.positions[idx_new:])
            and torch.equal(base.markers + added, new.markers))


def compute_costs(path, pack_tokens=8192):
    """Summarize original and shared-state token counts on the frozen rows."""
    table = pq.read_table(path)
    out = {}
    for phase, _, _ in SEGMENTS:
        split = table.filter(pa.compute.equal(table["split"], phase))
        stats = {}
        base = np.asarray(split["G0"])
        for group in TRAIN_CONDITIONS:
            values = np.asarray(split[group])
            addition = values - base
            stats[group] = {
                "originals": len(values), "tokens": int(values.sum()), "max": int(values.max()),
                "mean": float(values.mean()), "p50": int(np.quantile(values, .50, method="higher")),
                "p90": int(np.quantile(values, .9, method="higher")),
                "p95": int(np.quantile(values, .95, method="higher")),
                "p99": int(np.quantile(values, .99, method="higher")),
                "text_tokens": int(addition.sum()), "mean_text_tokens": float(addition.mean()),
                "p50_text_tokens": int(np.quantile(addition, .50, method="higher")),
                "p90_text_tokens": int(np.quantile(addition, .9, method="higher")),
                "p95_text_tokens": int(np.quantile(addition, .95, method="higher")),
                "p99_text_tokens": int(np.quantile(addition, .99, method="higher")),
                "max_text_tokens": int(addition.max()), "above_half_pack": int(np.count_nonzero(values > pack_tokens // 2)),
                "token_increase": float(values.sum() / base.sum() - 1),
            }
        out[phase] = stats
    return out


def frozen_inputs(m2, pool, output, numeric_sha):
    from kurumi.cn_efficiency_data_v2 import (
        CLASSES,
        ENDS,
        ColumnarDataset,
        target_record,
        verify_view,
        view_batches,
    )
    from kurumi.cn_efficiency_recipes import dated_renderer

    config = read_json(m2 / "training.json")
    render = dated_renderer(config["input_recipe"])
    pool_manifest = read_json(pool / "manifest.json")
    if pool_manifest["source_manifest_sha256"] != numeric_sha:
        raise ValueError("M2 V3 pool and M3 numeric sample manifest differ")
    expected_pool = read_json(m2 / "manifest.json")["source_v3_pool_manifest_sha256"]
    if file_hash(pool / "manifest.json") != expected_pool:
        raise ValueError("M2 V3 pool is not the frozen structured release")
    with TemporaryDirectory(prefix=".m3-native-", dir=output) as scratch, ColumnarDataset(
        pool, preload_context=True, trim_history=True, scratch=scratch,
    ) as dataset:
        for split, segment, expected in SEGMENTS:
            overlay = {r["sample_id"]: r for r in pq.read_table(output / f"{split}_text.parquet").to_pylist()}
            path = output / f"{split}.parquet"
            if not path.is_file():
                path = m2 / f"{split}.parquet"
            if verify_view(dataset.db, dataset.index, path)[2] != expected:
                raise ValueError(f"Invalid M2 sample count: {split}")
            selected = set()
            pilot_ids = pa.array(list(overlay), pa.string()) if len(overlay) != expected else None
            for batch in view_batches(path, 128):
                if pilot_ids is not None:
                    batch = batch.filter(pa.compute.is_in(batch["sample_id"], value_set=pilot_ids))
                if not len(batch):
                    continue
                inputs = dataset.native_inputs(batch, array_history=True)
                targets = batch.select(("sample_id", "local_trade_date", "horizon_mask", "view_label_end", "weight",
                                        *ENDS, *CLASSES))
                for row, model in zip(targets.to_pylist(), inputs, strict=True):
                    sample_id = row["sample_id"]
                    if sample_id in selected or sample_id not in overlay:
                        raise ValueError(f"Differing frozen anchor during render: {sample_id}")
                    selected.add(sample_id)
                    yield split, target_record(row, segment), overlay[sample_id], render(model)
            if selected != overlay.keys():
                raise ValueError(f"Missing M2 V3 inputs in {split}")


def audit(m2, pool, tokenizer, output):
    import torch
    from kurumi.cn_efficiency_train import cached_native_tokens, checked_original_plan, serialize

    torch.set_num_threads(1)
    config = read_json(m2 / "training.json")
    frozen = read_json(output / "frozen.json")
    base_db = m2 / "native.sqlite"
    m2_manifest = read_json(m2 / "manifest.json")
    if file_hash(base_db) != m2_manifest["files"][base_db.name]["sha256"]:
        raise ValueError("M2 native cache changed")
    native = KarpoNumericEncoder.from_checkpoint(tokenizer, max_length=config["max_length"])
    expectation = m2_manifest["model_compatibility"]
    if (native.encoder_revision != config["native_revision"] or
            native.tokenizer_revision != expectation["tokenizer_revision"]):
        raise ValueError("M3 tokenizer or encoder differs from the frozen M2 data")
    path = output / "native_token_counts.parquet"
    temp = path.with_suffix(".tmp")
    checkpoint_path = output / ".native-audit-checkpoint.sqlite"
    signature = json.dumps([
        native.encoder_revision, native.tokenizer_revision, frozen["numeric_manifest_sha256"],
        file_hash(m2 / "manifest.json"), file_hash(pool / "manifest.json"), file_hash(Path(__file__)),
        *[file_hash(output / f"{split}_text.parquet") for split, _, _ in SEGMENTS],
    ])
    n = 0
    checkpoint = sqlite3.connect(checkpoint_path)
    cached = sqlite3.connect(base_db.as_uri() + "?mode=ro&immutable=1", uri=True)
    try:
        checkpoint.execute("CREATE TABLE IF NOT EXISTS source (signature TEXT PRIMARY KEY)")
        previous = checkpoint.execute("SELECT signature FROM source").fetchone()
        if previous and previous[0] != signature:
            raise ValueError("The retained native audit depends on a different input or checking procedure")
        checkpoint.execute("INSERT OR IGNORE INTO source VALUES (?)", (signature,))
        checkpoint.execute("""CREATE TABLE IF NOT EXISTS lengths (
            position INTEGER PRIMARY KEY, sample_id TEXT UNIQUE, split TEXT, G0 INT, GN INT, GA INT, GNA INT
        )""")
        retained = checkpoint.execute("SELECT count(*) FROM lengths").fetchone()[0]
        checkpoint.commit()
        with cached_native_tokens(native, use_backend=True, fast_escape=True):
            for split, row, overlay, base_request in frozen_inputs(m2, pool, output, frozen["numeric_manifest_sha256"]):
                n += 1
                sid = row["id"]
                if n <= retained:
                    existing = checkpoint.execute("SELECT sample_id,split FROM lengths WHERE position=?", (n,)).fetchone()
                    if existing != (sid, split):
                        raise ValueError(f"The retained native audit order changed at {sid}")
                    continue
                segment, packed, labels, weight, day = cached.execute("""
                    SELECT r.segment, p.data, r.targets, r.weight, r.day FROM rows r JOIN plans p ON r.compact=p.key
                    WHERE r.id=?
                """, (sid,)).fetchone()
                base = checked_original_plan(native.encoder, base_request, sid, config["original_max_tokens"])
                labels_expected = [y if y is not None else -1 for y in row["target_indices"]]
                if (zlib.decompress(serialize(base)) != zlib.decompress(packed)
                        or segment != row["segment"] or day != row["date"]
                        or json.loads(labels) != labels_expected or weight != row["weight"]):
                    raise ValueError(f"Frozen V3 tokens, targets, weight or timestamp differ at {sid}")
                measured = [base[0].length]
                for group, condition in TRAIN_CONDITIONS.items():
                    if group == "G0":
                        continue
                    request = append_sections(base_request, overlay, condition)
                    step = (base[0] if request is base_request else
                            checked_original_plan(native.encoder, request, sid, ORIGINAL_CAP)[0])
                    if not structural_match(base[0], step):
                        raise ValueError(f"Text changed a Karpo branch, option, or Readout position at {sid} {group}")
                    measured.append(step.length)
                checkpoint.execute("INSERT INTO lengths VALUES (?,?,?,?,?,?,?)", (n, sid, split, *measured))
                if n % 512 == 0:
                    checkpoint.commit()
                if n % 2000 == 0:
                    print(f"{n:,} frozen originals, exact base and three native text conditions verified", flush=True)
        checkpoint.commit()
        if n != sum(split["samples"] for split in frozen["counts"].values()):
            raise ValueError("Native encoding omitted frozen samples")
        rows = checkpoint.execute("SELECT sample_id,split,G0,GN,GA,GNA FROM lengths ORDER BY position")
        with pq.ParquetWriter(temp, TOKEN_TABLE, compression="zstd") as writer:
            while batch := rows.fetchmany(512):
                writer.write_table(pa.Table.from_pylist(
                    [dict(zip(TOKEN_TABLE.names, values, strict=True)) for values in batch], TOKEN_TABLE
                ))
    finally:
        cached.close()
        checkpoint.close()
    temp.replace(path)
    outcome = {
        "sample_count": n, "m2_encoded_baseline_equal": True, "labels_masks_weight_equal": True,
        "all_conditions_keep_native_branches_and_readout": True, "tokenizer": native.tokenizer_revision,
        "pack_tokens": config["pack_tokens"], "median_and_tail": compute_costs(path, config["pack_tokens"]),
    }
    outcome["packing_by_condition"] = packing_counts(m2, config, path)
    write_json(output / "native_audit.json", outcome)
    checkpoint_path.unlink()
    return outcome


def packing_counts(m2, config, token_table):
    from kurumi.cn_efficiency_train import View

    class Lengths:
        batches = View.batches

        def __init__(self, by_sample, group):
            self.by_sample = by_sample
            self.group = group

        def _plans(self, keys, field):
            if field != "tokens":
                raise ValueError("Packing audit only uses checked native lengths")
            return ((sample_id, self.by_sample[sample_id][self.group]) for sample_id in keys)

    rows = {r["sample_id"]: r for r in pq.read_table(token_table).to_pylist()}
    limit = config["pack_tokens"]
    base = View(m2 / "native.sqlite")
    result = {}
    try:
        for split, update_size in (("fit", config["originals_per_update"]), ("confirm", 8)):
            estimators = {group: Lengths(rows, group if split == "fit" else "GNA") for group in TRAIN_CONDITIONS}
            assessed = {group: {"packs": 0, "native_tokens": 0} for group in estimators}
            checked = 0
            for batch in base.rows(split, update_size):
                checked += len(batch)
                # Keep the row format and replace only the compact plan key.
                plans = [(*r[:-1], r[1]) for r in batch]
                for group, calculator in estimators.items():
                    parts = calculator.batches(plans, "compact", limit, optimize=True)
                    assessed[group]["packs"] += len(parts)
                    assessed[group]["native_tokens"] += sum(
                        rows[r[1]][calculator.group] for r in plans
                    )
            if checked != (60_000 if split == "fit" else 3_000):
                raise ValueError("The packing census does not cover the frozen view")
            for totals in assessed.values():
                totals["originals"] = checked
                totals["utilization"] = totals["native_tokens"] / (totals["packs"] * limit)
            result[split] = assessed
    finally:
        base.db.close()
    return result


def export_group(m2, pool, tokenizer, view, destination, group):
    from kurumi.cn_efficiency_data_v2 import PORTABLE_VERSION
    from kurumi.cn_efficiency_train import configuration_sha256, prepare_records, transform_identity

    from kurumi.text_input import text_condition

    frozen = read_json(view / "frozen.json")
    if frozen["status"] != "frozen":
        raise ValueError("A formal training export requires the complete frozen M3 view")
    cfg = read_json(m2 / "training.json")
    cfg["original_max_tokens"] = ORIGINAL_CAP
    cfg["m3_text"] = dict(group=group, release=frozen["text_release"],
                          train_text_condition=TRAIN_CONDITIONS[group], inference_text_condition="both")
    provenance = dict(dataset_version=PORTABLE_VERSION, input_recipe=cfg["input_recipe"],
                      transform_sha256=transform_identity(), repair_revision=cfg["repair_revision"],
                      pack_tokens=cfg["pack_tokens"], configured_max_length=cfg["max_length"],
                      original_max_tokens=ORIGINAL_CAP, configuration_sha256=configuration_sha256(cfg),
                      native_choice_keys=[str(i) for i in range(1, 8)],
                      text_release=frozen["text_release"], text_group=group)
    digest = hashlib.sha256(json.dumps(provenance, sort_keys=True).encode())
    def rows():
        for split, row, overlay, request in frozen_inputs(m2, pool, view, frozen["numeric_manifest_sha256"]):
            yield row | {"compact": append_sections(request, overlay, text_condition(group, split))}
    prepare_records(rows(), destination, tokenizer, ("compact",), cfg["pack_tokens"], cfg["native_revision"],
                    seed=cfg["seed"], digest=digest, provenance=provenance, native_fast=True, expected_rows=63_000)
    write_json(destination.with_suffix(".training.json"), cfg)
    write_json(destination.with_suffix(".export.json"), verify_export(m2, destination, view, group, cfg))


def verify_export(m2, destination, view_directory, group, cfg):
    from kurumi.cn_efficiency_train import View, physical_packs, validate_prepared_recipe

    def packing(view, phase, size):
        n = groups = 0
        for batch in view.rows(phase, size):
            packs = view.batches(batch, "compact", cfg["pack_tokens"], optimize=True)
            if not n:
                for part in packs:
                    physical_packs(view.decode(part), cfg["pack_tokens"])
            n += len(batch)
            groups += len(packs)
        return n, groups

    actual = View(destination)
    base = View(m2 / "native.sqlite")
    try:
        validate_prepared_recipe(actual.manifest, cfg)
        baseline = (m2 / "native.sqlite").as_uri() + "?mode=ro&immutable=1"
        actual.db.execute("ATTACH DATABASE ? AS numeric_m2", (baseline,))
        mismatch = actual.db.execute("""
            SELECT a.id FROM main.rows a LEFT JOIN numeric_m2.rows b ON a.id=b.id
            WHERE b.id IS NULL OR a.segment<>b.segment OR a.day<>b.day OR a.targets<>b.targets
               OR a.weight<>b.weight OR a.draw_order<>b.draw_order
            LIMIT 1
        """).fetchone()
        if mismatch:
            raise ValueError(f"The exported trainer view changed a frozen row: {mismatch[0]}")
        columns = list(dict.fromkeys(("split", group, "GNA")))
        lengths = pq.read_table(view_directory / "native_token_counts.parquet", columns=columns)
        train = lengths.filter(pa.compute.equal(lengths["split"], "train"))
        validation = lengths.filter(pa.compute.equal(lengths["split"], "validation"))
        totals = dict(fit=int(pa.compute.sum(train[group]).as_py()),
                      confirm=int(pa.compute.sum(validation["GNA"]).as_py()))
        by_split = dict(actual.db.execute("""
            SELECT segment,sum(p.tokens) FROM main.rows r JOIN main.plans p ON r.compact=p.key GROUP BY segment
        """).fetchall())
        if by_split != totals:
            raise ValueError("Exported native lengths differ from the checked M3 original samples")
        packed = {}
        for phase, size, expected in (("fit", cfg["originals_per_update"], 60_000), ("confirm", 8, 3_000)):
            rows, group_count = packing(actual, phase, size)
            base_rows, base_group_count = packing(base, phase, size)
            if rows != expected or base_rows != expected:
                raise ValueError("Packing did not traverse the same frozen population")
            packed[phase] = {"originals": rows, "m2_packs": base_group_count, "m3_packs": group_count,
                             "m3_native_tokens": by_split[phase]}
        audit = read_json(view_directory / "native_audit.json").get("packing_by_condition")
        if audit and any(packed[s]["m3_packs"] != audit[s][group]["packs"] for s in ("fit", "confirm")):
            raise ValueError("Trainer packing differs from the frozen native length census")
        return {"group": group, "targets_weights_order_checked": True, "m2_trainer_cache_validated": True,
                "packing": packed, "bytes": destination.stat().st_size, "sha256": file_hash(destination)}
    finally:
        actual.db.close()
        base.db.close()


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    for name in ("numeric", "text", "m2", "pool", "tokenizer", "output"):
        cli.add_argument("--" + name, type=Path, required=True)
    cli.add_argument("--pilot-limit", type=int)
    cli.add_argument("--audit-only", action="store_true")
    cli.add_argument("--export-group", choices=TRAIN_CONDITIONS)
    cli.add_argument("--export-to", type=Path)
    args = cli.parse_args()
    m2_runtime(args.m2.resolve())
    if args.export_group:
        destination = (args.export_to or args.output) / f"{args.export_group}.sqlite"
        export_group(args.m2.resolve(), args.pool, args.tokenizer, args.output,
                     destination, args.export_group)
        return
    if not args.audit_only:
        freeze(args.numeric, args.text, args.m2, args.output, limit=args.pilot_limit)
    audit(args.m2.resolve(), args.pool, args.tokenizer, args.output)


if __name__ == "__main__":
    main()
