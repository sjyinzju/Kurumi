"""Identity contract for the immutable interim M2 evaluation snapshot."""

import json
from pathlib import Path

from .cn_efficiency_data_v2 import file_sha

MODEL_KEY = "m2_step2500"
RUN_ID = "m2-a1004-20261128T073527Z"
UPDATE = 2500
CHECKPOINT = "update-002500"
TRAINED_ORIGINALS = 20000
MANIFEST_SHA256 = "4c904364fe272dc0db3df2b054d01df43c052ac749cef1d5908aec0de31cb366"
WEIGHTS_SHA256 = {
    "lora": "26db1252feba924b4f822626bc566577565e30a19ebee58ee937e1c299394576",
    "readout": "7425d3804cd5f7af4585b65d0bd350554896319f6d308e13e3cbcdadbbd4ffcd",
}
PROBE_SHA256 = {
    "probe.json": "7802e5fbde2cfa73735d125c2fd024d23114cf1ee7009eac1446fe0ba891cb49",
    "probe.plan.zlib": "9950dd73a3df0ebedbf9e8e3a1d4539da5a759e19ed3e74886e2373b0c6c1306",
}


def verify_received(receipt_path):
    """Accept only the received step 2500 snapshot and its original weight layout."""
    receipt_path = Path(receipt_path).resolve()
    receipt = json.loads(receipt_path.read_bytes())
    folder = receipt_path.parent
    expected = {
        "artifact_kind": "kurumi-m2-interim-eval-receipt", "train_run_id": RUN_ID,
        "update": UPDATE, "checkpoint": CHECKPOINT, "model_manifest_sha256": MANIFEST_SHA256,
        "received_verified": True,
    }
    if any(receipt.get(k) != value for k, value in expected.items()) or Path(receipt["destination"]).resolve() != folder:
        raise ValueError("Expected the GB10 receipt for the immutable step 2500 export")
    files = {"manifest.json": MANIFEST_SHA256, **PROBE_SHA256,
             **{f"{key}.safetensors": value for key, value in WEIGHTS_SHA256.items()}}
    for name, sha in files.items():
        path = folder / "model" / name
        if (receipt["files_sha256"].get(f"model/{name}") != sha or path.stat().st_mode & 0o222
                or file_sha(path) != sha):
            raise ValueError(f"Changed or unsealed step 2500 file: {path}")
    manifest = folder / "model/manifest.json"
    model = json.loads(manifest.read_bytes())
    identity = model["identity"]
    trained = model["update"] * identity["execution"]["optimization"]["global_originals_per_update"]
    if (model["state"], model["artifact_kind"], model["train_run_id"], model["checkpoint"], model["update"],
            identity["artifact_role"], trained) != (
        "FROZEN", "kurumi-cn-m2", RUN_ID, CHECKPOINT, UPDATE, "FORMAL", TRAINED_ORIGINALS
    ):
        raise ValueError("Snapshot metadata disagrees with the locked training boundary")
    if {k: (v["path"], v["sha256"]) for k, v in model["weights"].items()} != {
        k: (f"{k}.safetensors", sha) for k, sha in WEIGHTS_SHA256.items()
    }:
        raise ValueError("Snapshot must contain one complete M2 adapter and Readout")
    return manifest, expected | {
        "trained_originals": trained, "weights_sha256": WEIGHTS_SHA256, "probe_sha256": PROBE_SHA256,
        "receipt_sha256": file_sha(receipt_path), "training_code_commit": identity["code_commit"],
    }
