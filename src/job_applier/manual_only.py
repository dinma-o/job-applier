"""Companies that have no job board: they hire by email or a contact page only.

``data/manual_only.csv`` (company, status, location_note, website_or_contact_page, email, note) lists them and
``data/removed_companies.csv`` (company, reason) lists companies taken off the sheet. Both are private, git-ignored
files. Nothing here touches the network. A missing or damaged file reads as empty.

The fetch, board-repair, link-check and liveness steps skip these companies, and ``./run import`` keeps them inactive,
so re-importing an old sheet can never bring them back.
"""

from __future__ import annotations

import logging
from pathlib import Path

from .sheets import csvio
from .textutil import slugify

log = logging.getLogger(__name__)

MANUAL_COLUMNS = ("company", "status", "location_note", "website_or_contact_page", "email", "note")


def _read(path: Path | str | None) -> list[dict[str, str]]:
    if not path:
        return []
    try:
        return csvio.read_csv_dicts(path)
    except (OSError, ValueError, UnicodeError) as e:
        if not isinstance(e, FileNotFoundError):
            log.warning("could not read %s: %s", Path(path).name, type(e).__name__)
        return []


def load_manual_only(path: Path | str | None) -> list[dict[str, str]]:
    """Rows with a company name, each normalised to the six known columns."""
    out = []
    for r in _read(path):
        row = {c: (r.get(c) or "").strip() for c in MANUAL_COLUMNS}
        if row["company"]:
            out.append(row)
    return out


def load_removed(path: Path | str | None) -> list[dict[str, str]]:
    out = []
    for r in _read(path):
        row = {"company": (r.get("company") or "").strip(), "reason": (r.get("reason") or "").strip()}
        if row["company"]:
            out.append(row)
    return out


def ids_of(rows: list[dict[str, str]]) -> set[str]:
    """company_id style slugs (the same slug the sheet import uses) of the listed names."""
    return {slugify(r["company"]) for r in rows if r.get("company")}


def manual_ids(settings) -> set[str]:
    """Slugs of the manual-only companies named in the settings' file. Empty when the file is missing."""
    try:
        return ids_of(load_manual_only(settings.path(settings.paths.manual_only)))
    except Exception:  # noqa: BLE001 - a settings object without the path, or an odd path: no guard, no crash
        return set()


def skip_ids(db, settings) -> set[str]:
    """Everything the network steps must leave alone: manual-only companies plus every inactive company."""
    ids = manual_ids(settings)
    try:
        ids |= {c.company_id for c in db.list_companies(active_only=False) if not c.active}
    except Exception:  # noqa: BLE001
        pass
    return ids


def add_manual_only(path: Path | str, company: str, website: str = "", note: str = "Added from Needs you: no working careers page") -> bool:
    """Add one company to the manual-only list (a .bak of the file is kept). False when it is already listed."""
    import shutil
    from datetime import datetime

    path = Path(path)
    rows = load_manual_only(path)
    if slugify(company) in ids_of(rows):
        return False
    if path.is_file():
        bak = path.with_name(f"{path.name}.bak-before-needs-{datetime.now().strftime('%Y%m%d')}")
        if not bak.exists():
            shutil.copy2(path, bak)
    rows.append({"company": company, "status": "manual only", "location_note": "", "website_or_contact_page": website,
                 "email": "", "note": note})
    csvio.write_csv(path, list(MANUAL_COLUMNS), [[r[c] for c in MANUAL_COLUMNS] for r in rows])
    return True
