"""Model-facing text sections and research conditions shared by build and training."""

BUDGET = 1024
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
    if not parts:
        return document["input_text"]
    return document["input_heading"] + "\n" + "\n".join(document["input_parts"][p] for p in parts)


def fact_positions(document, parts=()):
    return parts or range(len(document.get("evidence_keys") or ()))


def nonduplicate_news_parts(document, parts, announcement_facts):
    keys = document.get("evidence_keys") or ()
    if not keys or not announcement_facts:
        return parts
    eligible = tuple(fact_positions(document, parts))
    kept = tuple(i for i in eligible if keys[i] not in announcement_facts)
    return parts if kept == eligible else (kept or None)
