"""Kurumi-31B Stage-0 Data Contract, Temporal Leak Guard & HL-Gauss Labeler.

Locked dates (Gemma-4-31B knowledge cutoff = 2025-01):
  - train: <= 2025-02-28 (or <= 2024-02-29 when label_horizon_days >= 180)
  - embargo_1: 2025-03-01 .. 2025-03-31 (dropped)
  - calib (30%): 2025-04-01 .. 2025-09-30 (temperature T & router threshold only)
  - embargo_2: 2025-10-01 .. 2025-10-31 (dropped)
  - test (70%): >= 2025-11-01 (or counterfactual_anonymized=True stress anchors)

Static public datasets use deterministic entity/document-grouped holdout:
  - 80% train / 5% calib / 15% test via `assign_grouped_split(entity_group_id)`
  - Marked with `static_grouped_holdout: True` and audited via one-way hashed 13-gram index.
"""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import math
import re
from pathlib import Path
from typing import Any, Iterable

VALID_EXPERTS = {"E1_factor", "E2_macro_event", "E3_return_dist", "E4_risk"}
VALID_SPLITS = {"train", "calib", "test"}
BOARD_ORDER = [
    "basic_finance",    # ① 基础金融判断榜 (共享层)
    "factor",           # ② 因子判断榜 (E1 因子理解专家)
    "market",           # ③ 市场判断榜 (E2 宏观/行业/大盘面)
    "text",             # ④ 文本判断榜 (E2 新闻/公告/事件面)
    "return",           # ⑤ 收益榜 (E3 收益分布预测专家)
    "risk",             # ⑥ 风险判断榜 (E4 风险专家)
    "asset_selection",  # ⑦ 资产选择榜 (预路由 + 阶段融合综合决策)
]
VALID_BOARDS = set(BOARD_ORDER)

BOARD_TO_PRIMARY_EXPERT = {
    "basic_finance": None,
    "factor": "E1_factor",
    "market": "E2_macro_event",
    "text": "E2_macro_event",
    "return": "E3_return_dist",
    "risk": "E4_risk",
    "asset_selection": "E3_return_dist",
}

TRAIN_CUTOFF = dt.date(2025, 2, 28)
TRAIN_LONG_HORIZON_CUTOFF = dt.date(2024, 2, 29)
CALIB_START, CALIB_END = dt.date(2025, 4, 1), dt.date(2025, 9, 30)
TEST_START = dt.date(2025, 11, 1)

# Layer contract for Gemma-4-31B / Karpo-Decision-31B (60 layers: 0..59, d=5376)
GEMMA_31B_SPEC = {
    "num_hidden_layers": 60,
    "hidden_size": 5376,
    "shared_front_layers": list(range(0, 24)),
    "router_tap_layer": 23,
    "expert_layers": {
        "E1_factor": {"layers": list(range(24, 48)), "r": 16, "alpha": 32},
        "E2_macro_event": {"layers": list(range(24, 48)), "r": 16, "alpha": 32},
        "E3_return_dist": {"layers": list(range(36, 48)), "r": 4, "alpha": 8, "weight_decay": 0.1},
        "E4_risk": {"layers": list(range(24, 48)), "r": 16, "alpha": 32},
    },
    "staged_fusion_after_layers": [29, 35, 41, 47],
    "shared_back_layers": list(range(48, 60)),
    "freeze_attention": True,
    "target_ffn_modules": ["gate_proj", "up_proj", "down_proj"],
}

TRUTH_ONLY_FIELDS = {
    "ground_truth",
    "routing_gt",
    "realized_return",
    "benchmark_return",
    "realized_vol",
    "realized_drawdown",
    "explanation",
    "program",
    "gold_inds",
}


def _parse_date(val: str) -> dt.date:
    return dt.date.fromisoformat(val[:10])


def sha256_file(path: str | Path) -> str:
    h = hashlib.sha256()
    with Path(path).open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 16), b""):
            h.update(chunk)
    return h.hexdigest()


