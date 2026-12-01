"""Model-facing text sections and research conditions shared by build and training."""

BUDGET = 1024
COMPACT_TEXT_FORMAT = "cn-m3-financial-facts.v1"
TRAIN_CONDITIONS = {"G0": "none", "GN": "news", "GA": "announcement", "GNA": "both"}
ALL_CONDITIONS = frozenset(TRAIN_CONDITIONS.values())


def text_condition(group, phase, *, no_text_diagnostic=False):
    if group not in TRAIN_CONDITIONS:
        raise ValueError(f"Unknown research group {group!r}")
    if no_text_diagnostic:
        if phase not in ("validation", "calibration", "test", "inference") or group not in ("G0", "GNA"):
            raise ValueError("The no-text diagnostic applies to evaluation of G0 and GNA")
        return "none"
    if phase == "train":
        return TRAIN_CONDITIONS[group]
    if phase in ("validation", "calibration", "test", "inference"):
        return "both"
    raise ValueError(f"Unknown research phase {phase!r}")


def section_text(modality, blocks):
    heading = "[News]" if modality == "news" else "[Company announcements]"
    return heading + "\n" + "\n\n".join(blocks) if blocks else heading + "\n—"


def render_evidence(document, parts=()):
    if not parts and "input_text" in document:
        return document["input_text"]
    selected = [document["input_parts"][p] for p in (parts or range(len(document["input_parts"])))]
    if document.get("semantic_keys"):
        from .cn_m3_semantics import reduce_repeated_context
        selected = reduce_repeated_context(document, selected)
    return document["input_heading"] + "\n" + "\n".join(selected)


def compact_evidence_applicable(document, anchor):
    age = (anchor["local_trade_date"] - document["published_local_day"]).days
    if not (0 <= age < document["lifetime_days"] and document["available_at"] <= anchor["asof_utc"]):
        return False
    if document["scope"] == "company":
        return (document["issuer_id"], document["instrument_id"]) == (
            anchor["issuer_id"], anchor["instrument_id"])
    if document["scope"] not in {"industry", "market", "macro", "other"}:
        return False
    targets = document["targets"]
    sector_match = any(anchor.get(key) in targets for key in ("industry_key", "observed_industry_key")
                       if anchor.get(key) is not None)
    if document["scope"] == "industry":
        return sector_match and "CN" not in targets
    if document["scope"] in {"market", "macro"}:
        return targets == ["CN"] and anchor["instrument_id"].startswith("CN-")
    return sector_match or (anchor["instrument_id"].startswith("CN-") and "CN" in targets)


def fact_positions(document, parts=()):
    return parts or range(len(document.get("evidence_keys") or ()))


def material_keys(document):
    return document.get("semantic_keys") or document.get("evidence_keys") or ()


def nonduplicate_news_parts(document, parts, announcement_facts):
    keys = material_keys(document)
    if not keys or not announcement_facts:
        return parts
    eligible = tuple(fact_positions(document, parts))
    kept = tuple(i for i in eligible if keys[i] not in announcement_facts)
    return parts if kept == eligible else (kept or None)
