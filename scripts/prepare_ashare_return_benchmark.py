"""Freeze held-out V3 views, training-period priors and an exact native input cache."""

from __future__ import annotations

import argparse
import hashlib
import json
import random
from datetime import date
from pathlib import Path
from tempfile import TemporaryDirectory

import duckdb
import pyarrow.parquet as pq

from kurumi.cn_efficiency_data_v2 import CLASSES, ENDS, file_sha, verify_view
from kurumi.cn_efficiency_view import _cutoff_mask, _sql_path, _systematic_rank
from kurumi.m2_selection import LABEL_FIELDS, STATE_FIELDS, allocate_quotas, json_bytes
from kurumi.numeric_math import HORIZONS

STRATA = ("month", "market_id", *STATE_FIELDS)
ORDER = "local_trade_date, sector NULLS LAST, security_id, sample_id"


def frozen_pool(package, lock):
    pool = package / "pool"
    for name, path in (("package", package / "manifest.json"), ("pool", pool / "manifest.json")):
        if file_sha(path) != lock["source"][f"{name}_manifest_sha256"]:
            raise ValueError(f"V3 {name} differs from the benchmark lock")
    manifest = json.loads((pool / "manifest.json").read_bytes())
    files = ("pool.parquet", *(f"labels/{year}.parquet" for year in (2024, 2025, 2026)))
    for name in files:
        if file_sha(pool / name) != manifest["files"][name]["sha256"]:
            raise ValueError(f"V3 pool file differs from the release: {name}")
    return pool


def eligible(db, pool, split, spec):
    start, end, cutoff = (date.fromisoformat(spec[key]) for key in ("start", "end", "label_end"))
    mask = _cutoff_mask("legacy_horizon_mask", cutoff)
    db.execute(f"""
        CREATE OR REPLACE TEMP VIEW eligible AS
        SELECT * EXCLUDE(horizon_mask), ({mask})::UTINYINT AS horizon_mask,
               DATE '{cutoff}' AS view_label_end, '{split}'::VARCHAR AS view_split,
               date_trunc('month', local_trade_date)::VARCHAR AS month
        FROM read_parquet({_sql_path(pool / 'pool.parquet')})
        WHERE split='{split}' AND local_trade_date BETWEEN DATE '{start}' AND DATE '{end}' AND ({mask})>0
    """)