def hl_gauss_targets(value: float, bin_edges: list[float], sigma: float | None = None) -> list[float]:
    """Histogram Loss with Gaussian smoothing (Farebrother et al., ICML 2024).

    Maps a continuous return/volatility scalar onto ordered Karpo choice bins Q1..QK.
    """
    k = len(bin_edges) - 1
    if k < 2:
        raise ValueError("bin_edges must define at least 2 bins")
    if sigma is None:
        widths = [bin_edges[i + 1] - bin_edges[i] for i in range(k)]
        sigma = 0.75 * (sum(widths) / k)
    if sigma <= 0:
        raise ValueError("sigma must be positive")

    inv = 1.0 / (sigma * math.sqrt(2.0))
    cdfs = [0.5 * (1.0 + math.erf((edge - value) * inv)) for edge in bin_edges]
    masses = [max(0.0, cdfs[i + 1] - cdfs[i]) for i in range(k)]
    total = sum(masses)
    if total <= 1e-12:
        idx = 0 if value <= bin_edges[0] else k - 1
        return [1.0 if i == idx else 0.0 for i in range(k)]
    return [m / total for m in masses]


def make_accounting_choices(
    true_val: float,
    prev_val: float | None = None,
    non_recurring: float | None = None,
    decimals: int = 2,
    unit_suffix: str = "",
    seed_key: str | None = None,
) -> dict[str, str]:
    """Deterministic accounting-error distractors for FinQA/TAT-QA -> 4-choice Karpo questions.

    When `seed_key` is provided (recommended for all benchmark generation), constructs a
    rank-balanced geometric or arithmetic ladder where `true_val` occupies sorted rank
    0, 1, 2, or 3 with uniform 25% probability — eliminating sign-pair and midpoint shortcuts
    so blind option-only heuristics remain at 25% chance.
    """
    zero_eps = 0.5 * (10.0 ** (-decimals))

    def fmt(x: float) -> str:
        clean = 0.0 if abs(x) < zero_eps else x
        return f"{clean:.{decimals}f}{unit_suffix}"

    true_str = fmt(true_val)

    if seed_key is not None and prev_val is None and non_recurring is None:
        # Match output decimal precision to true_val so exact integers/1-decimal answers
        # never stand out as the unique ".00" or ".x0" option among noisy float distractors.
        if abs(true_val - round(true_val)) < 1e-6:
            eff_decimals = 0
        elif decimals >= 2 and abs(true_val * 10.0 - round(true_val * 10.0)) < 1e-5:
            eff_decimals = 1
        else:
            eff_decimals = decimals

        eff_zero_eps = 0.5 * (10.0 ** (-eff_decimals)) if eff_decimals > 0 else 0.5

        def eff_fmt(x: float) -> str:
            if eff_decimals == 0:
                iv = int(round(x))
                return f"{0 if iv == 0 else iv}{unit_suffix}"
            clean = 0.0 if abs(x) < eff_zero_eps else x
            return f"{clean:.{eff_decimals}f}{unit_suffix}"

        eff_true_str = eff_fmt(true_val)
        digest = hashlib.sha256(f"kurumi_acc::{seed_key}".encode("utf-8")).digest()
        true_rank = digest[0] % 4  # uniform in {0, 1, 2, 3}
        use_geom = abs(true_val) >= (15.0 if eff_decimals == 0 else 2.0) and (digest[1] % 4 != 0)
        distractors: list[str] = []

        if use_geom:
            ratio = 1.09 + (digest[2] % 25) * 0.01  # [1.09, 1.33]
            ladder = [true_val * (ratio ** (pos - true_rank)) for pos in range(4) if pos != true_rank]
        else:
            pct_step = 0.12 + (digest[2] % 24) * 0.01  # [0.12, 0.35]
            if eff_decimals == 0:
                step = float(max(1, int(round(max(abs(true_val) * pct_step, 1.0 + (digest[3] % 5))))))
            else:
                base_step = abs(true_val) * pct_step if abs(true_val) >= 0.5 else (0.15 + (digest[3] % 40) * 0.05)
                step = max(base_step, 4.0 * (10.0 ** (-eff_decimals)))
            ladder = [true_val + (pos - true_rank) * step for pos in range(4) if pos != true_rank]

        for c in ladder:
            if math.isfinite(c):
                s = eff_fmt(c)
                if s != eff_true_str and s not in distractors:
                    distractors.append(s)

        fallback_step = max(1.0 if eff_decimals == 0 else 10.0 ** (-eff_decimals), abs(true_val) * 0.05, 1.0)
        mult = 1
        while len(distractors) < 3:
            s = eff_fmt(true_val + mult * fallback_step)
            if s != eff_true_str and s not in distractors:
                distractors.append(s)
            mult = -mult if mult > 0 else (-mult + 1)

        return {"opt_true": eff_true_str, "opt_d1": distractors[0], "opt_d2": distractors[1], "opt_d3": distractors[2]}

    candidates: list[float] = []
    if prev_val is not None and abs(prev_val) > 1e-9:
        candidates.append(true_val - prev_val)
        candidates.append((prev_val - true_val) / abs(prev_val) * 100.0)
    if non_recurring is not None:
        candidates.append(true_val + non_recurring)
        candidates.append(true_val - non_recurring)

    scale = max(abs(true_val), 1.0 if decimals <= 2 else 10.0 ** (-decimals + 1))
    candidates.extend(
        [
            -true_val,
            true_val * 1.15 + (0.05 * scale if abs(true_val) < zero_eps else 0.0),
            true_val * 0.85 - (0.03 * scale if abs(true_val) < zero_eps else 0.0),
            true_val + 0.25 * scale,
            true_val - 0.25 * scale,
            true_val * 1.50 + 0.10 * scale,
            true_val * 0.50 - 0.10 * scale,
            true_val + 1.0,
            true_val - 1.0,
            true_val + 10.0,
        ]
    )

    distractors = []
    for c in candidates:
        if not math.isfinite(c):
            continue
        s = fmt(c)
        if s != true_str and s not in distractors:
            distractors.append(s)
        if len(distractors) == 3:
            break

    step = max(10.0 ** (-decimals), abs(true_val) * 0.01, 1.0)
    mult = 1
    while len(distractors) < 3:
        s = fmt(true_val + mult * step)
        if s != true_str and s not in distractors:
            distractors.append(s)
        mult = -mult if mult > 0 else (-mult + 1)

    return {"opt_true": true_str, "opt_d1": distractors[0], "opt_d2": distractors[1], "opt_d3": distractors[2]}


