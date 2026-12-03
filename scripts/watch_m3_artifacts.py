#!/usr/bin/env python
"""Back up M3 recovery state locally and publish immutable stage weights to the M3 branch."""

import argparse
import json
import re
import shutil
import time
from pathlib import Path, PurePosixPath

from huggingface_hub import HfApi
from m2_checkpoint_spool import copy_file, inspect_source
from m2_handoff import exclusive, transient_hf_token
from m2_hf_artifacts import REPO, atomic_json, digests, now, publish
from m2_hf_ssh_relay import ssh_helper

STAGES = {"step-00002500": 20_000, "step-00004800": 38_400, "step-00007500": 60_000}


def fetch(client, source, spool, run_id, operation):
    files = inspect_source(client, source, run_id, operation)
    with client.open_sftp() as sftp:
        sftp.get_channel().settimeout(120)
        for name, identity in files.items():
            copy_file(sftp, str(source / name), spool / name, identity)
    return files


def publish_stage(api, config, spool, step, files, base_provenance):
    run_id, branch = config["run_id"], config["hf_branch"]
    root = spool / "milestones" / step
    ready = json.loads((root / "READY.json").read_bytes())
    if (ready["state"] != "STAGE_READY" or ready["run_id"] != run_id
            or ready["step"] != int(step[5:]) or ready["training_originals"] != STAGES[step]
            or ready["data_revision"] != config["data_release"]):
        raise ValueError("M3 milestone differs from the authorized run, cohort or stage")
    for name, expected in ready["files_sha256"].items():
        if files[f"milestones/{step}/{name}"]["sha256"] != expected:
            raise ValueError(f"Milestone member differs from its READY marker: {name}")
    model = root / "model"
    manifest = json.loads((model / "manifest.json").read_bytes())
    if (manifest["artifact_kind"] != "kurumi-cn-m3" or manifest["identity"]["code_commit"] != config["code_commit"]
            or manifest["train_run_id"] != run_id or manifest["update"] != ready["step"]
            or digests(model / "manifest.json")[1] != ready["model_manifest_sha256"]):
        raise ValueError("Portable M3 weights do not match the requested code and milestone")
    if digests(base_provenance)[1] != manifest["identity"]["base_provenance"]:
        raise ValueError("The checkpoint requires a different pinned base provenance manifest")
    metadata = {key: ready[key] for key in ("run_id", "step", "training_originals", "data_revision",
                                            "effective_tokens", "model_manifest_sha256")}
    metadata.update(repo=REPO, branch=branch, code_commit=config["code_commit"], base_revision=manifest["identity"]["base_revision"])
    atomic_json(root / "stage.json", metadata)
    (root / "README.md").write_text(
        f"# Kurumi M3 {step}\n\n"
        f"Run `{run_id}` trained on {metadata['training_originals']:,} originals from "
        f"`{metadata['data_revision']}` using GNA.\n\n"
        f"Load MachinePulseAI/karpo-decision-31B at revision `{metadata['base_revision']}` "
        f"with Karpo native source revision `{manifest['identity']['native_revision']}`. "
        "Use `kurumi.cn_efficiency_m2.load_frozen_m2(base_dir, provenance, manifest, device, stage='m3')` "
        "with the base provenance and manifest in this directory. The exported parameters already include "
        "the learned M1 initialization. Apply them one time on the fixed base.\n",
        encoding="utf-8", newline="\n",
    )
    prefix = f"m3/{run_id}/{step}"
    allowed = {name: model / name for name in ("manifest.json", "lora.safetensors", "readout.safetensors")}
    allowed.update({name: root / name for name in ("stage.json", "README.md")})
    allowed["base-model-manifest.json"] = base_provenance
    payload = {f"{prefix}/{name}": str(path) for name, path in allowed.items()}
    signatures = {name: digests(Path(path)) for name, path in payload.items()}
    commit = publish(api, payload, signatures, f"Publish Kurumi M3 {run_id} {step}", revision=branch)
    return metadata | {"model_commit": commit, "path": prefix, "verified_utc": now()}


