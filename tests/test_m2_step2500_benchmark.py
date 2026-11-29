"""Regression checks for matched interim scoring and durable external pauses."""

import json
import sys
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

from run_benchmarks import infer, main, saved_responses  # noqa: E402
from score_ashare_return_benchmark import metrics_rows, paired_rows  # noqa: E402


def test_frequency_uses_same_unscaled_baseline_in_both_comparisons():
    logits = np.log(np.broadcast_to(1 / 7, (3, 3, 7)))
    targets = np.array([[1, -1, 2], [0, 6, 4], [3, 4, -1]])
    weights = np.array([1., 2., 3.])
    states = np.array(["up", "down", "down"])
    months = np.array(["2025-01", "2025-01", "2025-02"])
    probabilities = {("freq", "prior"): logits, ("m2", "raw"): logits, ("m2", "calibrated"): logits}
    rows = list(metrics_rows(probabilities, targets, weights, states))
    comparisons = list(paired_rows(probabilities, targets, weights, states, months, rows,
                                   models=("freq", "m2"), baseline_method="prior"))
    overall = [r for r in comparisons if r["group"] == "all" and r["horizon"] == "all"]
    assert [r["method"] for r in overall] == ["raw", "calibrated"]
    assert all(r["delta_m2_minus_freq"]["j"] == 0 for r in overall)


def test_external_scores_a_complete_dataset_before_pause(tmp_path, monkeypatch):
    monkeypatch.setattr("run_benchmarks.validate_response", lambda row, response: None)
    datasets = {
        key: [{"sample_id": f"{key}:{i}", "request": {"state": str(i)}} for i in range(2)]
        for key in ("a", "b")
    }
    for key in datasets:
        (tmp_path / key).mkdir()
    token = SimpleNamespace(length=17)
    planned = {key: [[token], [token]] for key in datasets}
    seen = []

    def decide(request, plans):
        seen.append(request["state"])
        return {"usage": {"input_tokens": 17, "sequences": 1}}

    decider = SimpleNamespace(decide=decide)
    stop = tmp_path / "stop"
    events = []

    def scored(key):
        events.append(key)
        stop.touch()

    results = {key: {} for key in datasets}
    infer(decider, tmp_path, datasets, planned, results, "cache", on_dataset=scored, stop_file=stop)
    assert events == ["a"]
    assert [len(v) for v in results.values()] == [2, 1]
    reloaded = {key: saved_responses(tmp_path / key, rows, cache_identity="cache") for key, rows in datasets.items()}
    stop.unlink()
    infer(decider, tmp_path, datasets, planned, reloaded, "cache", on_dataset=events.append, stop_file=stop)
    assert [len(v) for v in reloaded.values()] == [2, 2]
    assert len(seen) == 4
    assert len((tmp_path / "a/responses.jsonl").read_text().splitlines()) == 2
    assert json.loads((tmp_path / "b/responses.jsonl").read_text().splitlines()[1])["sample_id"] == "b:1"


def test_interim_evaluation_rejects_training_handoff_receipt(tmp_path, monkeypatch, capsys):
    runtime = tmp_path / "runtime.toml"
    runtime.write_text("[m2]\n", encoding="utf-8")
    monkeypatch.setattr(sys, "argv", [
        "run_benchmarks.py", "run", "--runtime", str(runtime), "--run-id", "m2-step2500-20261129",
        "--interim-receipt", str(tmp_path / "interim.json"), "--handoff-receipt", str(tmp_path / "handoff.json"),
    ])
    with pytest.raises(SystemExit) as error:
        main()
    assert error.value.code == 2
    assert "cannot produce training handoff receipts" in capsys.readouterr().err