def deterministic_option_order(sample_id: str, options: dict[str, str]) -> tuple[dict[str, str], dict[str, str]]:
    """Deterministically shuffle option keys into A/B/C/D/... slots based on sample_id.

    Returns (criteria_dict, old_key_to_new_key_map).
    """
    keys = list(options.keys())
    scored = sorted(
        keys,
        key=lambda k: hashlib.sha256(f"{sample_id}::{k}".encode("utf-8")).hexdigest(),
    )
    labels = [chr(ord("A") + i) for i in range(len(scored))]
    criteria: dict[str, str] = {}
    key_map: dict[str, str] = {}
    for label, old_k in zip(labels, scored):
        criteria[label] = options[old_k]
        key_map[old_k] = label
    return criteria, key_map


CONTENT_TEXT_KEYS = (
    "stem",
    "text",
    "question",
    "pre_text",
    "table",
    "post_text",
    "paragraphs",
    "report",
    "news",
    "news_summary",
    "text_event",
)


def extract_content_text(state: Any) -> str:
    """Extract substantive document/question text from `state` without JSON schema key boilerplate."""
    if isinstance(state, str):
        return state
    if isinstance(state, dict):
        parts = [str(state[k]).strip() for k in CONTENT_TEXT_KEYS if k in state and state[k]]
        if parts:
            return "\n".join(parts)
    return json.dumps(state, ensure_ascii=False)