def draw(db, pool, split, spec, priority, destination, source):
    eligible(db, pool, split, spec)
    fields = ", ".join(STRATA)
    populations = {
        tuple(row[:-1]): row[-1]
        for row in db.execute(f"SELECT {fields}, count(*) FROM eligible GROUP BY {fields}").fetchall()
    }
    quotas, _ = allocate_quotas(populations, spec["size"])
    early_quotas = allocate_quotas(quotas, priority["size"])[0] if priority else quotas
    receipt = []
    for key, size in quotas.items():
        population = populations[key]
        seed = hashlib.sha256(json.dumps([spec["seed"], *key], separators=(",", ":")).encode()).hexdigest()
        receipt.append({
            **dict(zip(STRATA, key, strict=True)), "eligible": population, "selected": size,
            "priority": early_quotas[key], "offset": random.Random(int(seed, 16)).randrange(population),
            "seed_sha256": seed, "inclusion_probability": size / population, "weight": population / size,
        })
    db.execute("""
        CREATE OR REPLACE TEMP TABLE quotas (
            month VARCHAR, market_id VARCHAR, market_state VARCHAR, low_liquidity BOOLEAN,
            low_volatility BOOLEAN, sampling_missing UTINYINT, eligible BIGINT, selected BIGINT,
            priority BIGINT, pick_offset BIGINT
        )
    """)
    db.executemany("INSERT INTO quotas VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", [
        tuple(row[k] for k in (*STRATA, "eligible", "selected", "priority", "offset")) for row in receipt
    ])
    join = " AND ".join(f"o.{name} IS NOT DISTINCT FROM d.{name}" for name in STRATA)
    rank = _systematic_rank("i", "eligible", "pick_offset", "selected")
    priority_seed = priority["seed"] if priority else spec["seed"]
    db.execute(f"""
        COPY (
            WITH ordered AS (
                SELECT sample_id, local_trade_date, {fields},
                       row_number() OVER (PARTITION BY {fields} ORDER BY {ORDER})-1 AS draw_rank
                FROM eligible
            ), draws AS (
                SELECT *, {rank} AS draw_rank FROM quotas, LATERAL range(selected) AS t(i)
            ), chosen AS (
                SELECT o.sample_id, o.local_trade_date, d.selected::DOUBLE/d.eligible AS inclusion_probability,
                    d.eligible::DOUBLE/d.selected AS weight,
                    row_number() OVER (PARTITION BY {', '.join('o.'+s for s in STRATA)}
                        ORDER BY sha256('{priority_seed}/' || o.sample_id), o.sample_id)<=d.priority AS priority
                FROM ordered o JOIN draws d ON o.draw_rank=d.draw_rank AND {join}
            )
            SELECT e.* EXCLUDE(pre_delisting_90d), c.* EXCLUDE(sample_id,local_trade_date)
            FROM eligible e JOIN chosen c USING(sample_id,local_trade_date) ORDER BY local_trade_date,sample_id
        ) TO {_sql_path(destination)} (FORMAT parquet, COMPRESSION zstd, KV_METADATA {{
            dataset_version: 'cn-efficiency-v3', pool_manifest_sha256: '{source}', view_seed: '{spec["seed"]}',
            coverage_order: 'month_market_financial_state'
        }})
    """)
    first, last_target, n = verify_view(db, pool / "pool.parquet", destination)
    selected = f"read_parquet({_sql_path(destination)})"
    active = ", ".join(f"count(*) FILTER (WHERE horizon_mask & {1 << i}<>0)" for i in range(len(HORIZONS)))
    last, early, months, days, securities, *valid = db.execute(f"""
        SELECT max(local_trade_date), count(*) FILTER (WHERE priority), count(DISTINCT month),
               count(DISTINCT local_trade_date), count(DISTINCT security_id), {active} FROM {selected}
    """).fetchone()
    if n != spec["size"] or early != sum(early_quotas.values()):
        raise ValueError(f"Unexpected sample or priority count for {split}")
    observed = db.execute(f"SELECT {fields}, count(*), count(*) FILTER (WHERE priority) "
                          f"FROM {selected} GROUP BY {fields}").fetchall()
    if {tuple(r[:-2]): tuple(r[-2:]) for r in observed} != {k: (n, early_quotas[k]) for k, n in quotas.items()}:
        raise ValueError(f"Observed draw differs from the frozen quotas for {split}")
    eligible_days = db.execute("SELECT count(DISTINCT local_trade_date), min(local_trade_date), "
                               "max(local_trade_date) FROM eligible").fetchone()
    return {
        **spec, "eligible": sum(populations.values()), "selected": n, "priority_selected": early,
        "first_anchor": first, "last_anchor": last, "last_effective_target": last_target,
        "months": months, "sessions": days, "eligible_sessions": eligible_days[0],
        "eligible_first_anchor": eligible_days[1], "eligible_last_anchor": eligible_days[2],
        "securities": securities, "valid_by_horizon": dict(zip(HORIZONS, valid, strict=True)), "strata": receipt,
    }


def training_prior(db, pool, spec):
    eligible(db, pool, "train", spec)
    counts = []
    for i, label in enumerate(CLASSES):
        values = db.execute(f"SELECT {label}, count(*) FROM eligible WHERE horizon_mask & {1 << i}<>0 "
                            f"GROUP BY {label} ORDER BY {label}").fetchall()
        if [label for label, _ in values] != list(range(7)):
            raise ValueError(f"Training-period class frequency is incomplete for {HORIZONS[i]}")
        counts.append([count for _, count in values])
    return {"window": spec, "originals": db.execute("SELECT count(*) FROM eligible").fetchone()[0], "counts": counts}


def evaluation_list(db, pool, output):
    paths = ", ".join(_sql_path(output / f"{split}.parquet") for split in ("calibration", "test"))
    labels = ", ".join(_sql_path(pool / "labels" / f"{year}.parquet") for year in (2024, 2025, 2026))
    values = ", ".join(
        f"max(l.{field}) FILTER (WHERE l.horizon={h}) AS {field}_{h}"
        for h in HORIZONS for field in LABEL_FIELDS
    )
    active = ", ".join(
        f"CASE WHEN b.horizon_mask & {1 << i}<>0 THEN {field} END AS {field}"
        for i, h in enumerate(HORIZONS) for field in (ENDS[i], CLASSES[i], *(f"{n}_{h}" for n in LABEL_FIELDS))
    )
    db.execute(f"""
        COPY (
            WITH selected AS (SELECT * FROM read_parquet([{paths}])), supervision AS (
                SELECT l.tape_key, l.local_trade_date, {values}
                FROM read_parquet([{labels}]) l SEMI JOIN selected USING(tape_key,local_trade_date)
                GROUP BY l.tape_key,l.local_trade_date
            )
            SELECT sample_id, market_id, security_id, local_trade_date, view_split AS split, view_label_end,
                   horizon_mask, market_state, low_liquidity, low_volatility, sampling_missing, priority,
                   inclusion_probability, weight, {active}
            FROM selected b LEFT JOIN supervision USING(tape_key,local_trade_date)
            ORDER BY split,local_trade_date,sample_id
        ) TO {_sql_path(output / 'samples.parquet')} (FORMAT parquet, COMPRESSION zstd)
    """)
    for row in pq.read_table(output / "samples.parquet").to_pylist():
        for i, h in enumerate(HORIZONS):
            if row["horizon_mask"] & (1 << i) and any(row[f"{field}_{h}"] is None for field in LABEL_FIELDS):
                raise ValueError(f"Missing frozen outcome for {row['sample_id']} / {h}")


