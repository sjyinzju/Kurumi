"""Shallow Numerical Baseline (G0) & Uniform-Prior Floor for Kurumi Benchmark.

Implements the pure-numerical baseline `G0` from `kurumi_benchmark_plan.md` Section 4:
  - Trains STRICTLY on `dist/train/{return,risk,asset_selection}.jsonl` (<= 2025-02-28)
    using ONLY `state["numeric_features"]`.
  - Uses LightGBM if installed; otherwise uses a deterministic pure-Python L2-regularized
    Multinomial Softmax model (cross-entropy against HL-Gauss soft targets, z-score scaler
    fitted strictly on train).
  - Predicts blind `sealed/calib_inputs/*.jsonl` and `sealed/test_inputs/*.jsonl` and emits
    standard submission JSONL files ready for `score_submission.py`.
"""
from __future__ import annotations

import argparse
import json
import math
import sys
from pathlib import Path
from typing import Any

_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from kurumi.evaluation.metrics import softmax  # noqa: E402


def _load_jsonl(path: Path) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def _extract_xy(recs: list[dict[str, Any]]) -> tuple[list[list[float]], list[list[float]], str]:
    xs: list[list[float]] = []
    ys: list[list[float]] = []
    qid_name = ""
    for r in recs:
        feats = r.get("state", {}).get("numeric_features")
        if not feats:
            continue
        qid, qspec = next(iter(r["questions"].items()))
        qid_name = qid
        gt = r["ground_truth"][qid]
        k = len(qspec["criteria"]) if qspec["type"] == "choice" else 2
        if isinstance(gt, list):
            y = [float(v) for v in gt]
        elif isinstance(gt, dict):
            keys = list(qspec["criteria"].keys())
            y = [float(gt[key]) for key in keys]
        elif isinstance(gt, str) and qspec["type"] == "choice":
            keys = list(qspec["criteria"].keys())
            idx = keys.index(gt)
            y = [1.0 if i == idx else 0.0 for i in range(k)]
        else:
            idx = 1 if gt in (True, 1, "yes", "true") else 0
            y = [1.0 if i == idx else 0.0 for i in range(2)]
        if not all(math.isfinite(float(v)) for v in feats):
            continue
        xs.append([float(v) for v in feats])
        ys.append(y)
    return xs, ys, qid_name


class LightGBMShallowBaseline:
    """Shallow LightGBM classifier (max_depth=3, n_estimators=60) when lightgbm is installed."""

    def __init__(self) -> None:
        import lightgbm as lgb  # type: ignore

        self._lgb = lgb
        self.model = None
        self.k = 5

    def fit(self, xs: list[list[float]], ys: list[list[float]]) -> "LightGBMShallowBaseline":
        self.k = len(ys[0])
        hard_y = [max(range(self.k), key=row.__getitem__) for row in ys]
        self.model = self._lgb.LGBMClassifier(
            objective="multiclass",
            num_class=self.k,
            max_depth=3,
            num_leaves=7,
            n_estimators=60,
            learning_rate=0.05,
            reg_lambda=5.0,
            random_state=42,
            verbose=-1,
        )
        self.model.fit(xs, hard_y)
        return self

    def predict_logits(self, x: list[float]) -> list[float]:
        probs = self.model.predict_proba([x])[0]
        return [round(math.log(max(float(p), 1e-6)), 6) for p in probs]


