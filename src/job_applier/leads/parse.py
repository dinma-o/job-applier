"""Markdown (pipe tables) and HTML tables inside Markdown to rows {company, role, location, apply_url}.

Everything here is untrusted text. Tags are stripped, control characters dropped, long values rejected, and only
public http(s) apply links are kept. Pure functions, no network.
"""

from __future__ import annotations

import html
import re

MAX_ROWS = 5000
MAX_NAME = 100
MAX_ROLE = 150
MAX_LOCATION = 200
CONTINUATION = {"↳", "↳"}

_COLUMN_WORDS = {
    "company": ("company", "employer", "organization", "organisation", "name"),
    "role": ("role", "title", "position", "job"),
    "location": ("location", "locations", "city", "where"),
    "apply": ("application", "apply", "link", "url"),
}
_TAG = re.compile(r"<[^>]*>")
_CTRL = re.compile(r"[\x00-\x1f\x7f]")
_MD_LINK = re.compile(r"\[([^\]]*)\]\(\s*<?([^)\s>]+)>?[^)]*\)")
_IMG = re.compile(r"!\[[^\]]*\]\([^)]*\)")
_BADGE_LINK = re.compile(r"\[\s*!\[[^\]]*\]\([^)]*\)\s*\]\(\s*<?([^)\s>]+)")  # [![Apply](badge.svg)](real-url)
_HREF = re.compile(r"""href\s*=\s*["']?([^"'\s>]+)""", re.I)
_TR = re.compile(r"<tr\b[^>]*>(.*?)</tr\s*>", re.I | re.S)
_CELL = re.compile(r"<(t[dh])\b[^>]*>(.*?)</\1\s*>", re.I | re.S)
_BR = re.compile(r"<br\s*/?>|</li>|</summary>", re.I)
CLOSED_MARK = "\U0001f512"  # lock


def clean_text(raw: str, limit: int) -> str:
    """Plain text: links reduced to their label, tags and entities removed, no < or >. '' when over ``limit``."""
    s = _IMG.sub("", raw or "")
    s = _MD_LINK.sub(lambda m: m.group(1), s)
    s = _BR.sub(", ", s)
    s = _TAG.sub("", s)
    s = html.unescape(s)
    s = _TAG.sub("", s)  # an escaped tag that unescape just produced
    s = _CTRL.sub(" ", s).replace("<", "").replace(">", "")
    s = re.sub(r"[*_`~]+", "", s)
    s = re.sub(r"\s+", " ", s).strip(" ,;")
    return "" if len(s) > limit else s


def first_link(cell: str) -> str:
    m = _HREF.search(cell or "")
    if m:
        return html.unescape(m.group(1))
    m = _MD_LINK.search(cell or "")
    return m.group(2) if m else ""


def _apply_link(cell: str) -> str:
    """The first link in the cell that is a plain http(s) URL (a Simplify link is skipped when another exists)."""
    cell = cell or ""
    links = [m.group(1) for m in _BADGE_LINK.finditer(cell)]  # the OUTER target, never the badge image
    cell = _BADGE_LINK.sub("", cell)
    cell = _IMG.sub("", cell)
    links += [html.unescape(m.group(1)) for m in _HREF.finditer(cell)]
    links += [m.group(2) for m in _MD_LINK.finditer(cell)]
    links = [u for u in links if "img.shields.io" not in u.lower()]
    good = [u for u in links if u.lower().startswith(("http://", "https://"))]
    plain = [u for u in good if "simplify.jobs" not in u.lower()]
    return (plain or good or links or [""])[0]


def _columns(header: list[str]) -> dict[str, int]:
    cols: dict[str, int] = {}
    for i, h in enumerate(header):
        t = clean_text(h, 80).lower()
        for key, words in _COLUMN_WORDS.items():
            if key not in cols and any(w in t for w in words):
                # "Company" must beat the generic "name"; "Role" must not be taken by a "Job link" column
                if key == "apply" and ("role" in t or "title" in t):
                    continue
                cols[key] = i
                break
    return cols


def _split_pipe(line: str) -> list[str]:
    s = line.strip()
    if s.startswith("|"):
        s = s[1:]
    if s.endswith("|") and not s.endswith("\\|"):
        s = s[:-1]
    return [c.strip() for c in re.split(r"(?<!\\)\|", s)]


def _is_sep(cells: list[str]) -> bool:
    return bool(cells) and all(re.fullmatch(r":?-{2,}:?", c.strip()) for c in cells if c.strip()) and any(cells)


def _tables(text: str):
    """Yield (header_cells, [row_cells]) for every pipe table and every HTML table."""
    lines = text.splitlines()
    i = 0
    while i < len(lines):
        if lines[i].lstrip().startswith("|") and i + 1 < len(lines):
            header = _split_pipe(lines[i])
            if _is_sep(_split_pipe(lines[i + 1])):
                rows = []
                j = i + 2
                while j < len(lines) and lines[j].lstrip().startswith("|"):
                    rows.append(_split_pipe(lines[j]))
                    j += 1
                yield header, rows
                i = j
                continue
        i += 1
    for tm in re.finditer(r"<table\b.*?</table\s*>", text, re.I | re.S):
        trs = [[c[1] for c in _CELL.findall(tr)] for tr in _TR.findall(tm.group(0))]
        trs = [r for r in trs if r]
        if len(trs) >= 2:
            yield trs[0], trs[1:]


def parse_leads(text: str, *, max_rows: int = MAX_ROWS) -> list[dict]:
    """Rows as dicts: company, role, location, apply_url (raw, unchecked), closed (bool). Never raises.

    Understands "↳" (same company as the row above), closed rows (a lock mark, no link) and the three common layouts:
    Company|Role|Location|Link, Company|Location|Role|Link, and HTML tables with the same columns."""
    out: list[dict] = []
    try:
        for header, rows in _tables(text or ""):
            cols = _columns(header)
            if not {"company", "role"} <= cols.keys():
                continue
            last_company = ""
            for cells in rows:
                if len(out) >= max_rows:
                    return out
                def cell(k: str) -> str:
                    i = cols.get(k, -1)
                    return cells[i] if 0 <= i < len(cells) else ""
                raw_company = cell("company")
                plain = clean_text(raw_company, 10_000).strip()
                if plain in CONTINUATION or not plain:
                    company = last_company
                else:
                    company = clean_text(raw_company, MAX_NAME)
                    last_company = company if len(plain) <= MAX_NAME else ""
                    if len(plain) > MAX_NAME:
                        continue  # a name this long is not a company
                if not company:
                    continue
                apply_cell = cell("apply")
                closed = CLOSED_MARK in apply_cell or CLOSED_MARK in "".join(cells)
                out.append({"company": company, "role": clean_text(cell("role"), MAX_ROLE),
                            "location": clean_text(cell("location"), MAX_LOCATION),
                            "apply_url": _apply_link(apply_cell), "closed": closed})
    except Exception:  # noqa: BLE001 - a format change gives zero rows, never a crash
        return out
    return out