def backup_recovery(client, source, spool, run_id, steps):
    if not steps:
        return
    retained = steps[-2:]
    for step in retained:
        receipt = spool / "recovery-receipts" / f"{step}.json"
        if not receipt.is_file():
            files = fetch(client, source, spool, run_id, step)
            atomic_json(receipt, {"run_id": run_id, "step": step, "files": files, "verified_utc": now()})
    parent = (spool / "checkpoints").resolve()
    if not parent.is_relative_to(spool):
        raise ValueError("Recovery directory resolves outside the private spool")
    for folder in parent.glob("step-*"):
        if (re.fullmatch(r"step-[0-9]{8}", folder.name) and folder.is_dir() and
                not folder.is_symlink() and folder.resolve().parent == parent and folder.name < retained[0]):
            shutil.rmtree(folder)


def watch(args, config, api):
    run_id = config["run_id"]
    spool = args.spool.resolve()
    source = PurePosixPath(config["instance_root"]) / "runs" / "m3" / run_id
    connect = ssh_helper(args.ssh_helper).a100_client
    receipts = spool / "stage-receipts"
    while True:
        try:
            with connect() as client:
                while True:
                    scan = inspect_source(client, source, run_id, "scan")
                    progress = scan.get("progress")
                    progress_path = spool / "progress.json"
                    if progress and (not progress_path.is_file()
                                     or json.loads(progress_path.read_bytes())["step"] != progress["step"]):
                        atomic_json(progress_path, {"run_id": run_id, "observed_utc": now(), **progress})
                    for step in scan["milestones"]:
                        receipt = receipts / f"{step}.json"
                        if step not in STAGES:
                            raise ValueError(f"Unexpected M3 stage {step}")
                        if not receipt.is_file():
                            files = fetch(client, source, spool, run_id, f"milestone:{step}")
                            record = publish_stage(api, config, spool, step, files, args.base_provenance)
                            atomic_json(receipt, record)
                            print(f"{now()} {step} published {record['model_commit']}", flush=True)
                    backup_recovery(client, source, spool, run_id, scan["steps"])
                    if scan["seal"] and all((receipts / f"{step}.json").is_file() for step in STAGES):
                        final = next(reversed(STAGES))
                        if (scan["seal"]["training_originals"], scan["seal"]["effective_tokens"]) != (60000, 234723358):
                            raise ValueError("Training seal does not contain the requested full M3 pass")
                        files = fetch(client, source, spool, run_id, "final")
                        recovery = json.loads((spool / "recovery-receipts" / f"{final}.json").read_bytes())
                        atomic_json(spool / "TRAINING_COMPLETE.json", scan["seal"])
                        atomic_json(spool / "OFFSITE_VERIFIED.json", {
                            "run_id": run_id, "final_recovery": recovery, "files": files, "verified_utc": now(),
                            "stage_commits": {step: json.loads((receipts / f"{step}.json").read_bytes())["model_commit"]
                                              for step in STAGES},
                        })
                        print(f"{now()} final training products and recovery verified offsite", flush=True)
                        return
                    time.sleep(30)
        except Exception as exc:
            response = getattr(exc, "response", None)
            detail = getattr(response, "status_code", None) if response is not None else str(exc).splitlines()[0][:180]
            print(f"{now()} stage sync paused after {type(exc).__name__}: {detail}", flush=True)
        time.sleep(30)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("run-record", "spool", "ssh-helper", "token-source", "base-provenance"):
        parser.add_argument(f"--{name}", type=Path, required=True)
    args = parser.parse_args()
    config = json.loads(args.run_record.read_bytes())
    if (not re.fullmatch(r"m3-a1004-[0-9]{8}T[0-9]{6}Z", config["run_id"])
            or config["hf_repo"] != REPO or config["hf_branch"] != "m3"):
        raise ValueError("Expected the dedicated Kurumi M3 branch and run")
    token = transient_hf_token({"hf_token_source": str(args.token_source)}, "archive-benchmark").strip()
    api = HfApi(token=token)
    args.spool.mkdir(parents=True, exist_ok=True)
    with exclusive(args.spool / "watch.lock"):
        watch(args, config, api)


if __name__ == "__main__":
    main()
