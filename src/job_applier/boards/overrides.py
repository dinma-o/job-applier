"""Board overrides: where a repaired job source is remembered (data/board_overrides.json, mode 0600, git-ignored).

The companies sheet and the companies table are never edited. The fetch layer asks this store for an override and
applies it on top of the company row, in memory only, so an override survives a re-import of the sheet.

File layout::

    {"overrides": {company_id: {ats_type, ats_config, careers_url, found_at, method, verified_jobs, previous}},
     "attempts":  {company_id: {at, ok, reason, method}},
     "status":    {company_id: {ats_type, source, status, last_checked, last_job_count, method, last_search}},
     "blocked_hosts": {host: until_iso},
     "searches": {"date": "YYYY-MM-DD", "count": n},
     "priority": [company names or ids]}

Everything here is best effort: a damaged file reads as empty, and a failed write is logged and ignored.
"""

from __future__ import annotations

import json
import logging
import os
import tempfile
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from ..models import AtsType, Company

log = logging.getLogger(__name__)

FILE_NAME = "board_overrides.json"


def now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def _parse(ts: str) -> datetime | None:
    try:
        d = datetime.fromisoformat(ts)
    except (TypeError, ValueError):
        return None
    return d if d.tzinfo else d.replace(tzinfo=timezone.utc)


def store_path_for_db(db: Any) -> Path | None:
    """data/board_overrides.json next to the database file, or None for an in-memory database."""
    raw = str(getattr(db, "path", ""))
    if not raw or raw == ":memory:":
        return None
    return Path(raw).parent / FILE_NAME


def store_for_db(db: Any) -> "OverrideStore | None":
    p = store_path_for_db(db)
    return OverrideStore(p) if p else None


class OverrideStore:
    def __init__(self, path: Path | str):
        self.path = Path(path)
        self.data: dict[str, Any] = {}
        self.load()

    # ------------------------------------------------------------------ file

    def load(self) -> None:
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            raw = {}
        if not isinstance(raw, dict):
            raw = {}
        for key, kind in (("overrides", dict), ("attempts", dict), ("status", dict), ("blocked_hosts", dict), ("searches", dict),
                          ("priority", list)):
            if not isinstance(raw.get(key), kind):
                raw[key] = kind()
        self.data = raw

    def save(self) -> bool:
        """Atomic write, mode 0600. Returns False (and logs) instead of raising."""
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            fd, tmp = tempfile.mkstemp(dir=self.path.parent, prefix=".board_overrides-", suffix=".tmp")
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as f:
                    json.dump(self.data, f, indent=2, sort_keys=True)
                os.chmod(tmp, 0o600)
                os.replace(tmp, self.path)
            except BaseException:
                try:
                    os.unlink(tmp)
                except OSError:
                    pass
                raise
            return True
        except OSError as e:
            log.warning("could not write %s: %s", self.path.name, type(e).__name__)
            return False

    # ------------------------------------------------------------- overrides

    @property
    def overrides(self) -> dict[str, dict]:
        return self.data["overrides"]

    def get(self, company_id: str) -> dict | None:
        e = self.overrides.get(company_id)
        return e if isinstance(e, dict) else None

    def set_override(self, company_id: str, entry: dict) -> None:
        self.overrides[company_id] = entry
        self.save()

    def forget(self, company_id: str) -> bool:
        """Remove an override (the sheet's value applies again). Its attempt record goes too, so it may be retried."""
        had = self.overrides.pop(company_id, None) is not None
        self.data["attempts"].pop(company_id, None)
        self.statuses.pop(company_id, None)  # recomputed from the next fetch
        if had:
            self.save()
        return had

    # -------------------------------------------------------------- attempts

    def record_attempt(self, company_id: str, *, ok: bool, reason: str = "", method: str = "",
                       at: str | None = None) -> None:
        self.data["attempts"][company_id] = {"at": at or now_iso(), "ok": bool(ok), "reason": reason[:200],
                                             "method": method}

    def last_attempt(self, company_id: str) -> str:
        a = self.data["attempts"].get(company_id)
        return str(a.get("at", "")) if isinstance(a, dict) else ""

    # ---------------------------------------------------------------- status

    @property
    def statuses(self) -> dict[str, dict]:
        return self.data["status"]

    def get_status(self, company_id: str) -> dict:
        s = self.statuses.get(company_id)
        return s if isinstance(s, dict) else {}

    def set_status(self, company_id: str, record: dict) -> None:
        self.statuses[company_id] = record

    def searched_recently(self, company_id: str, days: int, now: datetime) -> bool:
        when = _parse(str(self.get_status(company_id).get("last_search", "")))
        return bool(when and now - when < timedelta(days=days))

    # ----------------------------------------------------------------- hosts

    def block_host(self, host: str, hours: float, now: datetime) -> None:
        self.data["blocked_hosts"][host.lower()] = (now + timedelta(hours=hours)).replace(microsecond=0).isoformat()

    def host_blocked(self, host: str, now: datetime) -> bool:
        until = _parse(self.data["blocked_hosts"].get((host or "").lower(), ""))
        return bool(until and now < until)

    # -------------------------------------------------------------- searches

    def searches_today(self, today: str) -> int:
        s = self.data["searches"]
        return int(s.get("count", 0)) if s.get("date") == today and isinstance(s.get("count"), int) else 0

    def count_search(self, today: str) -> None:
        self.data["searches"] = {"date": today, "count": self.searches_today(today) + 1}

    # -------------------------------------------------------------- priority

    def priority_keys(self) -> set[str]:
        return {str(x).strip().lower() for x in self.data["priority"] if str(x).strip()}

    def add_priority(self, names: list[str]) -> None:
        have = self.priority_keys()
        for n in names:
            if n.strip() and n.strip().lower() not in have:
                self.data["priority"].append(n.strip())
                have.add(n.strip().lower())


