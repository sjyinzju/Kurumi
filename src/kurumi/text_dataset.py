"""Read text references in batches and attach only model-safe context to the numeric loader."""

from __future__ import annotations

import hashlib
import json
import os
from collections import OrderedDict, defaultdict
from dataclasses import dataclass
from datetime import date
from pathlib import Path

import pyarrow.dataset as ds

from .cn_m3_industry import OBSERVED_INDUSTRY_COLUMN, observed_industry_file
from .numeric_loader import LoadedBatch, NumericDataset
from .text_input import (
    ALL_CONDITIONS,
    BUDGET,
    COMPACT_TEXT_FORMAT,
    compact_evidence_applicable,
    fact_positions,
    material_keys,
    nonduplicate_news_parts,
    render_evidence,
    text_condition,
)

INDEX_COLUMNS = (
    "sample_id", "instrument_id", "issuer_id", "local_trade_date", "asof_utc", "industry_key", "text_version", "news_refs",
    "announcement_refs", "news_tokens", "announcement_tokens", "news_status", "announcement_status", "selection_hash",
)
DOC_COLUMNS = ("doc_version_id", "available_at", "kind", "input_text")
EXCERPT_COLUMNS = ("input_heading", "input_parts", "evidence_keys")
PART_COLUMNS = ("news_parts", "announcement_parts")
COMPACT_DOC_COLUMNS = ("scope", "issuer_id", "instrument_id", "published_local_day", "targets", "lifetime_days")


@dataclass(frozen=True)
class TextIndexMigration:
    """The caller attests the destination's text-selection rules. Each row is checked during loading."""

    old_sample_id_by_new_id: dict[str, str] | None = None