class ContaminationGuard:
    """One-way hashed 13-gram fingerprint guard against benchmark text leaking into CPT / expert SFT.

    Storing 64-bit blake2b hashes allows distributing `contamination_index.json` to teammates
    for pre-training leakage checks without exposing any sealed test text.
    """

    def __init__(self, n: int = 13) -> None:
        self.n = n
        self.grams: set[str] = set()

    @staticmethod
    def _tokens(text: str) -> list[str]:
        # Works uniformly for English words, numbers, and individual CJK characters.
        return re.findall(r"[a-z0-9]+|[\u4e00-\u9fff]", text.lower())

    @staticmethod
    def _hash_gram(gram: str) -> str:
        return hashlib.blake2b(gram.encode("utf-8"), digest_size=8).hexdigest()

    def index_benchmark_text(self, text: str) -> int:
        toks = self._tokens(text)
        added = 0
        if len(toks) >= 4:
            eh = self._hash_gram("EXACT::" + " ".join(toks))
            if eh not in self.grams:
                self.grams.add(eh)
                added += 1
        if len(toks) >= self.n:
            for i in range(len(toks) - self.n + 1):
                h = self._hash_gram(" ".join(toks[i : i + self.n]))
                if h not in self.grams:
                    self.grams.add(h)
                    added += 1
        elif len(toks) >= 6:
            # Short-text guard (6..n-1 tokens, e.g. FOMC sentences & financial headlines)
            for i in range(len(toks) - 6 + 1):
                h = self._hash_gram("SHORT6::" + " ".join(toks[i : i + 6]))
                if h not in self.grams:
                    self.grams.add(h)
                    added += 1
        return added

    def overlap_ratio(self, candidate_text: str) -> float:
        if not self.grams:
            return 0.0
        toks = self._tokens(candidate_text)
        if len(toks) >= 4 and self._hash_gram("EXACT::" + " ".join(toks)) in self.grams:
            return 1.0
        if len(toks) >= self.n:
            total = len(toks) - self.n + 1
            hits = sum(1 for i in range(total) if self._hash_gram(" ".join(toks[i : i + self.n])) in self.grams)
            return hits / total
        if len(toks) >= 6:
            total = len(toks) - 6 + 1
            hits = sum(
                1 for i in range(total) if self._hash_gram("SHORT6::" + " ".join(toks[i : i + 6])) in self.grams
            )
            return hits / total
        return 0.0

    def save(self, path: str | Path, metadata: dict[str, Any] | None = None) -> None:
        payload = {
            "version": 1,
            "n": self.n,
            "num_fingerprints": len(self.grams),
            "metadata": metadata or {},
            "fingerprints": sorted(self.grams),
        }
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        Path(path).write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")

    @classmethod
    def load(cls, path: str | Path) -> "ContaminationGuard":
        data = json.loads(Path(path).read_text(encoding="utf-8"))
        guard = cls(n=int(data.get("n", 13)))
        guard.grams = set(data.get("fingerprints", []))
        return guard


def assign_grouped_split(group_id: str, calib_ratio: float = 0.05, test_ratio: float = 0.15) -> str:
    """Deterministic entity/document-grouped holdout split (80% train / 5% calib / 15% test).

    Prevents same-company 10-K or same-event cluster from straddling train and benchmark splits.
    """
    if not group_id or not group_id.strip():
        raise ValueError("group_id must be a non-empty string")
    digest = int(hashlib.sha256(group_id.encode("utf-8")).hexdigest()[:8], 16) / 0xFFFFFFFF
    if digest < test_ratio:
        return "test"
    if digest < test_ratio + calib_ratio:
        return "calib"
    return "train"


def strip_truth_for_blind_input(rec: dict[str, Any]) -> dict[str, Any]:
    """Remove all answer keys and post-hoc realized outcomes for blind model inference."""
    return {k: v for k, v in rec.items() if k not in TRUTH_ONLY_FIELDS}


