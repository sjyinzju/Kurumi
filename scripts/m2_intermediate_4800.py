"""Mirror one sealed intermediate M2 model through a pinned private HF commit."""

import argparse
import math
import os
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

from m2_hf_artifacts import (
    COMMIT,
    ENDPOINT,
    MODEL_FILES,
    REPO,
    SHA256,
    atomic_bytes,
    atomic_json,
    client,
    digests,
    hashes_bytes,
    now,
    publish_relative,
    read_hashes,
    read_json,
    read_token,
    run_prefix,
    same_run_path,
    use_relay,
)

UPDATE = 4800
CHECKPOINT = "update-004800"
STEP_DIR = "step-00004800"
MODEL = {f"model/{name}" for name in MODEL_FILES}
FILES = MODEL | {"READY.json"}


def prefix(run_id):
    return f"{run_prefix(run_id)}/milestones/{STEP_DIR}"


def inspect_payload(root, run_id):
    paths = {name: same_run_path(root, name) for name in sorted(FILES)}
    identities = {name: digests(path) for name, path in paths.items()}
    ready = read_json(paths["READY.json"])
    if (ready["run_id"] != run_id or type(ready["step"]) is not int or ready["step"] != UPDATE
            or ready["state"] != "INTERMEDIATE_READY" or ready["release_authorized"] is not False
            or not SHA256.fullmatch(ready["checkpoint_meta_sha256"])
            or ready["files_sha256"] != {name: identities[name][1] for name in MODEL}
            or ready["model_manifest_sha256"] != identities["model/manifest.json"][1]):
        raise ValueError("Intermediate READY identity or file checksums differ")
    manifest = read_json(paths["model/manifest.json"])
    if ((manifest["artifact_kind"], manifest["state"], manifest["train_run_id"], manifest["update"],
         manifest["checkpoint"], manifest["identity"]["artifact_role"], manifest["identity"]["train_run_id"]) != (
            "kurumi-cn-m2", "FROZEN", run_id, UPDATE, CHECKPOINT, "FORMAL", run_id,
    ) or manifest["weights"].keys() != {"lora", "readout"}):
        raise ValueError("Frozen model does not originate from the designated intermediate update")
    for name, weight in manifest["weights"].items():
        size, digest, _ = identities[f"model/{name}.safetensors"]
        if (weight["path"], weight["bytes"], weight["sha256"]) != (f"{name}.safetensors", size, digest):
            raise ValueError("Frozen manifest references a different weight object")
    probe = read_json(paths["model/probe.json"])
    probabilities = probe["probabilities"]
    if (not probe.get("sample_id") or len(probabilities) != 3
            or any(len(row) != 7 or any(type(p) not in (int, float) or not math.isfinite(p) or not 0 <= p <= 1 for p in row)
                   or not math.isclose(sum(row), 1, abs_tol=1e-5) for row in probabilities)
            or not identities["model/probe.plan.zlib"][0]):
        raise ValueError("Intermediate fixed-input prediction witness is malformed")
    return ready, paths, identities


def publication_record(run_id, commit, ready, identities):
    return {
        "train_run_id": run_id, "update": UPDATE, "checkpoint": CHECKPOINT,
        "model_manifest_sha256": ready["model_manifest_sha256"],
        "checkpoint_meta_sha256": ready["checkpoint_meta_sha256"],
        "ready_sha256": identities["READY.json"][1],
        "sha256sums_sha256": identities["SHA256SUMS"][1],
        "files_sha256": {name: identities[name][1] for name in sorted(FILES)},
        "release_authorized": False, "hf_repo_id": REPO, "hf_commit": commit,
    }


def publish(args):
    ready, files, identities = inspect_payload(args.source, args.run_id)
    if ready["checkpoint_meta_sha256"] != args.checkpoint_meta_sha256:
        raise ValueError("Intermediate model does not match the independently observed step-4800 checkpoint metadata")
    checksum = args.receipt.with_name("intermediate-4800.SHA256SUMS")
    atomic_bytes(checksum, hashes_bytes(identities))
    files["SHA256SUMS"], identities["SHA256SUMS"] = checksum, digests(checksum)
    api = client(args)
    info = api.repo_info(REPO, repo_type="model")
    if info.private is not True:
        raise ValueError("The intermediate destination must be the existing private HF repository")
    commit = publish_relative(api, prefix(args.run_id), files, identities, f"Archive {args.run_id} intermediate step 4800")
    atomic_json(args.receipt, publication_record(args.run_id, commit, ready, identities) | {
        "artifact_kind": "kurumi-m2-interim-publication", "published_at": now(),
    })


