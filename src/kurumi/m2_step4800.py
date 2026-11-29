"""Verify the independently received, non-releasing step 4800 M2 snapshot."""

import json
import re
from pathlib import Path
from stat import S_ISREG

from .cn_efficiency_data_v2 import file_sha

MODEL_KEY = "m2_step4800"
RUN_ID = "m2-a1004-20261128T073527Z"
EVAL_RUN_ID = "m2-step4800-20261129"
UPDATE = 4800
CHECKPOINT = "update-004800"
TRAINED_ORIGINALS = 38400
HF_REPO = "sjyinzju/Kurumi-Research"
ARTIFACTS = ("manifest.json", "probe.json", "probe.plan.zlib", "lora.safetensors", "readout.safetensors")
SHA = re.compile(r"[0-9a-f]{64}")
COMMIT = re.compile(r"[0-9a-f]{40}")


def verify_received(receipt_path):
    """Authenticate the exact portable bytes and frozen metadata before evaluation."""
    path = Path(receipt_path)
    if path.is_symlink() or not path.is_file():
        raise ValueError("Expected a regular GB10 step 4800 receipt")
    path = path.resolve()
    run = path.parent
    receipt = json.loads(path.read_bytes())
    expected = {
        "artifact_kind": "kurumi-m2-interim-eval-receipt",
        "train_run_id": RUN_ID,
        "update": UPDATE,
        "checkpoint": CHECKPOINT,
        "received_verified": True,
        "release_authorized": False,
    }
    hf_commit = receipt.get("hf_commit", "")
    meta_sha = receipt.get("checkpoint_meta_sha256", "")
    if (any(type(receipt.get(key)) is not type(value) or receipt[key] != value for key, value in expected.items())
            or receipt["destination"] != str(run) or receipt.get("hf_repo_id") != HF_REPO
            or not isinstance(hf_commit, str) or not COMMIT.fullmatch(hf_commit)
            or not isinstance(meta_sha, str) or not SHA.fullmatch(meta_sha)):
        raise ValueError("GB10 receipt differs from the exact, independent step 4800 transfer")
    files = receipt["files_sha256"]
    names = [f"model/{name}" for name in ARTIFACTS]
    if receipt.get("ready_sha256") != files.get("READY.json") or not files.get("READY.json"):
        raise ValueError("GB10 receipt lacks the closed step 4800 milestone marker")
    sizes = {}
    for name in ("READY.json", *names):
        artifact = run / name
        stat = artifact.lstat()
        expected_sha = files.get(name)
        if (not S_ISREG(stat.st_mode) or stat.st_mode & 0o222 or artifact.resolve() != artifact
                or not isinstance(expected_sha, str) or not SHA.fullmatch(expected_sha)
                or stat.st_size <= 0 or file_sha(artifact) != expected_sha):
            raise ValueError(f"GB10 step 4800 file differs or is unsealed: {name}")
        sizes[name] = stat.st_size
    manifest = run / "model" / "manifest.json"
    manifest_sha = files["model/manifest.json"]
    if receipt.get("model_manifest_sha256") != manifest_sha:
        raise ValueError("Expected the verified step 4800 manifest digest")
    model = json.loads(manifest.read_bytes())
    identity = model["identity"]
    trained = model["update"] * identity["execution"]["optimization"]["global_originals_per_update"]
    if (model["state"], model["artifact_kind"], model["train_run_id"], model["checkpoint"], model["update"],
            identity["artifact_role"], trained) != (
        "FROZEN", "kurumi-cn-m2", RUN_ID, CHECKPOINT, UPDATE, "FORMAL", TRAINED_ORIGINALS,
    ):
        raise ValueError("Snapshot does not record the exact formal 38,400-original training boundary")
    weights = {key: files[f"model/{key}.safetensors"] for key in ("lora", "readout")}
    if model["weights"] != {
        key: {"path": f"{key}.safetensors", "sha256": sha, "bytes": sizes[f"model/{key}.safetensors"]}
        for key, sha in weights.items()
    }:
        raise ValueError("Step 4800 manifest must identify complete M2 LoRA and Readout")
    return manifest, expected | {
        "model_manifest_sha256": manifest_sha,
        "trained_originals": trained,
        "weights_sha256": weights,
        "probe_sha256": {name: files[f"model/{name}"] for name in ("probe.json", "probe.plan.zlib")},
        "receipt_sha256": file_sha(path),
        "training_code_commit": identity["code_commit"],
        "checkpoint_meta_sha256": meta_sha,
        "hf_repo_id": HF_REPO,
        "hf_commit": hf_commit,
    }