def extract_sealed_truth(rec: dict[str, Any]) -> dict[str, Any]:
    """Extract benchmark-owner-only sealed truth record aligned with `sample_id`."""
    canonical_options = {}
    for qid, qspec in rec["questions"].items():
        if qspec.get("type") == "choice":
            canonical_options[qid] = list(qspec["criteria"].keys())
        else:
            canonical_options[qid] = ["no", "yes"]

    out: dict[str, Any] = {
        "sample_id": rec["sample_id"],
        "board": rec["board"],
        "split": rec["split"],
        "as_of_date": rec["as_of_date"],
        "ground_truth": rec["ground_truth"],
        "canonical_options": canonical_options,
    }
    for opt_key in (
        "entity_group_id",
        "flip_group_id",
        "shift_idx",
        "option_permutation",
        "asset_id",
        "market",
        "source",
        "label_horizon_days",
        "routing_gt",
        "realized_return",
        "benchmark_return",
        "realized_vol",
        "realized_drawdown",
    ):
        if opt_key in rec and rec[opt_key] is not None:
            out[opt_key] = rec[opt_key]
    return out


def build_option_flip_variants(rec: dict[str, Any], max_shifts: int | None = None) -> list[dict[str, Any]]:
    """Build deterministic cyclic option permutations for Flip Consistency & PriDe debiasing.

    Only applies to single-question `choice` records (e.g., basic_finance, factor, market, text).
    Each variant rotates option texts across slot labels A..K and records `option_permutation`
    so `score_submission.py` can map predicted slot logits back to canonical option indices.
    """
    questions = rec["questions"]
    if len(questions) != 1:
        return [rec]
    qid, qspec = next(iter(questions.items()))
    if qspec.get("type") != "choice":
        return [rec]

    orig_keys = list(qspec["criteria"].keys())
    k = len(orig_keys)
    if k < 2:
        return [rec]
    n_shifts = k if max_shifts is None else min(k, max_shifts)

    orig_gt = rec["ground_truth"][qid]
    variants: list[dict[str, Any]] = []
    for shift in range(n_shifts):
        # Canonical option index `i` is placed at slot `(i + shift) % k`.
        # Therefore slot `pos` holds canonical option `(pos - shift) % k`.
        perm_canonical_at_slot = [(pos - shift) % k for pos in range(k)]
        new_criteria = {orig_keys[pos]: qspec["criteria"][orig_keys[perm_canonical_at_slot[pos]]] for pos in range(k)}

        if isinstance(orig_gt, str) and orig_gt in orig_keys:
            canon_idx = orig_keys.index(orig_gt)
            new_gt_val: Any = orig_keys[(canon_idx + shift) % k]
        elif isinstance(orig_gt, list) and len(orig_gt) == k:
            new_gt_val = [orig_gt[perm_canonical_at_slot[pos]] for pos in range(k)]
        elif isinstance(orig_gt, dict):
            new_gt_val = {orig_keys[pos]: orig_gt[orig_keys[perm_canonical_at_slot[pos]]] for pos in range(k)}
        else:
            new_gt_val = orig_gt

        v = dict(rec)
        v["sample_id"] = f"{rec['sample_id']}__flip{shift}"
        v["flip_group_id"] = rec["sample_id"]
        v["shift_idx"] = shift
        v["option_permutation"] = perm_canonical_at_slot
        v["questions"] = {qid: {**qspec, "criteria": new_criteria}}
        v["ground_truth"] = {qid: new_gt_val}
        variants.append(v)
    return variants


