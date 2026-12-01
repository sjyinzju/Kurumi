"""Install a verified staged text revision at the existing release path."""

from __future__ import annotations

import argparse
import os
import shutil
from pathlib import Path

from kurumi.cn_text_sources import file_hash, read_json, write_json
from kurumi.text_input import COMPACT_TEXT_FORMAT


def publish(staged, current, expected, verification, *, check_installed=None):
    staged, current = staged.resolve(), current.resolve()
    if staged.parent != current.parent or not staged.name.startswith(".build-"):
        raise ValueError("Staging must be a .build-* sibling of the current release")
    parent = current.parent.resolve()
    if staged.parent != parent or current.parent != parent or not current.is_dir():
        raise ValueError("Invalid current release directory")
    manifest = read_json(staged / "manifest.json")
    report = read_json(verification)
    actual = file_hash(staged / "manifest.json")
    if report.get("text_version") != manifest["text_version"] or report.get("manifest_sha256") != actual:
        raise ValueError("Staged revision does not match its verification receipt")
    if manifest.get("format") == COMPACT_TEXT_FORMAT:
        content_verified = (manifest.get("dataset_status") == "TEXT_READY" and
                            report.get("compact_full_index_verified") and report.get("migration_retained"))
    else:
        content_verified = report.get("full_text_objects_verified")
    if not report.get("native", {}).get("numerics_choices_and_supervision_identical") or not content_verified:
        raise ValueError("Full offline and training-entry verification required")
    retired = parent / (staged.name + ".replaced")
    if retired.exists() or retired.resolve().parent != parent:
        raise ValueError("Unexpected publication rollback directory")
    lock = current.with_name(current.name + ".publishing")
    with lock.open("x", encoding="utf-8") as stream:
        stream.write(str(os.getpid()))
    readback = None
    try:
        if file_hash(current / "manifest.json") != expected:
            raise ValueError("Current text revision changed during staging")
        for relative, evidence in manifest["files"].items():
            source = (staged / relative).resolve()
            if not source.is_relative_to(staged) or file_hash(source) != evidence["sha256"]:
                raise ValueError(f"Staged file changed: {relative}")
        current.rename(retired)
        try:
            staged.rename(current)
            if file_hash(current / "manifest.json") != actual:
                raise ValueError("Installed manifest differs")
            if check_installed is not None:
                readback = check_installed(current)
        except BaseException:
            if current.exists():
                current.rename(staged)
            retired.rename(current)
            raise
    finally:
        lock.unlink()
    if retired.resolve().parent != parent or retired.name != staged.name + ".replaced":
        raise ValueError("Publication rollback directory escapes the text release root")
    shutil.rmtree(retired)
    receipt = {"path": str(current), "text_version": manifest["text_version"], "manifest_sha256": actual}
    if readback is not None:
        receipt["installed_readback"] = readback
    return receipt


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("staged", "current", "verification", "output"):
        parser.add_argument("--" + name, required=True, type=Path)
    for name in ("numeric", "tokenizer", "m2"):
        parser.add_argument("--" + name, type=Path)
    parser.add_argument("--expected", required=True)
    args = parser.parse_args()
    inputs = (args.numeric, args.tokenizer, args.m2)
    installed = None
    if any(inputs):
        if not all(inputs):
            parser.error("An installed readback requires --numeric, --tokenizer and --m2")
        from check_cn_m3_release import check

        def installed(path):
            return check(args.numeric, path, args.tokenizer, args.m2, publisher_readback=True)

    receipt = publish(args.staged, args.current, args.expected, args.verification, check_installed=installed)
    write_json(args.output, receipt)


if __name__ == "__main__":
    main()