# ----------------------------------------------------------------- applying


def apply_override(company: Company, entry: dict | None) -> Company:
    """A copy of ``company`` with the override's fields on top. Never raises; a bad entry changes nothing."""
    if not entry:
        return company
    try:
        ats = AtsType(entry["ats_type"])
        config = {str(k): str(v) for k, v in (entry.get("ats_config") or {}).items()}
        url = str(entry.get("careers_url") or "") or company.careers_url
        return replace(company, ats_type=ats, ats_config=config, careers_url=url,
                       resolved_url=url if entry.get("careers_url") else company.resolved_url)
    except (KeyError, ValueError, TypeError, AttributeError):
        log.warning("ignoring a malformed board override for %s", company.company_id)
        return company


def apply_overrides(db: Any, companies: list[Company]) -> list[Company]:
    """Override-first view of ``companies``. Never raises: on any problem the original list is returned."""
    try:
        store = store_for_db(db)
        if store is None or not store.overrides:
            return companies
        return [apply_override(c, store.get(c.company_id)) for c in companies]
    except Exception as e:  # noqa: BLE001 - a broken override file must not stop a fetch
        log.warning("board overrides not applied: %s", type(e).__name__)
        return companies


def apply_override_for(db: Any, company: Company | None) -> Company | None:
    if company is None:
        return None
    return apply_overrides(db, [company])[0]


def disagreements(company: Company, entry: dict) -> list[str]:
    """Fields the sheet changed AFTER the repair (so it now differs from both the override and what the override
    replaced), in words. The override still wins; ``boards forget`` hands the sheet's value back."""
    prev = entry.get("previous") or {}
    notes: list[str] = []
    pairs = (("ats_type", company.ats_type.value, entry.get("ats_type", "")),
             ("careers_url", company.careers_url, entry.get("careers_url", "")),
             ("ats_config", company.ats_config, entry.get("ats_config") or {}))
    for name, sheet, over in pairs:
        if over in ("", {}, None) or sheet == over or name not in prev or sheet == prev[name]:
            continue
        notes.append(f"the sheet now has {name} {sheet!r} (was {prev[name]!r} when repaired); the override keeps {over!r}")
    return notes
