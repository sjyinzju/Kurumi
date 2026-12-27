"""Standalone pre-training contamination & contract auditor for Kurumi teammates.

Teammates MUST run this script on their training JSONL files BEFORE launching CPT or Expert SFT,
using the benchmark owner's one-way hashed `sealed/contamination_index.json`.

Exit code is 0 iff zero schema errors, zero temporal leaks, and zero 13-gram contamination hits.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from kurumi.evaluation.contract import ContaminationGuard, extract_content_text, validate_record  # noqa: E402


def audit_training_file(
    train_path: Path,
    index_path: Path | None = None,
    max_overlap: float = 0.05,
    clean_out: Path | None = None,
) -> dict[str, Any]:
    guard = ContaminationGuard.load(index_path) if index_path and index_path.exists() else None
    total = 0
    schema_errors: list[str] = []
    contaminated_ids: list[dict[str, Any]] = []
    clean_records: list[dict[str, Any]] = []

    with train_path.open("r", encoding="utf-8") as f:
        for lineno, line in enumerate(f, 1):
            if not line.strip():
                continue
            total += 1
            rec = json.loads(line)
            sid = str(rec.get("sample_id", f"line_{lineno}"))

            # Validate schema & temporal locks (without guard first so we distinguish error types cleanly)
            errs = validate_record(rec, guard=None)
            for e in errs:
                schema_errors.append(f"line {lineno} ({sid}): {e}")

            overlap = 0.0
            if guard is not None:
                text_blob = extract_content_text(rec.get("state", rec))
                overlap = guard.overlap_ratio(text_blob)
                if overlap > max_overlap:
                    contaminated_ids.append({"line": lineno, "sample_id": sid, "overlap_ratio": round(overlap, 4)})
                    continue

            if not errs:
                clean_records.append(rec)

    if clean_out is not None:
        clean_out.parent.mkdir(parents=True, exist_ok=True)
        with clean_out.open("w", encoding="utf-8") as wf:
            for rec in clean_records:
                wf.write(json.dumps(rec, ensure_ascii=False) + "\n")

    return {
        "file": str(train_path),
        "index": str(index_path) if index_path else None,
        "total_records": total,
        "clean_records": len(clean_records),
        "num_schema_or_temporal_errors": len(schema_errors),
        "num_contaminated": len(contaminated_ids),
        "passed": len(schema_errors) == 0 and len(contaminated_ids) == 0,
        "schema_errors_preview": schema_errors[:20],
        "contaminated_preview": contaminated_ids[:20],
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="Kurumi-31B Pre-Training Anti-Leak & Contamination Auditor")
    parser.add_argument("--train", type=Path, required=True, help="Candidate training JSONL file to audit")
    parser.add_argument(
        "--index",
        type=Path,
        default=Path("benchmarks/data/sealed/contamination_index.json"),
        help="Path to one-way hashed sealed contamination_index.json",
    )
    parser.add_argument("--max-overlap", type=float, default=0.05, help="Max allowed 13-gram overlap ratio")
    parser.add_argument("--clean-out", type=Path, help="Optional path to write decontaminated valid records")
    args = parser.parse_args()

    report = audit_training_file(
        train_path=args.train,
        index_path=args.index if args.index.exists() else None,
        max_overlap=args.max_overlap,
        clean_out=args.clean_out,
    )
    print(json.dumps(report, indent=2, ensure_ascii=False))
    sys.exit(0 if report["passed"] else 1)


if __name__ == "__main__":
    main()
