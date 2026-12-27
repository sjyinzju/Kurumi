"""One-click fetcher, normalizer, entity-grouped splitter & sealer for Static Boards ①②③④.

Boards covered:
  ① basic_finance (Shared Base): CFLUE (ZH MCQ), FinEval (ZH MCQ), FinBen CFA (EN MCQ)
  ② factor        (E1 Factor):   FinQA (10-K grouped 4-choice), TAT-QA (table-UID grouped 4-choice)
  ③ market        (E2 Macro):    FOMC Hawkish/Dovish/Neutral (document/date grouped)
  ④ text          (E2 Text):     Financial PhraseBank (FPB), FiQA-SA (entity/stem grouped)

Anti-leakage guarantees:
  1. Every record receives a deterministic `entity_group_id` BEFORE splitting.
  2. `assign_grouped_split(entity_group_id, calib_ratio=0.05, test_ratio=0.15)` locks
     80% train / 5% calib / 15% test with zero entity/document straddling.
  3. Builds a one-way hashed 13-gram `ContaminationGuard` from ALL `calib + test` records,
     automatically quarantines any `train` sample exceeding 5% 13-gram overlap, and writes
     `sealed/contamination_index.json` for teammates to audit external CPT/SFT corpora.
  4. Physically separates:
     - `dist/train/{board}.jsonl`            (80% train WITH ground_truth -> distribute to teammates)
     - `sealed/calib_inputs/{board}.jsonl`   (5% blind calib exam -> NO ground_truth)
     - `sealed/calib_truth/{board}.jsonl`    (5% sealed calib answer keys -> owner only)
     - `sealed/test_inputs/{board}.jsonl`    (15% blind test exam + cyclic option-flip probes -> NO ground_truth)
     - `sealed/test_truth/{board}.jsonl`     (15% sealed test answer keys -> owner only)
     - `sealed/manifest.json`                (SHA-256 hashes, counts, provenance, disjointness certificate)
"""
from __future__ import annotations

import argparse
import ast
import csv
import datetime as dt
import hashlib
import html
import json
import math
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from kurumi.evaluation.contract import (  # noqa: E402
    ContaminationGuard,
    assign_grouped_split,
    build_option_flip_variants,
    deterministic_option_order,
    extract_content_text,
    extract_sealed_truth,
    make_accounting_choices,
    sha256_file,
    strip_truth_for_blind_input,
    validate_record,
    verify_split_disjointness,
)

STATIC_BOARDS = ("basic_finance", "factor", "market", "text")
USER_AGENT = "Kurumi-Benchmark-Builder/1.0 (+https://github.com)"

# Canonical public source specs (all pre-2025-02 static datasets, marked static_grouped_holdout=True)
GITHUB_RAW_SOURCES = {
    "finqa_train": "https://raw.githubusercontent.com/czyssrs/FinQA/main/dataset/train.json",
    "finqa_dev": "https://raw.githubusercontent.com/czyssrs/FinQA/main/dataset/dev.json",
    "finqa_test": "https://raw.githubusercontent.com/czyssrs/FinQA/main/dataset/test.json",
    "tatqa_train": "https://raw.githubusercontent.com/NExTplusplus/TAT-QA/master/dataset_raw/tatqa_dataset_train.json",
    "tatqa_dev": "https://raw.githubusercontent.com/NExTplusplus/TAT-QA/master/dataset_raw/tatqa_dataset_dev.json",
    "tfns_valid_csv": "https://huggingface.co/datasets/zeroshot/twitter-financial-news-sentiment/resolve/main/sent_valid.csv",
    "tfns_train_csv": "https://huggingface.co/datasets/zeroshot/twitter-financial-news-sentiment/resolve/main/sent_train.csv",
}

HF_DATASETS_SERVER = "https://datasets-server.huggingface.co"


def _http_get_bytes(url: str, timeout: int = 25, retries: int = 2) -> bytes:
    last_err: Exception | None = None
    for attempt in range(retries):
        req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return resp.read()
        except Exception as exc:
            last_err = exc
            if attempt + 1 < retries:
                time.sleep(1.0 * (attempt + 1))
    raise RuntimeError(f"Failed to fetch {url}: {last_err}")


def _fetch_cached(url: str, cache_path: Path, timeout: int = 60) -> Path:
    if cache_path.exists() and cache_path.stat().st_size > 0:
        return cache_path
    cache_path.parent.mkdir(parents=True, exist_ok=True)
    data = _http_get_bytes(url, timeout=timeout)
    cache_path.write_bytes(data)
    return cache_path


def _fetch_hf_rows(
    dataset: str,
    cache_path: Path,
    preferred_configs: list[str] | None = None,
    preferred_splits: list[str] | None = None,
    max_rows: int = 2000,
) -> list[dict[str, Any]]:
    """Fetch rows from Hugging Face Datasets Viewer REST API (pure JSON, zero pyarrow dependency)."""
    if cache_path.exists() and cache_path.stat().st_size > 0:
        return json.loads(cache_path.read_text(encoding="utf-8"))

    splits_url = f"{HF_DATASETS_SERVER}/splits?dataset={urllib.parse.quote(dataset, safe='')}"
    splits_meta = json.loads(_http_get_bytes(splits_url, timeout=30).decode("utf-8"))
    avail = splits_meta.get("splits", [])
    if not avail:
        raise RuntimeError(f"No splits returned for HF dataset {dataset}")

    # Pick matching (config, split) pairs
    chosen: list[tuple[str, str]] = []
    if preferred_configs:
        for cfg in preferred_configs:
            matches = [(s["config"], s["split"]) for s in avail if s["config"] == cfg]
            if matches:
                chosen = matches
                break
    if not chosen:
        first_cfg = avail[0]["config"]
        chosen = [(s["config"], s["split"]) for s in avail if s["config"] == first_cfg]

    if preferred_splits:
        filtered = [cs for cs in chosen if cs[1] in preferred_splits]
        if filtered:
            chosen = filtered

    rows: list[dict[str, Any]] = []
    page_size = 100
    for cfg, sp in chosen:
        offset = 0
        while max_rows <= 0 or len(rows) < max_rows:
            length = page_size if max_rows <= 0 else min(page_size, max_rows - len(rows))
            q = urllib.parse.urlencode(
                {"dataset": dataset, "config": cfg, "split": sp, "offset": offset, "length": length}
            )
            url = f"{HF_DATASETS_SERVER}/rows?{q}"
            payload = json.loads(_http_get_bytes(url, timeout=45).decode("utf-8"))
            batch = payload.get("rows", [])
            if not batch:
                break
            for item in batch:
                row = dict(item.get("row", {}))
                row["_hf_config"] = cfg
                row["_hf_split"] = sp
                rows.append(row)
            offset += len(batch)
            if len(batch) < length:
                break
        if max_rows > 0 and len(rows) >= max_rows:
            break

    cache_path.parent.mkdir(parents=True, exist_ok=True)
    cache_path.write_text(json.dumps(rows, ensure_ascii=False), encoding="utf-8")
    return rows


def _normalize_cluster_key(text: str, n_tokens: int = 8) -> str:
    """Create a deterministic normalized stem hash to keep near-duplicate variants in one split."""
    toks = re.findall(r"[a-z0-9]+|[\u4e00-\u9fff]", text.lower())
    # Strip trailing punctuation/digits variance while keeping entity/topic prefix
    sig = " ".join(toks[:n_tokens]) if toks else text.strip().lower()[:40]
    return hashlib.sha1(sig.encode("utf-8")).hexdigest()[:12]