def validate_record(rec: dict[str, Any], guard: ContaminationGuard | None = None) -> list[str]:
    """Validate one Kurumi JSONL record against schema + temporal & filing-date anti-leak rules."""
    errs: list[str] = []
    for key in ("sample_id", "board", "split", "as_of_date", "state", "questions", "ground_truth"):
        if key not in rec:
            errs.append(f"missing required field '{key}'")
    if errs:
        return errs

    if rec["board"] not in VALID_BOARDS:
        errs.append(f"invalid board '{rec['board']}' (expected {sorted(VALID_BOARDS)})")

    split = rec["split"]
    if split not in VALID_SPLITS:
        errs.append(f"invalid split '{split}' (expected {sorted(VALID_SPLITS)})")
        return errs

    try:
        as_of = _parse_date(rec["as_of_date"])
    except Exception:
        return [f"invalid ISO date as_of_date='{rec['as_of_date']}'"]

    if "filing_date" in rec and rec["filing_date"]:
        try:
            filing = _parse_date(rec["filing_date"])
            if filing > as_of:
                errs.append(f"look-ahead bias: filing_date {filing} > as_of_date {as_of}")
        except Exception:
            errs.append(f"invalid ISO date filing_date='{rec['filing_date']}'")

    if "entity_group_id" in rec and rec["entity_group_id"] is not None:
        if not isinstance(rec["entity_group_id"], str) or not rec["entity_group_id"].strip():
            errs.append("entity_group_id must be a non-empty string when provided")

    horizon = int(rec.get("label_horizon_days", 5))
    is_cf = bool(rec.get("counterfactual_anonymized", False))
    is_static_holdout = bool(rec.get("static_grouped_holdout", False))

    label_end: dt.date | None = None
    if "label_end_date" in rec and rec["label_end_date"]:
        try:
            label_end = _parse_date(rec["label_end_date"])
            if label_end < as_of:
                errs.append(f"invalid label_end_date {label_end} < as_of_date {as_of}")
        except Exception:
            errs.append(f"invalid ISO date label_end_date='{rec['label_end_date']}'")

    if split == "train":
        cutoff = TRAIN_LONG_HORIZON_CUTOFF if horizon >= 180 else TRAIN_CUTOFF
        if as_of > cutoff:
            errs.append(f"temporal leak: train as_of_date {as_of} > cutoff {cutoff} (horizon={horizon}d)")
        if label_end is not None and not is_static_holdout and label_end > TRAIN_CUTOFF:
            errs.append(f"embargo leak: train label_end_date {label_end} > {TRAIN_CUTOFF}")
        if guard is not None:
            ratio = guard.overlap_ratio(extract_content_text(rec["state"]))
            if ratio > 0.05:
                errs.append(f"benchmark text contamination: 13-gram overlap {ratio:.1%} > 5%")
    elif split == "calib":
        if not is_static_holdout and not (CALIB_START <= as_of <= CALIB_END):
            errs.append(f"calib date {as_of} outside [{CALIB_START}, {CALIB_END}]")
        if label_end is not None and not is_static_holdout and label_end > CALIB_END:
            errs.append(f"embargo leak: calib label_end_date {label_end} > {CALIB_END}")
    elif split == "test":
        if not (is_cf or is_static_holdout) and as_of < TEST_START:
            errs.append(f"test date {as_of} < {TEST_START} without counterfactual_anonymized/static_grouped_holdout")

    questions = rec["questions"]
    gt = rec["ground_truth"]
    if not isinstance(questions, dict) or not questions:
        errs.append("questions must be a non-empty dict matching Karpo Decision schema")
    else:
        for qid, qspec in questions.items():
            qtype = qspec.get("type")
            if qtype not in ("noul", "choice"):
                errs.append(f"question '{qid}' invalid type '{qtype}' (must be 'noul' or 'choice')")
            if qtype == "choice":
                criteria = qspec.get("criteria")
                if not isinstance(criteria, dict) or len(criteria) < 2:
                    errs.append(f"question '{qid}' choice requires >=2 criteria options")
                    continue
                norm_vals = [re.sub(r"\s+", " ", str(v)).strip().lower() for v in criteria.values()]
                if len(set(norm_vals)) < len(norm_vals):
                    errs.append(f"question '{qid}' contains duplicate choice option texts")
                if qid not in gt:
                    errs.append(f"ground_truth missing answer for question '{qid}'")
                else:
                    ans = gt[qid]
                    if isinstance(ans, str):
                        if ans not in criteria:
                            errs.append(f"ground_truth['{qid}']='{ans}' not in criteria keys {list(criteria)}")
                    elif isinstance(ans, list):
                        if len(ans) != len(criteria) or abs(sum(ans) - 1.0) > 1e-3:
                            errs.append(f"ground_truth['{qid}'] soft list must match len(criteria) and sum to 1")
                    elif isinstance(ans, dict):
                        if set(ans.keys()) != set(criteria.keys()) or abs(sum(ans.values()) - 1.0) > 1e-3:
                            errs.append(f"ground_truth['{qid}'] soft dict must match criteria keys and sum to 1")
                    else:
                        errs.append(f"ground_truth['{qid}'] unsupported answer type {type(ans).__name__}")
            elif qtype == "noul":
                if qid not in gt:
                    errs.append(f"ground_truth missing answer for question '{qid}'")
                else:
                    ans = gt[qid]
                    valid_noul = (
                        isinstance(ans, bool)
                        or ans in (0, 1, "yes", "no", "true", "false")
                        or (isinstance(ans, float) and 0.0 <= ans <= 1.0)
                    )
                    if not valid_noul:
                        errs.append(f"ground_truth['{qid}'] invalid noul target '{ans}'")

    if "routing_gt" in rec and rec["routing_gt"] is not None:
        rgt = rec["routing_gt"]
        pri = rgt.get("primary")
        aux = set(rgt.get("auxiliary", []))
        if pri not in VALID_EXPERTS:
            errs.append(f"routing_gt.primary '{pri}' not in {sorted(VALID_EXPERTS)}")
        if not aux.issubset(VALID_EXPERTS) or pri in aux:
            errs.append("routing_gt.auxiliary must be subset of VALID_EXPERTS excluding primary")

    return errs


