"""Record the completed date census and exact input artifacts for the M3 data round."""

from __future__ import annotations

import argparse
import gzip
import hashlib
import json
from collections import Counter, defaultdict
from datetime import date, timedelta
from pathlib import Path

import duckdb

CHECKED = ("archive_facts_verified", "api_2025_facts", "api_2026_facts")
CATALOGS = tuple("qualified-" + name for name in CHECKED) + (
    "first_party_facts", "qualified-mof_facts", "mof_decisions",
)


def read(path):
    return json.loads(path.read_text(encoding="utf-8-sig"))


def file_digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def date_census(root):
    start, end = date(2024, 12, 1), date(2026, 6, 30)
    dates = {(start + timedelta(days=i)).isoformat() for i in range((end - start).days + 1)}
    seen = {p.stem for p in (root / "api").glob("*.json")}
    if seen != dates:
        raise ValueError(f"API date range differs from expected dates: missing {len(dates-seen)}, extra {len(seen-dates)}")
    whole, by_year = Counter(), defaultdict(Counter)
    nonempty = []
    compressed = 0
    payload_hash = hashlib.sha256()
    for day in sorted(dates):
        receipt = read(root / "api" / f"{day}.json")
        compressed_path = root / "api" / f"{day}.jsonl.gz"
        if receipt["day"] != day or receipt["bytes"] != compressed_path.stat().st_size:
            raise ValueError(f"Date or stored response mismatch on {day}")
        compressed += receipt["bytes"]
        counts = receipt["counts"]
        with gzip.open(compressed_path, "rb") as stream:
            body_rows = sum(1 for _ in stream)
        if body_rows != counts.get("with_body_and_clock", 0):
            raise ValueError(f"Body count does not match the API receipt on {day}")
        payload_hash.update(f"{day} {file_digest(compressed_path)}\n".encode())
        whole.update(counts)
        by_year[day[:4]].update(counts)
        if counts.get("with_body_and_clock"):
            nonempty.append(day)
    return dict(days=len(dates), first=start.isoformat(), last=end.isoformat(), counts=whole,
                by_year=by_year, first_body_day=min(nonempty), last_body_day=max(nonempty),
                days_with_bodies=len(nonempty), compressed_bytes=compressed, payload_sha256=payload_hash.hexdigest())


def candidate_files(root):
    receipts = {}
    with duckdb.connect(config={"threads": "2", "memory_limit": "2GB"}) as con:
        for subdir in CATALOGS:
            parts = sorted((root / subdir).glob("year=*/part.parquet"))
            if not parts:
                raise ValueError(f"No qualified acquisition evidence in {subdir}")
            index = []
            for part in parts:
                index.append(dict(path=part.relative_to(root).as_posix(), sha256=file_digest(part),
                                  bytes=part.stat().st_size))
            grouped = con.execute("""
                SELECT kind,scope,count(*) AS records,sum(len(input_parts)) AS candidate_facts
                FROM read_parquet(?) GROUP BY ALL ORDER BY 1,2
            """, [[str(f) for f in parts]])
            names = [d[0] for d in grouped.description]
            receipts[subdir] = dict(index=index, counts=[dict(zip(names, row, strict=True)) for row in grouped.fetchall()])
    return receipts


def seal(root, baseline, numeric):
    from filter_cn_m3_acquisition import check

    baseline = baseline / "manifest.json"
    markers = ("api-2025-ready", "api-2026-ready", "mof-facts-ready", "historical-recovery-ready")
    if not all((root / marker).is_file() for marker in markers):
        raise ValueError("The acquisition catalogues have not finished")
    api = date_census(root)
    scope_validation = {}
    for source in CHECKED:
        scope_validation[source] = check(root / source, root / ("qualified-" + source), numeric)
    report = dict(
        baseline_version=read(baseline)["text_version"],
        baseline_manifest_sha256=file_digest(baseline),
        api=api,
        archives=read(root / "archive_verified/stats.json"),
        bbt_print_match=read(root / "bbt_verified_origins.json"),
        issued_source_candidates=candidate_files(root),
        api_2025_normalization=read(root / "api_2025_overlay/stats.json"),
        api_2026_normalization=read(root / "api_2026_overlay/stats.json"),
        scope_validation=scope_validation,
        historic_recovery=read(root / "historical-recovery-ready"),
        mof_archives={name: dict(
            (k, v) for k, v in read(root / "mof" / f"mof-{name}.status.json").items()
            if k not in ("directory_failures", "body_failures")
        ) for name in ("zhengcefabu", "zhengcejiedu")},
        freeze_acquisition_before_selection=True,
    )
    dest = root / "acquisition_complete.json"
    tmp = dest.with_suffix(".tmp")
    tmp.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(dest)
    print(report["api"]["days"], report["api"]["counts"], {k: v["counts"] for k, v in report["issued_source_candidates"].items()})


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for arg in ("root", "baseline", "numeric"):
        parser.add_argument("--" + arg, required=True, type=Path)
    args = parser.parse_args()
    seal(args.root, args.baseline, args.numeric)