class NumericTextDataset:
    def __init__(self, numeric, directory, *, migration: TextIndexMigration | None = None, document_cache=8192,
                 _publisher_readback=False):
        self.directory = Path(directory).resolve()
        self.numeric = numeric if hasattr(numeric, "load_batch") else NumericDataset(numeric)
        self._manifest_path = self.directory / "manifest.json"
        self._publish_lock = self.directory.with_name(self.directory.name + ".publishing")
        self._publisher_readback = _publisher_readback
        self._revision = self._stamp()
        self.manifest = json.loads(self._manifest_path.read_text(encoding="utf-8"))
        self.text_version = self.manifest["text_version"]
        self._compact = self.manifest.get("format") == COMPACT_TEXT_FORMAT
        from .cn_m3_context import CONTEXT_FORMAT
        from .cn_m3_event_fusion import (
            DATED_EVENT_FUSION_SELECTIONS,
            DETAIL_EVENT_FUSION_SELECTIONS,
            EVENT_DETAIL_COLUMN,
            EVENT_FUSION_SELECTIONS,
            RETAIN_V1_COLUMN,
            SHARED_FINANCIAL_VALUES_COLUMN,
            SHARED_FINANCIAL_VALUES_SELECTION,
        )
        selection = self.manifest["config"].get("selection")
        self._event_fusion = self._compact and selection in EVENT_FUSION_SELECTIONS
        self._cross_day_fusion = self._compact and selection in DATED_EVENT_FUSION_SELECTIONS
        self._detail_fusion = self._compact and selection in DETAIL_EVENT_FUSION_SELECTIONS
        self._share_financial_values = self._compact and selection == SHARED_FINANCIAL_VALUES_SELECTION
        context = self.manifest["config"].get("context_format")
        if context is not None and (not self._share_financial_values or context != CONTEXT_FORMAT):
            raise ValueError("Unsupported compact text context format")
        self._compact_context = context == CONTEXT_FORMAT
        self._observed_industries = observed_industry_file(self.directory, self.manifest) if self._compact else None
        if self.manifest["config"]["industry_profile"] != self.numeric.industry_profile:
            raise ValueError("Numeric and text industry profiles differ. Rebuild affected text references.")
        if self.numeric.dataset_version == self.manifest["numeric_version"]:
            with (self.numeric.directory / "manifest.json").open("rb") as stream:
                if hashlib.file_digest(stream, "sha256").hexdigest() != self.manifest["numeric_manifest_sha256"]:
                    raise ValueError("Numeric anchor manifest hash changed")
        elif migration is None:
            raise ValueError("A different numeric release requires explicit stable-key migration or an old/new mapping.")
        self.migration = migration
        self.index = ds.dataset(self.directory / "sample_text_index", format="parquet", partitioning="hive")
        self.documents = ds.dataset(self.directory / "documents", format="parquet", partitioning="hive")
        self._prior_rendering = self._cross_day_fusion and RETAIN_V1_COLUMN in self.index.schema.names
        if self._detail_fusion and EVENT_DETAIL_COLUMN not in self.index.schema.names:
            raise ValueError("Event detail selection is missing from the compact release")
        if self._share_financial_values and SHARED_FINANCIAL_VALUES_COLUMN not in self.index.schema.names:
            raise ValueError("Shared financial value selection is missing from the compact release")
        self._has_excerpts = all(k in self.index.schema.names for k in PART_COLUMNS)
        if self._observed_industries and (not self._observed_industries.is_file() or
                                          OBSERVED_INDUSTRY_COLUMN not in self.index.schema.names):
            raise ValueError("Dated industry membership is missing from the compact release")
        self._check_revision()
        self.document_cache = OrderedDict()
        if document_cache < 0:
            raise ValueError("Invalid document cache size")
        self.cache_size = document_cache

    def _stamp(self):
        if self._publish_lock.exists():
            owner = self._publish_lock.read_text(encoding="utf-8") if self._publisher_readback else None
            if owner != str(os.getpid()):
                raise RuntimeError("Text publication is in progress. Reopen the text dataset after it completes.")
        state = self._manifest_path.stat()
        return state.st_ino, state.st_size, state.st_mtime_ns

    def _check_revision(self):
        if self._stamp() != self._revision:
            raise RuntimeError("Text dataset revision changed. Reopen the text dataset.")

    def iter_sample_ids(self, split, market_id=None):
        return self.numeric.iter_sample_ids(split, market_id)

    def _index_rows(self, keys):
        target = defaultdict(set)
        for key in keys:
            day = date.fromisoformat(key.rsplit("|", 1)[1])
            target[day.strftime("%Y-%m")].add((key, day))
        rows = {}
        for month, pairs in target.items():
            predicate = ((ds.field("month") == month) & ds.field("sample_id").isin([x[0] for x in pairs])
                         & ds.field("local_trade_date").isin(sorted({x[1] for x in pairs})))
            columns = [k for k in INDEX_COLUMNS if k != "text_version" or not self._has_excerpts]
            if self._compact:
                columns.remove("selection_hash")
            if self._has_excerpts:
                columns.extend(PART_COLUMNS)
            if self._observed_industries:
                columns.append(OBSERVED_INDUSTRY_COLUMN)
            if self._prior_rendering:
                from .cn_m3_event_fusion import RETAIN_V1_COLUMN
                columns.append(RETAIN_V1_COLUMN)
            if self._detail_fusion:
                from .cn_m3_event_fusion import EVENT_DETAIL_COLUMN
                columns.append(EVENT_DETAIL_COLUMN)
            if self._share_financial_values:
                from .cn_m3_event_fusion import SHARED_FINANCIAL_VALUES_COLUMN
                columns.append(SHARED_FINANCIAL_VALUES_COLUMN)
            for row in self.index.to_table(columns=columns, filter=predicate).to_pylist():
                key = row["sample_id"]
                if key in rows or row.get("text_version", self.text_version) != self.text_version:
                    raise ValueError(f"Invalid indexed row for {key}")
                row["text_version"] = self.text_version
                rows[key] = row
        if missing := set(keys) - rows.keys():
            raise KeyError(f"Sample absent from text index: {min(missing)}")
        return rows

    def _document_rows(self, references):
        references = tuple(dict.fromkeys(references))
        active = {}
        missing = defaultdict(list)
        for ref in references:
            if ref in self.document_cache:
                active[ref] = self.document_cache[ref]
                self.document_cache.move_to_end(ref)
            else:
                missing[int(ref.split(":", 1)[0])].append(ref)
        for year, keys in missing.items():
            predicate = (ds.field("year") == year) & ds.field("doc_version_id").isin(keys)
            columns = DOC_COLUMNS + (EXCERPT_COLUMNS if self._has_excerpts else ())
            if self._compact:
                columns = tuple(k for k in columns if k != "input_text") + COMPACT_DOC_COLUMNS
                if "semantic_keys" in self.documents.schema.names:
                    columns += ("semantic_keys", "usable_facts", "document_class")
                if self._event_fusion:
                    columns += ("title", "topic", "source_url", "is_update")
                if self._cross_day_fusion:
                    columns += ("provider",)
            for document in self.documents.to_table(columns=list(columns), filter=predicate).to_pylist():
                ref = document["doc_version_id"]
                if ref in active:
                    raise ValueError(f"Duplicate document version {ref}")
                active[ref] = self.document_cache[ref] = document
        if absent := set(references) - active.keys():
            raise KeyError(f"Missing document version: {min(absent)}")
        while len(self.document_cache) > self.cache_size:
            self.document_cache.popitem(last=False)
        return active

    def _attach(self, inputs, ids, audits, condition):
        self._check_revision()
        if condition not in ALL_CONDITIONS:
            raise ValueError(f"Unknown text condition {condition!r}")
        mapping = self.migration.old_sample_id_by_new_id if self.migration else None
        keys = tuple(mapping[key] for key in ids) if mapping is not None else ids
        indices = self._index_rows(keys)
        use_news = condition in ("news", "both")
        use_announcements = condition in ("announcement", "both")
        refs = [ref for key in keys
                for name, enabled in (("news_refs", use_news), ("announcement_refs", use_announcements)) if enabled
                for ref in indices[key][name]]
        documents = self._document_rows(refs)
        attached, audit_rows = [], []
        for model_input, sample_id, key, audit in zip(inputs, ids, keys, audits, strict=True):
            entry = indices[key]
            identity = model_input["Xstate"]["Xstock"]["identity"]
            asof = audit["asof_utc"]
            expected = (audit["instrument_id"], audit["issuer_id"], asof)
            industry = (identity["classification_version"] + "|" + identity["industry_code_asof"]
                        if identity["classification_version"] and identity["industry_code_asof"] else None)
            if entry["industry_key"] != industry:
                raise ValueError(f"Industry assignment differs for {sample_id}; rebuild affected text index rows")
            if (entry["instrument_id"], entry["issuer_id"], entry["asof_utc"]) != expected:
                raise ValueError(f"Identity or cutoff differs for {sample_id}; rebuild affected text index rows")
            xtext = self.render_text(entry, documents, condition)
            attached.append(model_input | {"Xstate": model_input["Xstate"] | {"Xtext": xtext}})
            audit_rows.append(audit | {"text": {**entry, "text_condition": condition}})
        self._check_revision()
        return tuple(attached), tuple(audit_rows)

    def render_text(self, entry, documents, condition):
        """Render an already anchored index row with preloaded shared documents."""
        if condition not in ALL_CONDITIONS:
            raise ValueError(f"Unknown text condition {condition!r}")
        groups = {"news": (), "announcements": ()}
        evidence = {"news": [], "announcement": []}
        fusion = getattr(self, "_event_fusion", False)
        announcement_facts = set()
        for mode in ("announcement", "news"):
            if condition not in (mode, "both"):
                continue
            if not 0 <= entry[mode + "_tokens"] <= BUDGET:
                raise ValueError(f"Text token budget exceeded for {entry['sample_id']}")
            context = []
            references = entry[mode + "_refs"]
            for ref, parts in zip(references, entry.get(mode + "_parts", [()] * len(references)), strict=True):
                row = documents[ref]
                valid = bool(row["available_at"] and row["available_at"] <= entry["asof_utc"])
                if self._compact:
                    valid = (valid and bool(parts) and bool(row["input_heading"]) and
                             len(row["input_parts"]) == len(row["evidence_keys"]) and
                             len(set(parts)) == len(parts) and
                             all(0 <= pos < len(row["input_parts"]) for pos in parts) and
                             compact_evidence_applicable(row, entry))
                    if valid and "usable_facts" in row:
                        valid = all(row["usable_facts"][pos] for pos in parts)
                else:
                    valid = valid and bool(row["input_text"])
                if row["kind"] != mode or not valid:
                    raise ValueError(f"Invalid as-of text reference {ref} for {entry['sample_id']}")
                if mode == "announcement" and condition == "both" and self._has_excerpts:
                    announcement_facts.update(material_keys(row)[i] for i in fact_positions(row, parts))
                if mode == "news" and condition == "both":
                    parts = nonduplicate_news_parts(row, parts, announcement_facts)
                if parts is not None:
                    if fusion:
                        evidence[mode].append((row, parts))
                    else:
                        context.append(render_evidence(row, parts))
            groups["announcements" if mode == "announcement" else mode] = tuple(context)
        if fusion:
            from .cn_m3_event_fusion import (
                EVENT_DETAIL_COLUMN, RETAIN_V1_COLUMN, SHARED_FINANCIAL_VALUES_COLUMN, fuse_sections,
            )
            return fuse_sections(evidence["news"], evidence["announcement"],
                                 cross_day=getattr(self, "_cross_day_fusion", False) and not entry.get(RETAIN_V1_COLUMN),
                                 detail=getattr(self, "_detail_fusion", False) and bool(entry.get(EVENT_DETAIL_COLUMN)),
                                 shared_values=(getattr(self, "_share_financial_values", False)
                                                and bool(entry.get(SHARED_FINANCIAL_VALUES_COLUMN))),
                                 compact_context=getattr(self, "_compact_context", False))
        return groups

    def load_batch(self, sample_ids, *, condition):
        ids = tuple(sample_ids)
        numeric = self.numeric.load_batch(ids)
        attached, audit = self._attach(numeric.model_input, ids, numeric.audit, condition)
        return LoadedBatch(attached, numeric.supervision, audit)

    def load_model_inputs(self, sample_ids, *, condition):
        ids = tuple(sample_ids)
        numeric, audit = self.numeric.load_model_inputs(ids, with_audit=True)
        return self._attach(numeric, ids, audit, condition)[0]

    def load_research_batch(self, sample_ids, *, group, phase, no_text_diagnostic=False):
        condition = text_condition(group, phase, no_text_diagnostic=no_text_diagnostic)
        batch = self.load_batch(sample_ids, condition=condition)
        if phase != "inference" and any(a["split"] != phase for a in batch.audit):
            raise ValueError("Research batch sample split must match its requested phase")
        return batch

    def plan_batch(self, encoder, batch, *, cache=None):
        if encoder.tokenizer_revision != self.manifest["config"]["tokenizer"] or (
            encoder.encoder_revision != self.manifest["config"]["encoder"]
        ):
            raise ValueError("Native encoder or tokenizer differs from the released text budgets")
        conditions = {a["text"]["text_condition"] for a in batch.audit}
        if len(conditions) != 1:
            raise ValueError("One native batch requires one declared text condition")
        # The encoder also hashes the complete rendered request under this format namespace.
        cache_revision = (COMPACT_TEXT_FORMAT if self._compact else
                          "cn-text-request.v1" if self._has_excerpts else self.text_version)
        return encoder.plan_batch(batch, cache=cache, text_version=cache_revision, text_condition=conditions.pop())