def select(package, output, lock_path, lock):
    pool = frozen_pool(package, lock)
    output = output.resolve()
    if output.exists():
        raise FileExistsError(output)
    output.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(prefix=".ashare-benchmark-", dir=output.parent) as scratch:
        staged = Path(scratch) / "selected"
        staged.mkdir()
        with duckdb.connect(config={"threads": "4", "memory_limit": "2GB"}) as db:
            db.execute(f"SET temp_directory = {_sql_path(Path(scratch) / 'spill')}")
            splits = {
                split: draw(db, pool, split, lock[split], lock["test_priority"] if split == "test" else None,
                            staged / f"{split}.parquet", lock["source"]["pool_manifest_sha256"])
                for split in ("calibration", "test")
            }
            if splits["calibration"]["last_effective_target"] >= splits["test"]["first_anchor"]:
                raise ValueError("Calibration labels cross into the test anchor window")
            prior = training_prior(db, pool, lock["training_prior"])
            evaluation_list(db, pool, staged)
        manifest = {
            "schema": lock["schema"], "lock_sha256": file_sha(lock_path), "source": lock["source"],
            "algorithm": "Stratified systematic draw with the frozen M2 quota allocator (80% proportional, "
                         "20% equal across nonempty strata), ordered by date, sector and security. "
                         "Eligibility uses the V3 split and valid-target mask before all outcome joins.",
            "strata": list(STRATA), "order": ORDER,
            "priority": "All calibration rows followed by a nested 1000-row test draw ranked by seeded SHA-256 "
                        "within each stratum. The official test set always contains all 6000 rows.",
            "splits": splits, "training_prior": prior, "duckdb": duckdb.__version__,
            "files_sha256": {p.name: file_sha(p) for p in sorted(staged.iterdir())},
        }
        (staged / "selection.json").write_bytes(json_bytes(manifest))
        staged.rename(output)
    return manifest


def encode(package, output, lock_path, lock):
    from kurumi.cn_efficiency_train import View, prepare_parquet, validate_prepared_recipe

    pool = package / "pool"
    source = output / "selection.json"
    selection = json.loads(source.read_bytes())
    if selection["lock_sha256"] != file_sha(lock_path):
        raise ValueError("Selection belongs to another benchmark lock")
    for name, expected in selection["files_sha256"].items():
        if file_sha(output / name) != expected:
            raise ValueError(f"Changed selection artifact: {name}")
    cfg = json.loads((pool / "training.json").read_bytes())
    if file_sha(pool / "manifest.json") != lock["source"]["pool_manifest_sha256"]:
        raise ValueError("Pool manifest changed since selection")
    if file_sha(package / "tokenizer/tokenizer.json") != lock["model"]["tokenizer_sha256"]:
        raise ValueError("Tokenizer differs from the original GB10 checkpoint")
    cache = output / "native.sqlite"
    if cache.exists():
        view = View(cache)
        manifest = view.manifest
        view.db.close()
    else:
        manifest = prepare_parquet(
            pool, output / "calibration.parquet", output / "test.parquet", cache, package / "tokenizer",
            ("compact",), cfg["max_length"], cfg["native_revision"], lock["encoding_seed"],
            recipe=cfg["input_recipe"], pack_tokens=cfg["pack_tokens"], configuration=cfg,
        )
    validate_prepared_recipe(manifest, cfg)
    expected_views = {segment: selection["files_sha256"][f"{split}.parquet"]
                      for segment, split in (("fit", "calibration"), ("confirm", "test"))}
    if (manifest["provenance"]["date_view_sha256"] != expected_views
            or manifest["counts"] != {"fit": 2000, "confirm": 6000, "distinct_plans": 8000}):
        raise ValueError("Native cache does not contain exactly the locked 8000 originals")
    result = {"selection_sha256": file_sha(source), "native_cache_sha256": file_sha(cache), "native": manifest}
    (output / "input_manifest.json").write_bytes(json_bytes(result))
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("stage", choices=("select", "encode"))
    parser.add_argument("--package", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--lock", required=True, type=Path)
    args = parser.parse_args()
    lock = json.loads(args.lock.read_bytes())
    result = {"select": select, "encode": encode}[args.stage](args.package, args.output, args.lock, lock)
    if args.stage == "select":
        result = {k: {n: v for n, v in s.items() if n != "strata"} for k, s in result["splits"].items()}
    print(json_bytes(result).decode(), end="")


if __name__ == "__main__":
    main()
