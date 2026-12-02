"""Verify a relocated M3 training bundle and decode native train and validation batches."""

import hashlib
import json
from pathlib import Path
import sys


def digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def verify(root):
    root = root.resolve()
    for line in (root / "SHA256SUMS").read_text(encoding="utf-8").splitlines():
        known, name = line.split("  ", 1)
        path = (root / name).resolve()
        if not path.is_relative_to(root) or not path.is_file() or digest(path) != known:
            raise ValueError(f"Package file differs from its manifest: {name}")
    sys.path[:0] = [str(root / "src"), str(root / "vendor/karpo-decision/src")]
    from kurumi.cn_efficiency_train import View, physical_packs, validate_prepared_recipe

    config = json.loads((root / "training.json").read_text(encoding="utf-8"))
    size = config["pack_tokens"]
    group = config["m3_text"]["group"]
    if group != "GNA":
        raise ValueError("This package must use the joint financial-text condition")
    native = View(root / "native.sqlite")
    try:
        validate_prepared_recipe(native.manifest, config)
        counts = dict(native.db.execute("SELECT segment,count(*) FROM rows GROUP BY segment"))
        if counts != {"fit": 60_000, "confirm": 3_000}:
            raise ValueError(f"Incorrect train/validation original counts: {counts}")
        for phase, batch_size in (("fit", config["originals_per_update"]), ("confirm", 8)):
            first = next(native.rows(phase, batch_size))
            batches = native.batches(first, "compact", size, optimize=True)
            for batch in batches:
                physical_packs(native.decode(batch), size)
        print(json.dumps({"originals": counts, "readback": "native CPU", "group": group}, sort_keys=True))
    finally:
        native.db.close()


if __name__ == "__main__":
    verify(Path(__file__).resolve().parents[1])