class ShallowSoftmaxBaseline:
    """Zero-dependency L2-regularized shallow multinomial model trained on HL-Gauss soft targets."""

    def __init__(self, l2: float = 0.05, lr: float = 0.25, epochs: int = 120) -> None:
        self.l2 = l2
        self.lr = lr
        self.epochs = epochs
        self.means: list[float] = []
        self.stds: list[float] = []
        self.weights: list[list[float]] = []  # [K][D]
        self.bias: list[float] = []           # [K]

    def fit(self, xs: list[list[float]], ys: list[list[float]]) -> "ShallowSoftmaxBaseline":
        n = len(xs)
        if n == 0:
            return self
        d = len(xs[0])
        k = len(ys[0])

        # Z-score parameters strictly fitted on training split
        self.means = [sum(row[j] for row in xs) / n for j in range(d)]
        self.stds = [
            max(1e-6, math.sqrt(sum((row[j] - self.means[j]) ** 2 for row in xs) / max(n - 1, 1)))
            for j in range(d)
        ]
        xn = [[(row[j] - self.means[j]) / self.stds[j] for j in range(d)] for row in xs]

        self.weights = [[0.0] * d for _ in range(k)]
        self.bias = [0.0] * k

        inv_n = 1.0 / n
        for _ in range(self.epochs):
            grad_w = [[0.0] * d for _ in range(k)]
            grad_b = [0.0] * k
            for x, y in zip(xn, ys):
                logits = [self.bias[c] + sum(self.weights[c][j] * x[j] for j in range(d)) for c in range(k)]
                probs = softmax(logits, 1.0)
                for c in range(k):
                    diff = (probs[c] - y[c]) * inv_n
                    grad_b[c] += diff
                    gw_c = grad_w[c]
                    for j in range(d):
                        gw_c[j] += diff * x[j]
            for c in range(k):
                self.bias[c] -= self.lr * grad_b[c]
                for j in range(d):
                    self.weights[c][j] -= self.lr * (grad_w[c][j] + self.l2 * self.weights[c][j])
        return self

    def predict_logits(self, x: list[float]) -> list[float]:
        d = len(self.means)
        k = len(self.bias)
        xn = [(x[j] - self.means[j]) / self.stds[j] for j in range(d)]
        return [round(self.bias[c] + sum(self.weights[c][j] * xn[j] for j in range(d)), 6) for c in range(k)]


def _make_g0_model() -> tuple[Any, str]:
    try:
        import lightgbm  # noqa: F401

        return LightGBMShallowBaseline(), "lightgbm_shallow"
    except Exception:
        return ShallowSoftmaxBaseline(), "shallow_softmax_l2"


def run_g0_baseline(
    data_dir: Path,
    out_dir: Path,
    boards: tuple[str, ...] = ("return", "risk", "asset_selection"),
) -> dict[str, Any]:
    out_dir.mkdir(parents=True, exist_ok=True)
    calib_preds: list[dict[str, Any]] = []
    test_preds: list[dict[str, Any]] = []
    _, backend_name = _make_g0_model()
    summary: dict[str, Any] = {"model": "G0_ShallowNumeric", "backend": backend_name, "boards": {}}

    for b in boards:
        tr_recs = _load_jsonl(data_dir / "dist" / "train" / f"{b}.jsonl")
        ca_inputs = _load_jsonl(data_dir / "sealed" / "calib_inputs" / f"{b}.jsonl")
        te_inputs = _load_jsonl(data_dir / "sealed" / "test_inputs" / f"{b}.jsonl")
        if not tr_recs or not te_inputs:
            continue

        xs, ys, qid_name = _extract_xy(tr_recs)
        if not xs:
            continue

        model, _ = _make_g0_model()
        model.fit(xs, ys)

        for split_inputs, collector in ((ca_inputs, calib_preds), (te_inputs, test_preds)):
            for r in split_inputs:
                feats = r.get("state", {}).get("numeric_features")
                if not feats:
                    continue
                clean_feats = [float(v) if math.isfinite(float(v)) else 0.0 for v in feats]
                qid = next(iter(r["questions"].keys()))
                collector.append(
                    {
                        "sample_id": r["sample_id"],
                        "qid": qid,
                        "logits": model.predict_logits(clean_feats),
                    }
                )

        summary["boards"][b] = {
            "train_samples": len(xs),
            "calib_preds": sum(1 for p in calib_preds if p["qid"] == qid_name),
            "test_preds": sum(1 for p in test_preds if p["qid"] == qid_name),
            "num_features": len(xs[0]),
        }

    calib_path = out_dir / "g0_calib_preds.jsonl"
    test_path = out_dir / "g0_test_preds.jsonl"
    for p, rows in ((calib_path, calib_preds), (test_path, test_preds)):
        with p.open("w", encoding="utf-8") as f:
            for r in rows:
                f.write(json.dumps(r, ensure_ascii=False) + "\n")

    summary["calib_preds_path"] = str(calib_path)
    summary["test_preds_path"] = str(test_path)
    return summary


def main() -> None:
    parser = argparse.ArgumentParser(description="Run G0 Shallow Numerical Baseline on Temporal Boards")
    parser.add_argument("--data-dir", type=Path, default=Path("benchmarks/data"))
    parser.add_argument("--out-dir", type=Path, default=Path("benchmarks/data/predictions/g0"))
    args = parser.parse_args()
    print(json.dumps(run_g0_baseline(args.data_dir, args.out_dir), indent=2, ensure_ascii=False))


if __name__ == "__main__":
    main()
