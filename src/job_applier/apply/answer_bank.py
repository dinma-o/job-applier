"""Approved canned answers for application questions (config/answer_bank.csv).

Only rows marked ``approved=yes`` are ever used. Matching is by normalized text:
exact, then containment, then fuzzy. CSV writes neutralize spreadsheet formula
injection (a leading = + - @ gets a ' prefix) and reads undo it.
"""

from __future__ import annotations

import csv
import difflib
import re
import unicodedata
from dataclasses import dataclass
from pathlib import Path

COLUMNS = ["question_pattern", "answer", "category", "approved", "last_used", "source_job", "scope"]
_FORMULA_START = ("=", "+", "-", "@", "\t", "\r")
_KNOWN_PLACEHOLDERS = ("company", "role", "why_interested")
_PLACEHOLDER_RE = re.compile(r"\{(company|role|why_interested)\}")
DEFAULT_THRESHOLD = 0.85
MIN_CONTAINMENT_CHARS = 8  # avoid "name" matching inside every long label


@dataclass
class BankEntry:
    question_pattern: str
    answer: str
    category: str = ""
    approved: bool = False
    last_used: str = ""
    source_job: str = ""
    scope: str = ""  # learned answers: normalised company/tenant it was recorded for; empty = usable everywhere


def normalize(text: str) -> str:
    text = unicodedata.normalize("NFKD", text or "").encode("ascii", "ignore").decode().lower()
    text = re.sub(r"[^a-z0-9]+", " ", text)
    return " ".join(text.split())


def _escape(value: str) -> str:
    return "'" + value if value.startswith(_FORMULA_START) else value


def _unescape(value: str) -> str:
    return value[1:] if len(value) > 1 and value[0] == "'" and value[1] in _FORMULA_START else value


def load_bank(path: Path) -> list[BankEntry]:
    if not path.is_file():
        return []
    entries: list[BankEntry] = []
    with path.open(encoding="utf-8", newline="") as fh:
        for row in csv.DictReader(fh):
            pattern = _unescape((row.get("question_pattern") or "").strip())
            if not pattern:
                continue
            entries.append(
                BankEntry(
                    question_pattern=pattern,
                    answer=_unescape(row.get("answer") or ""),
                    category=(row.get("category") or "").strip(),
                    approved=(row.get("approved") or "").strip().lower() in ("yes", "y", "true", "1"),
                    last_used=(row.get("last_used") or "").strip(),
                    source_job=(row.get("source_job") or "").strip(),
                    scope=normalize(row.get("scope") or ""),
                )
            )
    return entries


def append_entries(path: Path, entries: list[BankEntry]) -> None:
    if not entries:
        return
    new_file = not path.is_file() or path.stat().st_size == 0
    needs_newline = False
    if not new_file:
        needs_newline = not path.read_bytes().endswith(b"\n")
    if not new_file and any(e.scope for e in entries):
        with path.open(encoding="utf-8", newline="") as fh:
            header = next(csv.reader(fh), [])
        if "scope" not in header:  # old file without the column: rewrite it once with the new header
            _write_all(path, load_bank(path) + entries)
            return
    with path.open("a", encoding="utf-8", newline="") as fh:
        if needs_newline:
            fh.write("\n")
        w = csv.writer(fh)
        if new_file:
            w.writerow(COLUMNS)
        for e in entries:
            w.writerow([
                _escape(e.question_pattern), _escape(e.answer), _escape(e.category),
                "yes" if e.approved else "no", e.last_used, e.source_job, e.scope,
            ])


def _write_all(path: Path, entries: list[BankEntry]) -> None:
    with path.open("w", encoding="utf-8", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(COLUMNS)
        for e in entries:
            w.writerow([_escape(e.question_pattern), _escape(e.answer), _escape(e.category),
                        "yes" if e.approved else "no", e.last_used, e.source_job, e.scope])


def match(bank: list[BankEntry], question: str, threshold: float = DEFAULT_THRESHOLD) -> BankEntry | None:
    """Best approved entry for ``question``: exact, then containment, then fuzzy."""
    q = normalize(question)
    if not q:
        return None
    approved = [(normalize(e.question_pattern), e) for e in bank if e.approved and not (e.scope and e.category == LEARNED)]
    approved = [(p, e) for p, e in approved if p]
    for p, e in approved:
        if p == q:
            return e
    for p, e in approved:
        if len(p) >= MIN_CONTAINMENT_CHARS and p in q:
            return e
    best: tuple[float, BankEntry] | None = None
    for p, e in approved:
        ratio = difflib.SequenceMatcher(None, p, q).ratio()
        if ratio >= threshold and (best is None or ratio > best[0]):
            best = (ratio, e)
    return best[1] if best else None


def render_answer(entry: BankEntry, *, company: str = "", role: str = "", why_interested: str = "") -> str:
    """Substitute only {company}, {role} and {why_interested}; any other braces stay literal."""
    values = {"company": company, "role": role, "why_interested": why_interested}
    return _PLACEHOLDER_RE.sub(lambda m: values[m.group(1)], entry.answer)


def uses_placeholder(entry: BankEntry, name: str) -> bool:
    return name in _KNOWN_PLACEHOLDERS and ("{" + name + "}") in entry.answer


LEARNED = "learned"


def match_learned(bank: list[BankEntry], question: str, scope: str = "") -> BankEntry | None:
    """An approved answer you gave to this exact question before; it beats the generic rules.

    An entry recorded for one company (``scope``) is only reused for that company; an entry with no scope
    is global."""
    q = normalize(question)
    if not q:
        return None
    scope = normalize(scope)
    for e in bank:
        if e.approved and e.category == LEARNED and normalize(e.question_pattern) == q:
            if e.scope and e.scope != scope:
                continue
            return e
    return None


def save_learned(path: Path, entries: list[BankEntry]) -> None:
    """Add learned answers; one that repeats a learned question replaces the old answer."""
    if not entries:
        return
    bank = load_bank(path)
    index = {(normalize(e.question_pattern), e.scope): i for i, e in enumerate(bank) if e.category == LEARNED}
    fresh: list[BankEntry] = []
    for e in entries:
        i = index.get((normalize(e.question_pattern), e.scope))
        if i is None:
            fresh.append(e)
        else:
            bank[i] = e
    if len(fresh) == len(entries):
        append_entries(path, fresh)
        return
    _write_all(path, bank + fresh)