def _extract_entity_hint(text: str) -> str:
    """Extract cashtag/ticker or capitalized multi-char entity token for news/sentiment grouping."""
    cashtags = re.findall(r"\$[A-Za-z]{1,6}\b", text)
    if cashtags:
        return cashtags[0].upper()
    # Match corporate identifiers while filtering wire-service & generic headline prefixes
    corp = re.findall(
        r"\b([A-Z][a-zA-Z0-9&\-]{2,}(?:\s+(?:Oyj|Corp|Inc|Ltd|PLC|Group|Bank|Holdings|AG|SA|NV))?)\b",
        text,
    )
    stop = {
        "The", "This", "That", "There", "Their", "These", "Those", "According", "However", "While", "After",
        "UPDATE", "Update", "BRIEF", "Brief", "BUZZ", "Buzz", "TEXT", "Text", "EDITED", "Edited", "HIGHLIGHT",
        "Highlight", "PRESS", "Press", "RTRS", "STOCK", "Stock", "Stocks", "Market", "Markets", "New", "NEW",
        "Shares", "Global", "Wall", "Street", "Report", "Reports", "Earnings", "Quarter", "Financial", "Business",
        "Breaking", "BREAKING", "Watch", "Alert", "ALERT", "Live", "LIVE", "Video", "VIDEO", "Today", "Week",
        "Month", "Year", "First", "Second", "Third", "Fourth", "Why", "How", "What", "When", "Where", "Here",
    }
    for cand in corp:
        if cand not in stop and cand.upper() not in stop:
            return cand.lower().replace(" ", "_")
    return _normalize_cluster_key(text, n_tokens=6)


_HTML_IMAGE_PAT = re.compile(r"(<img|&lt;img|<table|&lt;table|\bsrc\s*=)", re.I)
_MISSING_MEDIA_PAT = re.compile(r"(详见下表|如下表所示|见下表|如下图所示|见下图|如图所示|承上题|接上题)", re.I)
_POSITIONAL_OPT_PAT = re.compile(
    r"(以上都|以上均|以上说法均|以上选项均|上述都|上述均|上述说法均|以上全|全部正确|都不正确|均不正确|都不对|均不对|"
    r"all of the above|none of the above|both\s+[a-d]\s+and\s+[a-d]|[a-d],\s*[a-d],?\s+and\s+[a-d]|^[a-d]\s*[和与及&]\s*[a-d]$)",
    re.I,
)


def _clean_html_text(text: str) -> str:
    # Unescape twice to clean double-escaped entities like "&amp;nbsp;"
    s = html.unescape(html.unescape(str(text or "")))
    return re.sub(r"\s+", " ", s.replace("\xa0", " ")).strip()


def _has_html_or_positional_defect(stem: str, choices: dict[str, str]) -> bool:
    if _HTML_IMAGE_PAT.search(stem) or any(_HTML_IMAGE_PAT.search(v) for v in choices.values()):
        return True
    if _MISSING_MEDIA_PAT.search(stem):
        return True
    if any(_POSITIONAL_OPT_PAT.search(v) for v in choices.values()):
        return True
    return False


def _format_table_compact(table: list[list[Any]], max_rows: int = 60) -> str:
    lines: list[str] = []
    for row in table[:max_rows]:
        cells = [str(c).strip().replace("\n", " ") for c in row]
        lines.append(" | ".join(cells))
    if len(table) > max_rows:
        lines.append(f"... ({len(table) - max_rows} more rows omitted)")
    return "\n".join(lines)


def _parse_numeric_answer(
    raw_val: Any,
    raw_str: str = "",
    verify_against_str: bool = False,
) -> tuple[float | None, str, int]:
    """Parse numeric answer, preserve scale/percent suffix, choose safe decimals, and reject contradictory labels."""
    if isinstance(raw_val, bool):
        return None, "", 2
    s = str(raw_str or raw_val or "").strip()
    low_s = s.lower()
    is_pct = s.endswith("%") or "percent" in low_s

    # Preserve explicit unit suffix if present in raw answer string (e.g. "million", "billion")
    unit_suffix = "%" if is_pct else ""
    if not is_pct:
        for u in ("billion", "million", "thousand"):
            if re.search(rf"\b{u}\b", low_s):
                unit_suffix = f" {u}"
                break

    val: float | None = None
    if isinstance(raw_val, (int, float)) and math.isfinite(raw_val):
        val = float(raw_val)
        str_num: float | None = None
        m = re.search(r"-?\d+(?:\.\d+)?", s.replace(",", ""))
        if m:
            str_num = float(m.group(0))
            if s.startswith("(") and s.endswith(")"):
                str_num = -abs(str_num)
        if is_pct and str_num is not None:
            # Handle both positive and sign-flipped ratios (e.g. raw_str="16.7%", exe_ans=-0.16667)
            if abs(abs(val) * 100.0 - abs(str_num)) < max(0.6, abs(str_num) * 0.08):
                val = val * 100.0
            elif abs(abs(val) - abs(str_num)) > max(0.6, abs(str_num) * 0.12):
                if verify_against_str:
                    return None, "", 2
        elif verify_against_str and str_num is not None:
            # Reject upstream FinQA corrupted rows where exe_ans and human answer disagree wildly
            if abs(abs(val) - abs(str_num)) > max(0.5, abs(str_num) * 0.12):
                return None, "", 2
    else:
        cleaned = s.replace(",", "").replace("$", "").replace("%", "").strip()
        m = re.match(r"^-?\d+(?:\.\d+)?$", cleaned)
        if m:
            cand = float(cleaned)
            if math.isfinite(cand):
                val = cand

    if val is None:
        return None, "", 2

    # Keep 4 decimals for very small non-zero ratios (e.g., 0.00258) so they never round to "0.00"
    decimals = 4 if (0.0 < abs(val) < 0.05) else 2
    return val, unit_suffix, decimals


# ---------------------------------------------------------------------------
# Board ① basic_finance converters: CFLUE, FinEval, FinBen CFA
# ---------------------------------------------------------------------------


