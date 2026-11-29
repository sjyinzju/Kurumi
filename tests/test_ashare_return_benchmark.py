"""Regression checks for masked, weighted calibration and matched scoring."""

import sys
from pathlib import Path

import numpy as np
from scipy.special import log_softmax

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

from score_ashare_return_benchmark import (  # noqa: E402
    direction_probabilities,
    fit_temperatures,
    mcc,
    metrics,
    metrics_rows,
    paired_rows,
)


def test_temperature_fit_recovers_known_scale_with_mask():
    fractions = np.array([1, 2, 3, 4, 5, 6, 7])
    prob = fractions / fractions.sum()
    labels = np.repeat(np.arange(7), fractions)
    targets = np.broadcast_to(np.tile(labels, 2)[:, None], (2 * len(labels), 3)).copy()
    targets[len(labels):, 1] = -1
    logits = np.broadcast_to(2.5 * np.log(prob), (*targets.shape, 7))
    weights = np.tile([1.0, 2.0], (len(labels), 1)).T.ravel()
    fit = fit_temperatures(logits, targets, weights)
    assert fit["5"]["valid_calibration_targets"] == len(labels)
    assert np.allclose([item["temperature"] for item in fit.values()], 2.5, atol=1e-6)
    assert all(row["nll_calibrated"] < row["nll_raw"] for row in fit.values())


def test_metrics_split_each_originals_weight_across_active_targets():
    logits = np.zeros((2, 3, 7))
    logits[0, 0, 0] = -3.0
    logits[1, 0, 1] = 4.0
    targets = np.array([[0, -1, -1], [1, 2, 4]])
    weights = np.array([3.0, 1.0])
    log_prob = log_softmax(logits, axis=-1)
    result = metrics(log_prob, targets, weights)
    expected = 0.75 * -log_prob[0, 0, 0] + 0.25 * -np.mean([log_prob[1, i, y] for i, y in enumerate(targets[1])])
    assert np.isclose(result["nll"], expected)
    assert result["targets"] == 4
    assert result["weight_sum"] == 4
    horizon = metrics(log_prob, targets, weights, horizon=1)
    assert horizon["targets"] == 1
    assert horizon["originals"] == 1
    assert horizon["weight_sum"] == 1


def test_direction_uses_collapsed_probabilities_and_multiclass_mcc():
    prob = np.array([0.10, 0.10, 0.06, 0.24, 0.14, 0.16, 0.20])
    assert prob.argmax() == 3
    assert direction_probabilities(prob).argmax() == 2
    targets = np.arange(7)
    weights = np.arange(1, 8)
    assert mcc(targets, targets, weights, 7) == 1.0
    assert mcc(targets, np.zeros_like(targets), weights, 7) == 0.0


def test_frozen_lora_exposes_original_projection_width():
    import torch

    from kurumi.m1_model import LoRALinear

    base = torch.nn.Linear(4, 8, bias=False, dtype=torch.bfloat16)
    wrapped = LoRALinear(base, rank=2, alpha=4)
    assert wrapped.out_features == base.out_features


def test_paired_metrics_keep_identical_valid_horizons_and_months():
    lp = np.log(np.broadcast_to(1 / 7, (3, 3, 7)))
    variant = {(key, mode): lp for key in ("m0", "m1") for mode in ("raw", "calibrated")}
    targets = np.array([[0, -1, -1], [6, 6, 6], [0, 6, -1]])
    weights = np.array([2.0, 1.0, 3.0])
    states = np.array(["up", "up", "down"])
    months = np.array(["2025-01", "2025-02", "2025-02"])
    rows = list(metrics_rows(variant, targets, weights, states))
    results = list(paired_rows(variant, targets, weights, states, months, rows))
    by_key = {(r["group"], r["horizon"], r["method"]): r for r in results}
    assert by_key["all", "all", "raw"]["targets"] == 6
    assert by_key["all", "all", "raw"]["j_month_bootstrap_95"] == [0.0, 0.0]
    assert by_key["all", "20", "raw"]["targets"] == 1
    assert by_key["all", "20", "raw"]["j_month_bootstrap_95"] is None
    assert by_key["down", "20", "raw"]["targets"] == 0