def verify_split_disjointness(
    train_recs: Iterable[dict[str, Any]],
    calib_recs: Iterable[dict[str, Any]],
    test_recs: Iterable[dict[str, Any]],
    check_contamination: bool = True,
    max_overlap: float = 0.05,
) -> list[str]:
    """Audit that train / calib / test share zero sample_ids, zero entity_group_ids, and <=5% 13-gram overlap."""
    errs: list[str] = []
    train_list = list(train_recs)
    calib_list = list(calib_recs)
    test_list = list(test_recs)

    splits = {"train": train_list, "calib": calib_list, "test": test_list}
    id_sets = {name: {r["sample_id"] for r in recs} for name, recs in splits.items()}
    grp_sets = {
        name: {r["entity_group_id"] for r in recs if r.get("entity_group_id")}
        for name, recs in splits.items()
    }

    for a, b in (("train", "calib"), ("train", "test"), ("calib", "test")):
        shared_ids = id_sets[a] & id_sets[b]
        if shared_ids:
            errs.append(f"sample_id overlap between {a} and {b}: {len(shared_ids)} (e.g. {sorted(shared_ids)[:3]})")
        shared_grps = grp_sets[a] & grp_sets[b]
        if shared_grps:
            errs.append(
                f"entity_group_id leak between {a} and {b}: {len(shared_grps)} (e.g. {sorted(shared_grps)[:3]})"
            )

    if check_contamination and (calib_list or test_list):
        if calib_list and test_list:
            test_guard = ContaminationGuard(n=13)
            for r in test_list:
                test_guard.index_benchmark_text(extract_content_text(r.get("state", {})))
            ct_leaked = sum(
                1 for r in calib_list if test_guard.overlap_ratio(extract_content_text(r.get("state", {}))) > max_overlap
            )
            if ct_leaked:
                errs.append(
                    f"calib-vs-test contamination: {ct_leaked} calib records exceed {max_overlap:.0%} overlap with test"
                )
        if train_list:
            guard = ContaminationGuard(n=13)
            for r in calib_list + test_list:
                guard.index_benchmark_text(extract_content_text(r.get("state", {})))
            leaked = 0
            for r in train_list:
                ratio = guard.overlap_ratio(extract_content_text(r.get("state", {})))
                if ratio > max_overlap:
                    leaked += 1
            if leaked:
                errs.append(
                    f"13-gram contamination: {leaked} train records exceed {max_overlap:.0%} overlap with calib/test"
                )
    return errs


def validate_jsonl(path: str | Path, guard: ContaminationGuard | None = None) -> tuple[int, list[str]]:
    errors: list[str] = []
    count = 0
    with Path(path).open("r", encoding="utf-8") as f:
        for lineno, line in enumerate(f, 1):
            if not line.strip():
                continue
            count += 1
            rec = json.loads(line)
            for e in validate_record(rec, guard=guard):
                errors.append(f"line {lineno} ({rec.get('sample_id', '?')}): {e}")
    return count, errors
