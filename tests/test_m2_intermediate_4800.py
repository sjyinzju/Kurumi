import json
import shutil
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest


@pytest.fixture
def payload(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "scripts"))
    import m2_intermediate_4800 as stage

    model = tmp_path / "model"
    model.mkdir()

    def write(name, value):
        (tmp_path / name).write_text(json.dumps(value), encoding="utf-8")

    weights = {}
    for name in ("lora", "readout"):
        path = model / f"{name}.safetensors"
        path.write_bytes(name.encode())
        size, digest, _ = stage.digests(path)
        weights[name] = {"path": path.name, "bytes": size, "sha256": digest}
    write("model/manifest.json", {"artifact_kind": "kurumi-cn-m2", "state": "FROZEN", "train_run_id": "test-run",
                                  "update": 4800, "checkpoint": "update-004800", "weights": weights,
                                  "identity": {"artifact_role": "FORMAL", "train_run_id": "test-run"}})
    write("model/probe.json", {"sample_id": "probe", "probabilities": [[1 / 7] * 7 for _ in range(3)]})
    (model / "probe.plan.zlib").write_bytes(b"plan")
    hashes = {name: stage.digests(tmp_path / name)[1] for name in stage.MODEL}
    write("READY.json", {"run_id": "test-run", "step": 4800, "state": "INTERMEDIATE_READY", "release_authorized": False,
                         "checkpoint_meta_sha256": "a" * 64, "model_manifest_sha256": hashes["model/manifest.json"],
                         "files_sha256": hashes})
    return stage, tmp_path


def test_intermediate_receipt_is_constrained_to_exact_scope(payload):
    stage, path = payload
    ready, _, identities = stage.inspect_payload(path, "test-run")
    identities["SHA256SUMS"] = (10, "b" * 64, "c" * 40)
    record = stage.publication_record("test-run", "d" * 40, ready, identities)
    assert set(record["files_sha256"]) == stage.MODEL | {"READY.json"}
    assert stage.prefix("test-run") == "m2/test-run/milestones/step-00004800"
    assert record["release_authorized"] is False
    assert not (path / "COMPLETE.json").exists()


def test_changed_intermediate_weight_is_rejected(payload):
    stage, path = payload
    (path / "model/lora.safetensors").write_bytes(b"changed")
    with pytest.raises(ValueError, match="READY identity or file checksums"):
        stage.inspect_payload(path, "test-run")


def test_intermediate_checkpoint_mismatch_fails_before_hf(payload, monkeypatch):
    stage, path = payload
    monkeypatch.setattr(stage, "client", lambda _: pytest.fail("HF client should not be reached"))
    args = SimpleNamespace(source=path, run_id="test-run", checkpoint_meta_sha256="b" * 64)
    with pytest.raises(ValueError, match="observed step-4800 checkpoint metadata"):
        stage.publish(args)


def test_verified_independent_receive_installs_only_its_own_model(payload, monkeypatch):
    stage, path = payload
    _, _, identities = stage.inspect_payload(path, "test-run")
    checksum = path / "SHA256SUMS"
    checksum.write_bytes(stage.hashes_bytes(identities))
    destination = path / "gb10-run"
    destination.mkdir()
    (destination / "existing-benchmark-input").touch()
    repo_prefix = stage.prefix("test-run")

    def snapshot_download(repo, *, revision, local_dir, allow_patterns, **options):
        assert repo == stage.REPO and revision == "a" * 40
        assert set(allow_patterns) == {f"{repo_prefix}/{name}" for name in stage.FILES | {"SHA256SUMS"}}
        remote = local_dir / repo_prefix
        for name in stage.FILES | {"SHA256SUMS"}:
            target = remote / name
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(path / name, target)

    monkeypatch.setitem(sys.modules, "huggingface_hub", SimpleNamespace(snapshot_download=snapshot_download))
    monkeypatch.setattr(stage, "read_token", lambda _: "synthetic-test-only")
    args = SimpleNamespace(destination=destination, receipt=destination / "gb10_stage_received.json",
                           commit="a" * 40, manifest_sha256=identities["model/manifest.json"][1],
                           ready_sha256=identities["READY.json"][1], sha256sums_sha256=stage.digests(checksum)[1],
                           run_id="test-run", token_file=None)
    stage.receive(args)
    saved = stage.read_json(args.receipt)
    assert saved["received_verified"] is True and saved["release_authorized"] is False
    assert saved["artifact_kind"] == "kurumi-m2-interim-eval-receipt"
    assert (destination / "existing-benchmark-input").is_file()
    assert (destination / "model/manifest.json").stat().st_mode & 0o222 == 0
    assert not (destination / "COMPLETE.json").exists()