def convert_cflue_rows(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    records: list[dict[str, Any]] = []
    for idx, row in enumerate(rows):
        q_text = str(row.get("question") or "").strip()
        raw_choices = row.get("choices")
        ans = str(row.get("answer") or "").strip().upper()
        if not q_text or not raw_choices or not ans:
            continue

        choices: dict[str, str] = {}
        if isinstance(raw_choices, str):
            parsed = None
            try:
                parsed = json.loads(raw_choices)
            except Exception:
                try:
                    parsed = ast.literal_eval(raw_choices)
                except Exception:
                    parsed = None
            if isinstance(parsed, dict):
                choices = {str(k).strip().upper(): str(v).strip() for k, v in parsed.items() if str(v).strip()}
            elif isinstance(parsed, list):
                choices = {chr(ord("A") + i): str(v).strip() for i, v in enumerate(parsed) if str(v).strip()}
            else:
                # Fallback parse for "A. ... \n B. ..." format
                for m in re.finditer(r"([A-F])[.、:：]\s*(.+?)(?=(?:\n[A-F][.、:：])|$)", raw_choices, re.S):
                    choices[m.group(1)] = m.group(2).strip()
        elif isinstance(raw_choices, dict):
            choices = {str(k).strip().upper(): str(v).strip() for k, v in raw_choices.items() if str(v).strip()}
        elif isinstance(raw_choices, list):
            for i, v in enumerate(raw_choices):
                if str(v).strip():
                    choices[chr(ord("A") + i)] = str(v).strip()

        # Restrict to single-choice questions with >= 2 distinct non-empty choices
        if _has_html_or_positional_defect(q_text, choices):
            continue
        q_text = _clean_html_text(q_text)
        choices = {k: _clean_html_text(v) for k, v in choices.items() if _clean_html_text(v)}
        if len(choices) < 2 or len(ans) != 1 or ans not in choices:
            continue
        if len({v.lower() for v in choices.values()}) < len(choices):
            continue
        if _has_html_or_positional_defect(q_text, choices):
            continue

        sid = f"cflue_{idx:06d}"
        criteria, key_map = deterministic_option_order(sid, choices)
        group_id = f"cflue:{_normalize_cluster_key(q_text, n_tokens=48)}"
        split = assign_grouped_split(group_id)

        records.append(
            {
                "sample_id": sid,
                "board": "basic_finance",
                "split": split,
                "as_of_date": "2024-03-01",
                "static_grouped_holdout": True,
                "entity_group_id": group_id,
                "source": "DianJin/CFLUE",
                "state": {
                    "lang": "zh",
                    "domain": str(row.get("科目") or row.get("名称") or row.get("task") or row.get("subject") or "financial_knowledge"),
                    "stem": q_text,
                },
                "questions": {
                    "ans": {
                        "type": "choice",
                        "instructions": "请根据金融专业知识与会计/市场规则，选择唯一正确选项。",
                        "criteria": criteria,
                    }
                },
                "ground_truth": {"ans": key_map[ans]},
            }
        )
    return records


def convert_mmlu_finance_rows(rows: list[dict[str, Any]], source_name: str = "cais/mmlu") -> list[dict[str, Any]]:
    records: list[dict[str, Any]] = []
    for idx, row in enumerate(rows):
        q_text = str(row.get("question") or "").strip()
        raw_choices = row.get("choices")
        ans_idx = row.get("answer")
        subj = str(row.get("subject") or row.get("_hf_config") or "finance").strip()
        if not q_text or not isinstance(raw_choices, list) or len(raw_choices) < 2:
            continue
        if isinstance(ans_idx, str) and ans_idx.upper() in ("A", "B", "C", "D"):
            ans_idx = ord(ans_idx.upper()) - ord("A")
        if not isinstance(ans_idx, int) or not (0 <= ans_idx < len(raw_choices)):
            continue
        choices = {
            chr(ord("A") + i): _clean_html_text(str(c))
            for i, c in enumerate(raw_choices)
            if _clean_html_text(str(c))
        }
        q_text = _clean_html_text(q_text)
        ans_key = chr(ord("A") + ans_idx)
        if ans_key not in choices or len({v.lower() for v in choices.values()}) < len(choices):
            continue
        if _has_html_or_positional_defect(q_text, choices):
            continue

        sid = f"mmlu_{subj}_{idx:05d}"
        criteria, key_map = deterministic_option_order(sid, choices)
        group_id = f"mmlu:{subj}:{_normalize_cluster_key(q_text, n_tokens=48)}"
        split = assign_grouped_split(group_id)
        records.append(
            {
                "sample_id": sid,
                "board": "basic_finance",
                "split": split,
                "as_of_date": "2021-01-01",
                "static_grouped_holdout": True,
                "entity_group_id": group_id,
                "source": f"{source_name}/{subj}",
                "state": {"lang": "en", "domain": subj, "stem": q_text},
                "questions": {
                    "ans": {
                        "type": "choice",
                        "instructions": "Select the single best answer based on accounting, finance, and economics principles.",
                        "criteria": criteria,
                    }
                },
                "ground_truth": {"ans": key_map[ans_key]},
            }
        )
    return records


def convert_finben_cfa_rows(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    records: list[dict[str, Any]] = []
    for idx, row in enumerate(rows):
        query = str(row.get("query") or row.get("text") or "").strip()
        raw_choices = row.get("choices")
        gold = row.get("gold")
        answer_str = str(row.get("answer") or "").strip()
        if not query:
            continue

        # Parse inline choices (A: ... B: ... C: ...) from CFA query when choices list is just ["A","B","C"]
        inline_opts: dict[str, str] = {}
        for m in re.finditer(r"(?:^|\n)\s*([A-D])\s*[:.)]\s*(.+?)(?=(?:\n\s*[A-D]\s*[:.)])|\n\s*Answer|$)", query, re.S):
            inline_opts[m.group(1).upper()] = m.group(2).strip()

        choices: dict[str, str] = {}
        ans_key: str | None = None
        if len(inline_opts) >= 2:
            choices = inline_opts
            # Strip options block from stem to avoid duplicating choices in state
            stem = re.split(r"\n\s*A\s*[:.)]", query, maxsplit=1)[0].strip()
            if isinstance(raw_choices, list) and isinstance(gold, int) and 0 <= gold < len(raw_choices):
                cand = str(raw_choices[gold]).strip().upper()[:1]
                if cand in choices:
                    ans_key = cand
            if ans_key is None and answer_str:
                cand = answer_str.upper()[:1]
                if cand in choices:
                    ans_key = cand
        elif isinstance(raw_choices, list) and len(raw_choices) >= 2:
            stem = query
            for i, c in enumerate(raw_choices):
                choices[chr(ord("A") + i)] = str(c).strip()
            if isinstance(gold, int) and 0 <= gold < len(raw_choices):
                ans_key = chr(ord("A") + gold)
            elif answer_str in raw_choices:
                ans_key = chr(ord("A") + raw_choices.index(answer_str))
        else:
            continue

        if not ans_key or ans_key not in choices:
            continue

        sid = f"finben_cfa_{idx:05d}"
        criteria, key_map = deterministic_option_order(sid, choices)
        group_id = f"finben_cfa:{_normalize_cluster_key(stem, n_tokens=48)}"
        split = assign_grouped_split(group_id)

        records.append(
            {
                "sample_id": sid,
                "board": "basic_finance",
                "split": split,
                "as_of_date": "2024-06-01",
                "static_grouped_holdout": True,
                "entity_group_id": group_id,
                "source": "TheFinAI/flare-cfa",
                "state": {"lang": "en", "domain": "CFA", "stem": stem},
                "questions": {
                    "ans": {
                        "type": "choice",
                        "instructions": "Select the single best answer based on financial principles and CFA standards.",
                        "criteria": criteria,
                    }
                },
                "ground_truth": {"ans": key_map[ans_key]},
            }
        )
    return records


# ---------------------------------------------------------------------------
# Board ② factor converters: FinQA, TAT-QA
# ---------------------------------------------------------------------------


def convert_finqa_items(items: list[dict[str, Any]], max_items: int = 0) -> list[dict[str, Any]]:
    records: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    for idx, item in enumerate(items):
        if max_items > 0 and len(records) >= max_items:
            break
        qa = item.get("qa") or {}
        question = str(qa.get("question") or "").strip()
        exe_ans = qa.get("exe_ans")
        ans_str = str(qa.get("answer") or "").strip()
        if not question or exe_ans is None:
            continue

        raw_id = str(item.get("id") or f"row_{idx}")
        if raw_id in seen_ids:
            continue
        seen_ids.add(raw_id)

        filename = str(item.get("filename") or raw_id)
        parts = filename.replace("\\", "/").split("/")
        # Group strictly by company + fiscal year annual filing (e.g., AAPL_2018)
        if len(parts) >= 2:
            group_id = f"finqa:{parts[0].upper()}_{parts[1]}"
        else:
            group_id = f"finqa:{_normalize_cluster_key(filename, n_tokens=4)}"
        split = assign_grouped_split(group_id)

        pre_text = " ".join(str(x).strip() for x in (item.get("pre_text") or []) if str(x).strip())[:20000]
        post_text = " ".join(str(x).strip() for x in (item.get("post_text") or []) if str(x).strip())[:20000]
        table_md = _format_table_compact(item.get("table") or [])
        state = {
            "lang": "en",
            "filing_ref": filename,
            "pre_text": pre_text,
            "table": table_md,
            "post_text": post_text,
            "question": question,
        }

        sid = f"finqa_{hashlib.sha1(raw_id.encode('utf-8')).hexdigest()[:12]}"
        low_ans = str(exe_ans).strip().lower()
        if low_ans in ("yes", "no"):
            records.append(
                {
                    "sample_id": sid,
                    "board": "factor",
                    "split": split,
                    "as_of_date": "2021-11-01",
                    "static_grouped_holdout": True,
                    "entity_group_id": group_id,
                    "source": "czyssrs/FinQA",
                    "state": state,
                    "questions": {
                        "ans": {
                            "type": "noul",
                            "instructions": f"Answer yes or no based strictly on the filing table and text: {question}",
                        }
                    },
                    "ground_truth": {"ans": low_ans == "yes"},
                    "routing_gt": {"primary": "E1_factor", "auxiliary": []},
                }
            )
            continue

        val, suffix, decs = _parse_numeric_answer(exe_ans, ans_str, verify_against_str=True)
        if val is None:
            continue

        raw_opts = make_accounting_choices(val, decimals=decs, unit_suffix=suffix, seed_key=sid)
        criteria, key_map = deterministic_option_order(sid, raw_opts)
        records.append(
            {
                "sample_id": sid,
                "board": "factor",
                "split": split,
                "as_of_date": "2021-11-01",
                "static_grouped_holdout": True,
                "entity_group_id": group_id,
                "source": "czyssrs/FinQA",
                "state": state,
                "questions": {
                    "ans": {
                        "type": "choice",
                        "instructions": f"Compute the financial metric from the report and select the exact value: {question}",
                        "criteria": criteria,
                    }
                },
                "ground_truth": {"ans": key_map["opt_true"]},
                "routing_gt": {"primary": "E1_factor", "auxiliary": []},
            }
        )
    return records


def convert_tatqa_docs(docs: list[dict[str, Any]], max_items: int = 0) -> list[dict[str, Any]]:
    records: list[dict[str, Any]] = []
    scale_map = {"": "", "percent": "%", "thousand": " thousand", "million": " million", "billion": " billion"}
    for doc_idx, doc in enumerate(docs):
        table_obj = doc.get("table") or {}
        table_uid = str(table_obj.get("uid") or f"doc_{doc_idx}")
        group_id = f"tatqa:{table_uid}"
        split = assign_grouped_split(group_id)

        table_md = _format_table_compact(table_obj.get("table") or [])
        paras = sorted(doc.get("paragraphs") or [], key=lambda p: p.get("order", 0))
        para_text = "\n".join(str(p.get("text") or "").strip() for p in paras if str(p.get("text") or "").strip())[:20000]

        for q in doc.get("questions") or []:
            if max_items > 0 and len(records) >= max_items:
                return records
            if str(q.get("answer_type") or "") != "arithmetic":
                continue
            q_text = str(q.get("question") or "").strip()
            ans = q.get("answer")
            scale = str(q.get("scale") or "").strip().lower()
            val, detected_suffix, decs = _parse_numeric_answer(ans)
            if not q_text or val is None:
                continue

            suffix = scale_map.get(scale, f" {scale}" if scale else detected_suffix)
            q_uid = str(q.get("uid") or f"{table_uid}_{len(records)}")
            sid = f"tatqa_{hashlib.sha1(q_uid.encode('utf-8')).hexdigest()[:12]}"
            raw_opts = make_accounting_choices(val, decimals=decs, unit_suffix=suffix, seed_key=sid)
            criteria, key_map = deterministic_option_order(sid, raw_opts)

            records.append(
                {
                    "sample_id": sid,
                    "board": "factor",
                    "split": split,
                    "as_of_date": "2021-08-01",
                    "static_grouped_holdout": True,
                    "entity_group_id": group_id,
                    "source": "NExTplusplus/TAT-QA",
                    "state": {
                        "lang": "en",
                        "table_uid": table_uid,
                        "table": table_md,
                        "paragraphs": para_text,
                        "question": q_text,
                    },
                    "questions": {
                        "ans": {
                            "type": "choice",
                            "instructions": f"Perform financial ratio/statement reconciliation and choose the exact result: {q_text}",
                            "criteria": criteria,
                        }
                    },
                    "ground_truth": {"ans": key_map["opt_true"]},
                    "routing_gt": {"primary": "E1_factor", "auxiliary": []},
                }
            )
    return records


# ---------------------------------------------------------------------------
# Board ③ market converter: FOMC Hawkish / Neutral / Dovish
# ---------------------------------------------------------------------------


def convert_fomc_rows(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    records: list[dict[str, Any]] = []
    criteria = {
        "dovish": "Dovish (accommodative / easing bias)",
        "neutral": "Neutral (balanced / data-dependent)",
        "hawkish": "Hawkish (tightening / inflation-fighting bias)",
    }
    label_aliases = {
        "0": "dovish",
        "dovish": "dovish",
        "1": "hawkish",
        "hawkish": "hawkish",
        "2": "neutral",
        "neutral": "neutral",
    }
    for idx, row in enumerate(rows):
        sentence = str(row.get("sentence") or row.get("text") or row.get("query") or "").strip()
        if not sentence:
            continue
        # Strip FinBen prompt wrapper if present
        if "\nText:" in sentence:
            sentence = sentence.split("\nText:", 1)[1].split("\nAnswer:", 1)[0].strip()

        raw_lbl = row.get("answer")
        if raw_lbl is None or str(raw_lbl).strip() == "":
            raw_lbl = row.get("label")
        if raw_lbl is None and isinstance(row.get("gold"), int) and isinstance(row.get("choices"), list):
            g = row["gold"]
            if 0 <= g < len(row["choices"]):
                raw_lbl = row["choices"][g]

        lbl = label_aliases.get(("" if raw_lbl is None else str(raw_lbl)).strip().lower())
        if lbl not in criteria:
            continue

        year_or_date = str(row.get("date") or row.get("year") or "").strip()
        doc_key = year_or_date if year_or_date else _normalize_cluster_key(sentence, n_tokens=24)
        group_id = f"fomc:{doc_key}"
        split = assign_grouped_split(group_id)
        sid = f"fomc_{idx:05d}"

        records.append(
            {
                "sample_id": sid,
                "board": "market",
                "split": split,
                "as_of_date": "2023-07-01",
                "static_grouped_holdout": True,
                "entity_group_id": group_id,
                "source": "gtfintechlab/FOMC",
                "state": {
                    "lang": "en",
                    "task": "central_bank_stance",
                    "text": sentence,
                },
                "questions": {
                    "stance": {
                        "type": "choice",
                        "instructions": "Classify the monetary policy stance of this Federal Reserve / FOMC statement.",
                        "criteria": criteria,
                    }
                },
                "ground_truth": {"stance": lbl},
                "routing_gt": {"primary": "E2_macro_event", "auxiliary": []},
            }
        )
    return records


# ---------------------------------------------------------------------------
# Board ④ text converters: Financial PhraseBank (FPB) & FiQA-SA
# ---------------------------------------------------------------------------


def convert_sentiment_rows(rows: list[dict[str, Any]], source_tag: str, source_name: str) -> list[dict[str, Any]]:
    records: list[dict[str, Any]] = []
    criteria = {
        "negative": "Negative financial sentiment / adverse impact",
        "neutral": "Neutral financial sentiment / factual update",
        "positive": "Positive financial sentiment / favorable impact",
    }
    label_aliases = {
        "0": "negative",
        "negative": "negative",
        "bearish": "negative",
        "1": "neutral",
        "neutral": "neutral",
        "2": "positive",
        "positive": "positive",
        "bullish": "positive",
    }

    for idx, row in enumerate(rows):
        text = str(row.get("sentence") or row.get("text") or row.get("query") or "").strip()
        if not text:
            continue
        if "\nText:" in text:
            text = text.split("\nText:", 1)[1].split("\nAnswer:", 1)[0].strip()

        raw_lbl = row.get("answer")
        if raw_lbl is None or str(raw_lbl).strip() == "":
            raw_lbl = row.get("label")
        if raw_lbl is None and isinstance(row.get("gold"), int) and isinstance(row.get("choices"), list):
            g = row["gold"]
            if 0 <= g < len(row["choices"]):
                raw_lbl = row["choices"][g]

        lbl = label_aliases.get(("" if raw_lbl is None else str(raw_lbl)).strip().lower())
        if lbl not in criteria:
            continue

        raw_ent = str(row.get("target") or "").strip() or _extract_entity_hint(text)
        # Canonicalize entity across all text sources (strip leading '$', lowercase) so AAPL never straddles splits
        canon_ent = re.sub(r"[^a-z0-9_]+", "_", raw_ent.lstrip("$").lower()).strip("_") or _normalize_cluster_key(text, n_tokens=6)
        group_id = f"text_entity:{canon_ent}"
        split = assign_grouped_split(group_id)
        sid = f"{source_tag}_{idx:05d}"

        state_obj: dict[str, Any] = {
            "lang": "en",
            "task": "financial_news_sentiment",
            "text": text,
        }
        target_name = str(row.get("target") or "").strip()
        if target_name:
            state_obj["target_entity"] = target_name
            instr = f"Assess the financial sentiment and likely short-term impact of this news/headline toward '{target_name}'."
        else:
            instr = "Assess the financial sentiment and likely short-term impact of this news/headline."

        records.append(
            {
                "sample_id": sid,
                "board": "text",
                "split": split,
                "as_of_date": "2023-06-01",
                "static_grouped_holdout": True,
                "entity_group_id": group_id,
                "source": source_name,
                "state": state_obj,
                "questions": {
                    "sentiment": {
                        "type": "choice",
                        "instructions": instr,
                        "criteria": criteria,
                    }
                },
                "ground_truth": {"sentiment": lbl},
                "routing_gt": {"primary": "E2_macro_event", "auxiliary": []},
            }
        )
    return records


def convert_twitter_fin_sentiment_rows(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Convert `zeroshot/twitter-financial-news-sentiment` (0=Bearish/negative, 1=Bullish/positive, 2=Neutral)."""
    remapped = []
    seen_texts: set[str] = set()
    lbl_map = {0: "negative", 1: "positive", 2: "neutral", "0": "negative", "1": "positive", "2": "neutral"}
    for r in rows:
        lbl = lbl_map.get(r.get("label"))
        if lbl is None:
            continue
        # Strip dead t.co/http short URLs and normalize whitespace
        clean_txt = re.sub(r"https?://\S+", "", str(r.get("text", "")))
        clean_txt = re.sub(r"\s+", " ", clean_txt).strip()
        if len(clean_txt) < 8:
            continue
        key = clean_txt.lower()
        if key in seen_texts:
            continue
        seen_texts.add(key)
        remapped.append({"text": clean_txt, "answer": lbl})
    return convert_sentiment_rows(remapped, "tfns", "zeroshot/twitter-financial-news-sentiment")


def convert_fiqa2018_rows(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Convert `pauri32/fiqa-2018` using official label mapping (0=positive, 1=neutral, 2=negative) + target entity."""
    remapped = []
    seen_sentences: set[str] = set()
    lbl_map = {0: "positive", 1: "neutral", 2: "negative", "0": "positive", "1": "neutral", "2": "negative"}
    for r in rows:
        txt = re.sub(r"https?://\S+", "", str(r.get("sentence") or r.get("text") or ""))
        txt = re.sub(r"\s+", " ", txt).strip()
        if len(txt) < 8:
            continue
        # Keep one clean record per unique sentence so multi-target rows never split the same text across train/test
        sent_key = txt.lower()
        if sent_key in seen_sentences:
            continue
        seen_sentences.add(sent_key)

        lbl = lbl_map.get(r.get("label"))
        if lbl is None:
            sc = r.get("sentiment_score")
            if sc is None:
                continue
            val = float(sc)
            lbl = "positive" if val > 0.10 else ("negative" if val < -0.10 else "neutral")
        remapped.append({"text": txt, "target": str(r.get("target") or "").strip(), "answer": lbl})
    return convert_sentiment_rows(remapped, "fiqa18", "pauri32/fiqa-2018")


# ---------------------------------------------------------------------------
# Offline synthetic smoke fixtures (for zero-network unit & CI verification)
# ---------------------------------------------------------------------------


def generate_offline_demo_records() -> list[dict[str, Any]]:
    """Generate realistic multi-entity static records across all 4 static boards for offline tests."""
    recs: list[dict[str, Any]] = []

    # ① basic_finance (distinct stems so neither entity clustering nor 13-gram quarantine collapses them)
    bf_templates = [
        ("权责发生制", "合同负债", "预付货款入账确认"),
        ("资本充足率", "核心一级资本", "银行资本监管底线"),
        ("固定收益久期", "修正久期", "利率一阶价格敏感度"),
        ("期权希腊字母", "Delta敏感度", "标的涨跌对应期权变动"),
        ("期货风控机制", "逐日盯市", "当日无负债结算"),
        ("估值折现体系", "加权平均资本成本", "企业自由现金流贴现"),
        ("A股交易规则", "涨跌幅限制", "主板日内价格区间"),
        ("央行货币工具", "存款准备金率", "超额准备金直接调节"),
        ("杜邦分析框架", "净资产收益率", "净利率周转率权益乘数"),
        ("市场有效理论", "半强式有效", "股价反映公开历史信息"),
    ]
    bf_rows = [
        {
            "question": f"题{i+1}：{bf_templates[i % len(bf_templates)][0]}情景{2015 + i}中涉及{bf_templates[i % len(bf_templates)][2]}，对应哪项概念？",
            "choices": {
                "A": bf_templates[i % len(bf_templates)][1],
                "B": f"干扰项甲_{i}",
                "C": f"干扰项乙_{i}",
                "D": f"干扰项丙_{i}",
            },
            "answer": "A",
            "subject": bf_templates[i % len(bf_templates)][0],
        }
        for i in range(40)
    ]
    recs.extend(convert_cflue_rows(bf_rows))

    # ② factor (FinQA-style company-year grouped)
    finqa_demo = []
    sectors = ["semiconductor", "biotech", "logistics", "utilities", "cloud", "retail", "aerospace", "telecom"]
    for i in range(1, 35):
        ticker = f"CORP{i:02d}"
        sec = sectors[i % len(sectors)]
        rev_curr = 100.0 + i * 7.5
        rev_prev = 90.0 + i * 6.0
        growth = (rev_curr - rev_prev) / rev_prev
        for q_no in (1, 2):
            finqa_demo.append(
                {
                    "id": f"{ticker}_2023_p{q_no}",
                    "filename": f"{ticker}/2023/page_{q_no}.pdf",
                    "pre_text": [f"Issuer {ticker} ({sec} division #{i}) booked annual sales of ${rev_curr:.1f}M versus prior ${rev_prev:.1f}M."],
                    "table": [[f"{ticker} Line", "FY22", "FY23"], [f"{sec} sales", f"{rev_prev:.1f}", f"{rev_curr:.1f}"]],
                    "post_text": [f"Segment {sec} CFO for {ticker} highlighted cost discipline across plant #{i*3+q_no}."],
                    "qa": {
                        "question": f"Compute {ticker} ({sec}) annual percentage sales growth on schedule {q_no}?",
                        "answer": f"{growth * 100:.2f}%",
                        "exe_ans": growth,
                    },
                }
            )
    recs.extend(convert_finqa_items(finqa_demo))

    # ③ market (FOMC-style date grouped, distinct sentences)
    stances = ["dovish", "neutral", "hawkish"]
    fomc_demo = [
        {
            "date": f"202{(i % 3) + 1}-{(i % 12) + 1:02d}-{(i % 20) + 1:02d}",
            "sentence": (
                f"FOMC-{i:02d}: Core CPI rose {2.5 + i * 0.05:.2f}% in district {i}; tighter policy rate warranted."
                if stances[i % 3] == "hawkish"
                else (
                    f"FOMC-{i:02d}: Payroll growth slowed to {80 + i}k in district {i}; accommodative rate cut appropriate."
                    if stances[i % 3] == "dovish"
                    else f"FOMC-{i:02d}: Balanced growth {1.8 + i * 0.02:.2f}% in district {i}; policy stance remains data dependent."
                )
            ),
            "answer": stances[i % 3],
        }
        for i in range(1, 41)
    ]
    recs.extend(convert_fomc_rows(fomc_demo))

    # ④ text (FPB/FiQA-style entity grouped)
    sents = ["negative", "neutral", "positive"]
    news_templates = {
        "positive": "upgraded annual EBITDA outlook by {pct}% following record backlog in region {reg}.",
        "negative": "slashed quarterly margin forecast by {pct}% due to supply bottlenecks in region {reg}.",
        "neutral": "filed routine governance disclosure for board election #{pct} in jurisdiction {reg}.",
    }
    fpb_demo = [
        {
            "sentence": f"NordicTech{i} Oyj " + news_templates[sents[i % 3]].format(pct=5 + i, reg=f"R{i}"),
            "answer": sents[i % 3],
        }
        for i in range(1, 41)
    ]
    recs.extend(convert_sentiment_rows(fpb_demo, "fpb", "offline_demo/fpb"))
    return recs


# ---------------------------------------------------------------------------
# End-to-end packaging, 13-gram quarantine, flip-variant generation & sealing
# ---------------------------------------------------------------------------


def package_static_boards(
    all_records: list[dict[str, Any]],
    out_dir: Path,
    flip_probe_limit_per_board: int = 100,
    max_overlap: float = 0.05,
    source_log: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Validate, decontaminate train vs sealed calib/test, emit dist/ & sealed/ files, and write manifest."""
    by_board_split: dict[str, dict[str, list[dict[str, Any]]]] = {
        b: {"train": [], "calib": [], "test": []} for b in STATIC_BOARDS
    }

    for rec in all_records:
        b = rec["board"]
        if b not in by_board_split:
            raise ValueError(f"Unexpected static board '{b}'")
        errs = validate_record(rec, guard=None)
        if errs:
            raise ValueError(f"Invalid record {rec.get('sample_id')}: {errs}")
        by_board_split[b][rec["split"]].append(rec)

    # 1. Stage-1 quarantine: ensure calib has <= max_overlap against test
    test_guard = ContaminationGuard(n=13)
    for b in STATIC_BOARDS:
        for rec in by_board_split[b]["test"]:
            test_guard.index_benchmark_text(extract_content_text(rec["state"]))

    calib_quarantined_counts: dict[str, int] = {}
    for b in STATIC_BOARDS:
        clean_calib: list[dict[str, Any]] = []
        cq_cnt = 0
        for rec in by_board_split[b]["calib"]:
            if test_guard.overlap_ratio(extract_content_text(rec["state"])) > max_overlap:
                cq_cnt += 1
                continue
            clean_calib.append(rec)
        by_board_split[b]["calib"] = clean_calib
        calib_quarantined_counts[b] = cq_cnt

    # 2. Build global 13-gram contamination index from ALL sealed (clean_calib + test) texts
    guard = ContaminationGuard(n=13)
    sealed_text_count = 0
    for b in STATIC_BOARDS:
        for rec in by_board_split[b]["calib"] + by_board_split[b]["test"]:
            guard.index_benchmark_text(extract_content_text(rec["state"]))
            sealed_text_count += 1

    # 3. Stage-2 quarantine: drop any train sample whose overlap with sealed (calib+test) exceeds threshold
    quarantined_counts: dict[str, int] = {}
    for b in STATIC_BOARDS:
        clean_train: list[dict[str, Any]] = []
        q_cnt = 0
        for rec in by_board_split[b]["train"]:
            if guard.overlap_ratio(extract_content_text(rec["state"])) > max_overlap:
                q_cnt += 1
                continue
            clean_train.append(rec)
        by_board_split[b]["train"] = clean_train
        quarantined_counts[b] = q_cnt

    # 3. Verify strict disjointness & zero contamination across all boards
    all_train = [r for b in STATIC_BOARDS for r in by_board_split[b]["train"]]
    all_calib = [r for b in STATIC_BOARDS for r in by_board_split[b]["calib"]]
    all_test = [r for b in STATIC_BOARDS for r in by_board_split[b]["test"]]
    disjoint_errs = verify_split_disjointness(all_train, all_calib, all_test, check_contamination=True, max_overlap=max_overlap)
    if disjoint_errs:
        raise RuntimeError(f"Split disjointness audit FAILED: {disjoint_errs}")

    # 4. Write physically separated dist/train and sealed/{calib,test}_{inputs,truth}
    dist_train_dir = out_dir / "dist" / "train"
    sealed_dir = out_dir / "sealed"
    dirs = [
        dist_train_dir,
        sealed_dir / "calib_inputs",
        sealed_dir / "calib_truth",
        sealed_dir / "test_inputs",
        sealed_dir / "test_truth",
        sealed_dir / "test_flip_inputs",
        sealed_dir / "test_flip_truth",
    ]
    for d in dirs:
        d.mkdir(parents=True, exist_ok=True)

    def _write_jsonl(path: Path, recs: list[dict[str, Any]]) -> str:
        with path.open("w", encoding="utf-8") as f:
            for r in recs:
                f.write(json.dumps(r, ensure_ascii=False) + "\n")
        return sha256_file(path)

    file_hashes: dict[str, str] = {}
    board_summary: dict[str, Any] = {}

    for b in STATIC_BOARDS:
        tr = by_board_split[b]["train"]
        ca = by_board_split[b]["calib"]
        te = by_board_split[b]["test"]

        p_tr = dist_train_dir / f"{b}.jsonl"
        p_ci = sealed_dir / "calib_inputs" / f"{b}.jsonl"
        p_ct = sealed_dir / "calib_truth" / f"{b}.jsonl"
        p_ti = sealed_dir / "test_inputs" / f"{b}.jsonl"
        p_tt = sealed_dir / "test_truth" / f"{b}.jsonl"

        file_hashes[str(p_tr.relative_to(out_dir)).replace("\\", "/")] = _write_jsonl(p_tr, tr)
        file_hashes[str(p_ci.relative_to(out_dir)).replace("\\", "/")] = _write_jsonl(
            p_ci, [strip_truth_for_blind_input(r) for r in ca]
        )
        file_hashes[str(p_ct.relative_to(out_dir)).replace("\\", "/")] = _write_jsonl(
            p_ct, [extract_sealed_truth(r) for r in ca]
        )
        file_hashes[str(p_ti.relative_to(out_dir)).replace("\\", "/")] = _write_jsonl(
            p_ti, [strip_truth_for_blind_input(r) for r in te]
        )
        file_hashes[str(p_tt.relative_to(out_dir)).replace("\\", "/")] = _write_jsonl(
            p_tt, [extract_sealed_truth(r) for r in te]
        )

        # Deterministic cyclic option-flip probes on sealed test subset (for Flip Consistency & PriDe)
        flip_variants: list[dict[str, Any]] = []
        choice_te = [r for r in te if len(r["questions"]) == 1 and next(iter(r["questions"].values()))["type"] == "choice"]
        for r in choice_te[:flip_probe_limit_per_board]:
            flip_variants.extend(build_option_flip_variants(r))

        p_fi = sealed_dir / "test_flip_inputs" / f"{b}.jsonl"
        p_ft = sealed_dir / "test_flip_truth" / f"{b}.jsonl"
        file_hashes[str(p_fi.relative_to(out_dir)).replace("\\", "/")] = _write_jsonl(
            p_fi, [strip_truth_for_blind_input(r) for r in flip_variants]
        )
        file_hashes[str(p_ft.relative_to(out_dir)).replace("\\", "/")] = _write_jsonl(
            p_ft, [extract_sealed_truth(r) for r in flip_variants]
        )

        tr_grps = {r.get("entity_group_id") for r in tr if r.get("entity_group_id")}
        ca_grps = {r.get("entity_group_id") for r in ca if r.get("entity_group_id")}
        te_grps = {r.get("entity_group_id") for r in te if r.get("entity_group_id")}
        sources = sorted({str(r.get("source", "unknown")) for r in tr + ca + te})
        board_summary[b] = {
            "sources": sources,
            "train_count": len(tr),
            "calib_count": len(ca),
            "test_count": len(te),
            "test_flip_probe_count": len(flip_variants),
            "calib_quarantined_vs_test": calib_quarantined_counts[b],
            "train_quarantined_13gram": quarantined_counts[b],
            "unique_entity_groups": {"train": len(tr_grps), "calib": len(ca_grps), "test": len(te_grps)},
        }

    # Save one-way hashed 13-gram contamination index
    contam_path = sealed_dir / "contamination_index.json"
    guard.save(
        contam_path,
        metadata={
            "generated_at_utc": dt.datetime.now(dt.timezone.utc).isoformat(),
            "sealed_records_indexed": sealed_text_count,
            "boards": list(STATIC_BOARDS),
        },
    )
    file_hashes[str(contam_path.relative_to(out_dir)).replace("\\", "/")] = sha256_file(contam_path)

    manifest = {
        "schema_version": "kurumi-static-v1",
        "generated_at_utc": dt.datetime.now(dt.timezone.utc).isoformat(),
        "split_policy": "entity_grouped_sha256_80_5_15",
        "contamination_guard": {
            "n_gram": 13,
            "max_overlap_ratio": max_overlap,
            "num_hashed_fingerprints": len(guard.grams),
            "disjointness_verified": True,
        },
        "source_fetch_log": source_log or [],
        "boards": board_summary,
        "sha256": file_hashes,
    }
    manifest_path = sealed_dir / "manifest.json"
    manifest_path.write_text(json.dumps(manifest, indent=2, ensure_ascii=False), encoding="utf-8")
    return manifest


def fetch_all_public_static_records(raw_dir: Path, max_per_source: int = 2000) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Fetch public datasets for Boards ①②③④ from GitHub & HF Datasets Viewer API with caching."""
    all_records: list[dict[str, Any]] = []
    source_log: list[dict[str, Any]] = []

    def _record_status(name: str, board: str, count: int, status: str, detail: str = "") -> None:
        entry = {"source": name, "board": board, "records": count, "status": status, "detail": detail}
        source_log.append(entry)
        print(f"[fetch] {board:14s} | {name:32s} | {status:10s} | {count:5d} | {detail[:120]}", flush=True)

    # ① basic_finance: CFLUE (ZH) + MMLU Accounting/Econ/Finance (EN, ungated)
    for ds_name, cache_name, cfgs, converter in [
        ("DianJin/CFLUE", "cflue_rows.json", ["knowledge", "default"], convert_cflue_rows),
        ("cais/mmlu", "mmlu_accounting_rows.json", ["professional_accounting"], convert_mmlu_finance_rows),
        ("cais/mmlu", "mmlu_macro_rows.json", ["high_school_macroeconomics"], convert_mmlu_finance_rows),
        ("cais/mmlu", "mmlu_econometrics_rows.json", ["econometrics"], convert_mmlu_finance_rows),
    ]:
        try:
            rows = _fetch_hf_rows(ds_name, raw_dir / cache_name, preferred_configs=cfgs, max_rows=max_per_source)
            recs = converter(rows)
            all_records.extend(recs)
            _record_status(f"{ds_name}:{cfgs[0]}", "basic_finance", len(recs), "ok")
        except Exception as exc:
            _record_status(f"{ds_name}:{cfgs[0]}", "basic_finance", 0, "error", str(exc))

    # ② factor: FinQA + TAT-QA (GitHub official JSONs)
    finqa_raw: list[dict[str, Any]] = []
    for key in ("finqa_train", "finqa_dev", "finqa_test"):
        try:
            p = _fetch_cached(GITHUB_RAW_SOURCES[key], raw_dir / f"{key}.json")
            finqa_raw.extend(json.loads(p.read_text(encoding="utf-8")))
        except Exception as exc:
            _record_status(key, "factor", 0, "error", str(exc))
    if finqa_raw:
        recs = convert_finqa_items(finqa_raw, max_items=max_per_source)
        all_records.extend(recs)
        _record_status("czyssrs/FinQA", "factor", len(recs), "ok")

    tatqa_raw: list[dict[str, Any]] = []
    for key in ("tatqa_train", "tatqa_dev"):
        try:
            p = _fetch_cached(GITHUB_RAW_SOURCES[key], raw_dir / f"{key}.json")
            tatqa_raw.extend(json.loads(p.read_text(encoding="utf-8")))
        except Exception as exc:
            _record_status(key, "factor", 0, "error", str(exc))
    if tatqa_raw:
        recs = convert_tatqa_docs(tatqa_raw, max_items=max_per_source)
        all_records.extend(recs)
        _record_status("NExTplusplus/TAT-QA", "factor", len(recs), "ok")

    # ③ market: FOMC Hawkish/Dovish/Neutral
    fomc_done = False
    for ds_name in ("gtfintechlab/fomc_communication",):
        try:
            rows = _fetch_hf_rows(ds_name, raw_dir / f"{ds_name.replace('/', '_')}.json", max_rows=max_per_source)
            recs = convert_fomc_rows(rows)
            if recs:
                all_records.extend(recs)
                _record_status(ds_name, "market", len(recs), "ok")
                fomc_done = True
                break
        except Exception as exc:
            _record_status(ds_name, "market", 0, "fallback_or_error", str(exc))
    if not fomc_done:
        _record_status("FOMC", "market", 0, "unavailable", "FOMC endpoint failed; supply via --extra-jsonl")

    # ④ text: FiQA-2018 + Twitter Financial News Sentiment (direct CSV, zero pagination rate-limit)
    try:
        rows = _fetch_hf_rows(
            "pauri32/fiqa-2018",
            raw_dir / "fiqa2018_rows.json",
            preferred_configs=["default"],
            max_rows=max_per_source,
        )
        recs = convert_fiqa2018_rows(rows)
        all_records.extend(recs)
        _record_status("pauri32/fiqa-2018", "text", len(recs), "ok")
    except Exception as exc:
        _record_status("pauri32/fiqa-2018", "text", 0, "error", str(exc))

    try:
        tfns_rows: list[dict[str, Any]] = []
        for csv_key in ("tfns_valid_csv", "tfns_train_csv"):
            p = _fetch_cached(GITHUB_RAW_SOURCES[csv_key], raw_dir / f"{csv_key}.csv")
            with p.open("r", encoding="utf-8-sig", newline="") as f:
                for row in csv.DictReader(f):
                    tfns_rows.append(row)
                    if max_per_source > 0 and len(tfns_rows) >= max_per_source:
                        break
            if max_per_source > 0 and len(tfns_rows) >= max_per_source:
                break
        recs = convert_twitter_fin_sentiment_rows(tfns_rows)
        all_records.extend(recs)
        _record_status("zeroshot/twitter-financial-news-sentiment", "text", len(recs), "ok")
    except Exception as exc:
        _record_status("zeroshot/twitter-financial-news-sentiment", "text", 0, "error", str(exc))

    return all_records, source_log


def main() -> None:
    parser = argparse.ArgumentParser(description="Build & Seal Kurumi Static Benchmark Boards (①②③④)")
    parser.add_argument("--out-dir", type=Path, default=Path("benchmarks/data"), help="Output root directory")
    parser.add_argument(
        "--max-per-source",
        type=int,
        default=2000,
        help="Max records per public dataset source (0 = full dataset)",
    )
    parser.add_argument(
        "--flip-probes",
        type=int,
        default=100,
        help="Max test questions per board to expand into cyclic option-flip probes",
    )
    parser.add_argument(
        "--offline-demo",
        action="store_true",
        help="Run fully offline with synthetic realistic records to verify pipeline end-to-end",
    )
    parser.add_argument(
        "--fetch-only",
        action="store_true",
        help="Only download raw public datasets into <out-dir>/raw without packaging splits",
    )
    parser.add_argument(
        "--from-cache",
        action="store_true",
        help="Read previously downloaded raw files from <out-dir>/raw without network calls",
    )
    parser.add_argument(
        "--extra-jsonl",
        type=Path,
        nargs="*",
        default=[],
        help="Optional extra contract-compliant static JSONL files to include in grouped split & sealing",
    )
    args = parser.parse_args()

    if args.offline_demo:
        records = generate_offline_demo_records()
        source_log = [{"source": "offline_demo", "board": "all_static_4", "records": len(records), "status": "ok"}]
    else:
        if args.from_cache:
            # Parse strictly from cached raw files (no outbound HTTP)
            raw_dir = args.out_dir / "raw"
            records, source_log = [], []
            cache_specs = [
                ("DianJin/CFLUE", "basic_finance", raw_dir / "cflue_rows.json", convert_cflue_rows),
                ("cais/mmlu:professional_accounting", "basic_finance", raw_dir / "mmlu_accounting_rows.json", convert_mmlu_finance_rows),
                ("cais/mmlu:high_school_macroeconomics", "basic_finance", raw_dir / "mmlu_macro_rows.json", convert_mmlu_finance_rows),
                ("cais/mmlu:econometrics", "basic_finance", raw_dir / "mmlu_econometrics_rows.json", convert_mmlu_finance_rows),
                ("gtfintechlab/fomc_communication", "market", raw_dir / "gtfintechlab_fomc_communication.json", convert_fomc_rows),
                ("pauri32/fiqa-2018", "text", raw_dir / "fiqa2018_rows.json", convert_fiqa2018_rows),
            ]
            for name, board, path, conv in cache_specs:
                if path.exists():
                    recs = conv(json.loads(path.read_text(encoding="utf-8")))
                    records.extend(recs)
                    source_log.append({"source": name, "board": board, "records": len(recs), "status": "cached"})
            tfns_rows: list[dict[str, Any]] = []
            for csv_key in ("tfns_valid_csv", "tfns_train_csv"):
                p = raw_dir / f"{csv_key}.csv"
                if p.exists():
                    with p.open("r", encoding="utf-8-sig", newline="") as f:
                        for row in csv.DictReader(f):
                            tfns_rows.append(row)
                            if args.max_per_source > 0 and len(tfns_rows) >= args.max_per_source:
                                break
                if args.max_per_source > 0 and len(tfns_rows) >= args.max_per_source:
                    break
            if tfns_rows:
                recs = convert_twitter_fin_sentiment_rows(tfns_rows)
                records.extend(recs)
                source_log.append(
                    {"source": "zeroshot/twitter-financial-news-sentiment", "board": "text", "records": len(recs), "status": "cached"}
                )
            finqa_raw = []
            for key in ("finqa_train", "finqa_dev", "finqa_test"):
                p = raw_dir / f"{key}.json"
                if p.exists():
                    finqa_raw.extend(json.loads(p.read_text(encoding="utf-8")))
            if finqa_raw:
                recs = convert_finqa_items(finqa_raw, max_items=args.max_per_source)
                records.extend(recs)
                source_log.append({"source": "czyssrs/FinQA", "board": "factor", "records": len(recs), "status": "cached"})
            tatqa_raw = []
            for key in ("tatqa_train", "tatqa_dev"):
                p = raw_dir / f"{key}.json"
                if p.exists():
                    tatqa_raw.extend(json.loads(p.read_text(encoding="utf-8")))
            if tatqa_raw:
                recs = convert_tatqa_docs(tatqa_raw, max_items=args.max_per_source)
                records.extend(recs)
                source_log.append({"source": "NExTplusplus/TAT-QA", "board": "factor", "records": len(recs), "status": "cached"})
        else:
            records, source_log = fetch_all_public_static_records(
                raw_dir=args.out_dir / "raw",
                max_per_source=args.max_per_source,
            )

    if args.fetch_only:
        print(json.dumps({"fetched_records": len(records), "source_fetch_log": source_log}, indent=2, ensure_ascii=False))
        return

    for extra_p in args.extra_jsonl:
        for line in extra_p.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            r = json.loads(line)
            if r.get("entity_group_id"):
                r["split"] = assign_grouped_split(r["entity_group_id"])
            records.append(r)

    manifest = package_static_boards(
        all_records=records,
        out_dir=args.out_dir,
        flip_probe_limit_per_board=args.flip_probes,
        source_log=source_log,
    )
    print(json.dumps(manifest, indent=2, ensure_ascii=False))


if __name__ == "__main__":
    main()