def receive(args):
    from huggingface_hub import snapshot_download

    destination = args.destination.resolve()
    if not destination.is_dir() or args.receipt.resolve() != destination / "gb10_stage_received.json":
        raise ValueError("Use the designated isolated GB10 run directory and intermediate receipt")
    if (not COMMIT.fullmatch(args.commit) or not SHA256.fullmatch(args.manifest_sha256)
            or not SHA256.fullmatch(args.ready_sha256) or not SHA256.fullmatch(args.sha256sums_sha256)):
        raise ValueError("A pinned HF revision and all three content identities are required")
    if args.receipt.is_file():
        existing = read_json(args.receipt)
        if (existing["hf_commit"], existing["model_manifest_sha256"], existing["ready_sha256"]) != (
                args.commit, args.manifest_sha256, args.ready_sha256):
            raise ValueError("An existing intermediate receipt binds a different model")
    repo_path = prefix(args.run_id)
    with TemporaryDirectory(prefix=".intermediate-4800-", dir=destination) as temporary:
        scratch = Path(temporary)
        snapshot_download(REPO, repo_type="model", revision=args.commit, local_dir=scratch,
                          allow_patterns=[f"{repo_path}/{name}" for name in sorted(FILES | {"SHA256SUMS"})],
                          token=read_token(args.token_file), endpoint=ENDPOINT)
        materialized = scratch / repo_path
        ready, files, identities = inspect_payload(materialized, args.run_id)
        checksum = same_run_path(materialized, "SHA256SUMS")
        identities["SHA256SUMS"] = digests(checksum)
        if (read_hashes(checksum) != {name: identities[name][1] for name in FILES}
                or identities["SHA256SUMS"][1] != args.sha256sums_sha256
                or identities["READY.json"][1] != args.ready_sha256
                or ready["model_manifest_sha256"] != args.manifest_sha256):
            raise ValueError("Downloaded intermediate model differs from the pinned publication")
        for path in files.values():
            path.chmod(0o444)
        checksum.chmod(0o444)
        model = destination / "model"
        if model.exists():
            if {path.name for path in model.iterdir()} != MODEL_FILES:
                raise ValueError("Existing GB10 model directory is not the designated intermediate bundle")
            for name in MODEL:
                if digests(same_run_path(destination, name)) != identities[name]:
                    raise ValueError("Existing GB10 intermediate model conflicts with the HF revision")
                (destination / name).chmod(0o444)
        else:
            (materialized / "model").rename(model)
        for name, source in (("READY.json", files["READY.json"]), ("SHA256SUMS", checksum)):
            target = destination / name
            if target.exists():
                if digests(same_run_path(destination, name)) != identities[name]:
                    raise ValueError("Existing GB10 intermediate marker conflicts with the HF revision")
            else:
                os.replace(source, target)
            target.chmod(0o444)
        atomic_json(args.receipt, publication_record(args.run_id, args.commit, ready, identities) | {
            "artifact_kind": "kurumi-m2-interim-eval-receipt", "destination": str(destination),
            "received_verified": True, "received_at": now(),
        })


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    actions = parser.add_subparsers(dest="mode", required=True)
    for mode, handler in (("publish", publish), ("receive", receive)):
        action = actions.add_parser(mode)
        action.set_defaults(handler=handler)
        action.add_argument("--run-id", required=True)
        action.add_argument("--receipt", required=True, type=Path)
        action.add_argument("--token-file", type=Path)
        action.add_argument("--proxy-file", type=Path)
        if mode == "publish":
            action.add_argument("--source", type=Path, required=True)
            action.add_argument("--checkpoint-meta-sha256", required=True)
        else:
            action.add_argument("--destination", type=Path, required=True)
            for name in ("commit", "manifest-sha256", "ready-sha256", "sha256sums-sha256"):
                action.add_argument(f"--{name}", required=True)
    args = parser.parse_args()
    try:
        if args.proxy_file:
            use_relay(args.proxy_file)
        args.handler(args)
    except (OSError, ValueError, KeyError) as error:
        print(f"{type(error).__name__}: {error}", file=sys.stderr)
        return 1
    except Exception as error:
        status = getattr(getattr(error, "response", None), "status_code", None)
        print(f"{type(error).__name__} HTTP {status}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
