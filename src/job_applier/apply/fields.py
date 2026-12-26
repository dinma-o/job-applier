"""Data shapes for the human-in-the-loop application autofill.

Flow (nothing here touches a browser or the network):

    extract script (pasted in DevTools) -> JSON -> ``parse_snapshot`` -> FormSnapshot
    mapper                              -> FillPlan (FieldFill per field)
    fill script (pasted in DevTools)    -> fills + highlights; the user submits

The snapshot JSON comes from an arbitrary web page, so ``parse_snapshot`` treats
it as hostile: size cap, field-count cap, text length caps, control characters
removed (they could hide text from the reviewer or inject terminal escapes).

``DraftAnswer`` is LLM-facing, so it follows the rule in models.py: only
str/bool/int/float/StrEnum/list/nested dataclasses, no Optional, no dict.
"""

from __future__ import annotations

import json
import logging
import re
import unicodedata
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any

from ..validation import ValidationError, from_dict

log = logging.getLogger(__name__)

MAX_SNAPSHOT_BYTES = 1_000_000
MAX_FIELDS = 300
MAX_TEXT_CHARS = 500  # labels, names, options, selectors
MAX_OPTIONS = 500
MAX_IFRAMES = 50
MAX_URL_CHARS = 2000

# Kinds the extract script emits. Anything else is carried through but the
# mapper sends it to the manual list.
KINDS = ("text", "email", "tel", "url", "number", "date", "textarea",
         "select", "combobox", "radio", "checkbox", "file")

SKILL_SEP = " || "  # joins several wanted items in one multi-select value (Workday's "Type to Add Skills")

SOURCES = ("profile", "answer_bank", "llm", "manual")


# ---------------------------------------------------------------------- LLM-facing


class Confidence(StrEnum):
    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"


@dataclass
class DraftAnswer:
    """What the model returns for one free-text application question."""

    answer: str
    bullet_ids_used: list[str]  # profile bullet IDs the answer relies on
    confidence: Confidence


# ------------------------------------------------------------------------- snapshot


@dataclass
class FormField:
    selector: str  # CSS selector; for radio groups it matches every radio in the group
    kind: str  # one of KINDS
    label: str
    name: str = ""
    required: bool = False
    options: list[str] = field(default_factory=list)  # select/radio/checkbox choices
    max_length: int = 0  # 0 = unlimited / unknown
    searchable: bool = False  # a search-as-you-type menu: `options` is only the part that is rendered


@dataclass
class FormSnapshot:
    page_url: str = ""
    page_title: str = ""
    fields: list[FormField] = field(default_factory=list)
    iframes: list[str] = field(default_factory=list)  # cross-origin forms the script cannot read


# ---------------------------------------------------------------------------- plan


@dataclass
class FieldFill:
    selector: str
    kind: str
    label: str
    value: str  # "" for manual entries
    source: str  # one of SOURCES
    needs_review: bool = False
    note: str = ""


@dataclass
class FillPlan:
    job_id: str
    page_url: str = ""
    fills: list[FieldFill] = field(default_factory=list)  # the fill script applies these
    manual: list[FieldFill] = field(default_factory=list)  # the user must do these
    created_at: str = ""  # ISO 8601 UTC


# ------------------------------------------------------------------------ sanitizing

_STRIP_CATEGORIES = {"Cc", "Cf", "Zl", "Zp"}  # control, format (bidi, zero width), line seps


def clean_text(value: Any, limit: int = MAX_TEXT_CHARS) -> str:
    """Untrusted text -> one line, no control/format characters, capped at ``limit``."""
    if not isinstance(value, str):
        return ""
    chars = [" " if unicodedata.category(c) in _STRIP_CATEGORIES else c for c in value]
    return " ".join("".join(chars).split())[:limit]


_ICON_FALLBACK = re.compile(r"\bSVGs? not supported by this browser\.?", re.I)
_REQ_TAIL = re.compile(r"(?:\s*\(\s*required\s*\)|\s*[*\u2731\u2217]+|(?<=\s)required)\s*$", re.I)


_STAR_CUT = re.compile(r"\s*[\u2731\u2217*]+(?=\s*\S)")


def tidy_label(value: str) -> tuple[str, bool]:
    """Label -> (label without icon fallback text or trailing '*'/'Required', whether a marker was removed)."""
    text = " ".join(_ICON_FALLBACK.sub(" ", value).split())
    stripped = False
    # A required asterisk ends the question; later text is widget status ("No location found...Loading").
    star = _STAR_CUT.search(text)
    if star and star.start() > 0 and text[star.end():].strip():
        text, stripped = text[: star.start()].strip(), True
    while True:
        new = _REQ_TAIL.sub("", text).strip()
        if new == text:
            return text, stripped
        text, stripped = new, True


def parse_snapshot(text: str) -> FormSnapshot:
    """Parse and sanitize the extract script's JSON. Raises ValidationError."""
    if len(text) > MAX_SNAPSHOT_BYTES or len(text.encode("utf-8", "replace")) > MAX_SNAPSHOT_BYTES:
        raise ValidationError(f"snapshot larger than {MAX_SNAPSHOT_BYTES} bytes")
    try:
        data = json.loads(text.strip())
    except (json.JSONDecodeError, RecursionError) as e:
        raise ValidationError(f"snapshot is not valid JSON: {type(e).__name__}") from e
    if not isinstance(data, dict):
        raise ValidationError("snapshot must be a JSON object")
    raw_fields = data.get("fields", [])
    if isinstance(raw_fields, list) and len(raw_fields) > MAX_FIELDS:
        raise ValidationError(f"snapshot has {len(raw_fields)} fields; limit is {MAX_FIELDS}")

    snap = from_dict(FormSnapshot, data)
    return _sanitize(snap)


def _sanitize(snap: FormSnapshot) -> FormSnapshot:
    fields: list[FormField] = []
    for i, f in enumerate(snap.fields):
        selector = clean_text(f.selector)
        if not selector:
            log.warning("dropping field %d: empty selector", i)
            continue
        options = [clean_text(o) for o in f.options[:MAX_OPTIONS]]
        label, had_marker = tidy_label(clean_text(f.label))
        fields.append(
            FormField(
                selector=selector,
                kind=clean_text(f.kind, 20).lower(),
                label=label,
                name=clean_text(f.name),
                required=bool(f.required) or had_marker,
                options=[o for o in options if o],
                max_length=max(0, min(f.max_length, 1_000_000)),  # JS sends -1 for "none"
                searchable=bool(f.searchable),
            )
        )
    iframes = [clean_text(u, MAX_URL_CHARS) for u in snap.iframes[:MAX_IFRAMES]]
    return FormSnapshot(
        page_url=clean_text(snap.page_url, MAX_URL_CHARS),
        page_title=clean_text(snap.page_title),
        fields=fields,
        iframes=[u for u in iframes if u],
    )
