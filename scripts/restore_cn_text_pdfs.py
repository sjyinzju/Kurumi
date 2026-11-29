"""Textualize owned capture PDFs, verify text receipts, then unlink each PDF."""

import argparse
import gzip
import os
from collections import Counter
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

from kurumi.cn_text_corpus import PDF_CACHE_TAG
from kurumi.cn_text_sources import read_json, sha, write_json
from kurumi.cn_text_store import TextStore


def restore_file(task):
    root, path, store_path, caches, ocr = task
    relative = path.relative_to(root).as_posix()
    if path.resolve() != path or path.is_symlink():
        raise ValueError(f"Refusing to remove a linked archive: {path}")
    store = TextStore(store_path)
    payload = path.read_bytes()
    digest = sha(payload)
    length = len(payload)
    saved = store.original(digest)
    if not saved or (saved["parse_status"] != "ok" and ocr and not saved.get("ocr_pages")):
        cached = None
        for cache in caches:
            candidate = cache / PDF_CACHE_TAG / (digest + ".txt.gz")
            if candidate.is_file():
                try:
                    cached = gzip.decompress(candidate.read_bytes()).decode("utf-8")
                except (OSError, UnicodeError):
                    continue
                if cached:
                    break
        saved = store.register_pdf(payload, cached=cached, ocr=ocr, raw_file_state="pending_deletion")
        if saved["raw_hash"] != digest:
            raise ValueError(f"Original changed during extraction: {path}")
    if saved["body_hash"]:
        store.read(saved["body_hash"])
    elif saved["parse_status"] in {"ok", "partial"}:
        raise ValueError(f"Successful extraction lacks a body: {path}")
    receipt_path = store.original_path(digest)
    saved = saved | {"raw_file_state": "deleted", "former_raw_ref": relative}
    # Verify a durable extraction or gap receipt before removing the original.
    write_json(receipt_path, saved | {"raw_file_state": "pending_deletion"})
    if store.original(digest)["body_hash"] != saved["body_hash"]:
        raise ValueError(f"Original receipt changed during extraction: {path}")
    path.unlink()
    write_json(receipt_path, saved)
    return digest, length, saved["parse_status"], len(saved.get("ocr_pages", ()))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--owned-root", required=True, type=Path)
    parser.add_argument("--store", required=True, type=Path)
    parser.add_argument("--cache", action="append", default=[], type=Path)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--workers", type=int, choices=range(1, 7), default=4)
    parser.add_argument("--tesseract", type=Path)
    parser.add_argument("--tessdata", type=Path)
    args = parser.parse_args()
    root = args.owned_root.resolve()
    store = args.store.resolve()
    store.relative_to(root)
    if not all((root / name).is_dir() for name in ("capture", "round2/capture")):
        parser.error("owned-root must contain the original and current project captures")
    ocr = None
    if args.tesseract:
        ocr = [str(args.tesseract), "stdin", "stdout", "--tessdata-dir", str(args.tessdata),
               "-l", "chi_sim", "--psm", "3"]
        os.environ.setdefault("OMP_THREAD_LIMIT", "1")
    paths = sorted(p for relative in ("capture/raw", "round2/capture/raw")
                   for p in (root / relative).rglob("*.pdf"))
    # Duplicated capture paths for a content hash are processed in sequence by the same worker.
    groups = {}
    for path in paths:
        groups.setdefault(path.stem, []).append(path)
    print(f"Restoring {len(paths):,} PDF files in {len(groups):,} filename groups", flush=True)
    counts = Counter()
    unique = {}
    with ProcessPoolExecutor(max_workers=args.workers) as pool:
        tasks = ((root, group, store, args.cache, ocr) for group in groups.values())
        for number, results in enumerate(pool.map(restore_group, tasks, chunksize=8), 1):
            for digest, length, status, pages in results:
                if digest is None:
                    print(f"Retained for retry: {status}", flush=True)
                    counts["retry_required"] += 1
                    continue
                counts["files_deleted"] += 1
                counts["bytes_released"] += length
                counts[f"files.{status}"] += 1
                unique[digest] = (status, pages)
            if number % 500 == 0:
                print(f"Restored {number:,}/{len(groups):,}: {dict(counts)}", flush=True)
    restored = [read_json(p) for p in store.glob("originals/*/*.json")]
    owned = [r for r in restored if r.get("former_raw_ref") and not (root / r["former_raw_ref"]).exists()]
    for receipt in owned:
        if receipt["raw_file_state"] != "deleted":
            write_json(TextStore(store).original_path(receipt["raw_hash"]), receipt | {"raw_file_state": "deleted"})
    result = dict(counts, total_owned_restored=len(owned),
                  total_owned_bytes_released=sum(r["raw_bytes"] for r in owned),
                  unique_by_status=dict(Counter(r["parse_status"] for r in owned)),
                  ocr_pages=sum(len(r.get("ocr_pages", ())) for r in owned))
    write_json(args.output, result)
    print(result, flush=True)


def restore_group(task):
    root, paths, store, caches, ocr = task
    results = []
    for path in paths:
        try:
            results.append(restore_file((root, path, store, caches, ocr)))
        except (OSError, ValueError) as exc:
            results.append((None, 0, f"{path}: {exc}", 0))
    return results


if __name__ == "__main__":
    main()
