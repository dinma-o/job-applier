"""The last checks before a submit: what the owner reviewed must still be what is on the page.

``capture`` reads the parked page (URL, title, every field value as a hash, the time). ``verify`` compares a fresh
read with that baseline and returns plain sentences for anything that differs, is stale, or points at a posting
that has closed. Values are kept only as hashes in memory; labels are reported, values never are.
"""

from __future__ import annotations

import hashlib
import time
from dataclasses import dataclass, field

DEFAULT_MAX_AGE_HOURS = 2.0
REFRESH_HINT = "Use Refresh and re-check."


@dataclass
class Baseline:
    url: str = ""
    title: str = ""
    values: dict = field(default_factory=dict)  # selector -> sha256 of the value
    labels: dict = field(default_factory=dict)  # selector -> label (for messages)
    readable: bool = True
    at: float = 0.0  # time.time()


def _h(v: str) -> str:
    return hashlib.sha256((v or "").strip().encode()).hexdigest()


def _title(page) -> str:
    try:
        t = page.title()
        return t if isinstance(t, str) else ""
    except Exception:  # noqa: BLE001
        return ""


STATE_PREFIX = "state:"  # keys of checkbox / radio-checked / file-input entries in Baseline.values


def capture(parked, now: float | None = None, reader=None, state_reader=None) -> Baseline:
    """Read the parked page now. ``reader(frame, snapshot) -> dict`` and ``state_reader`` (checkbox checked state
    and file input presence/filename) are injectable; the defaults are the real ones."""
    page = getattr(parked, "page", None)
    snapshot = getattr(parked, "snapshot", None)
    frame = getattr(parked, "frame", None)
    b = Baseline(url=str(getattr(page, "url", "") or ""), title=_title(page), at=time.time() if now is None else now)
    if snapshot is None or frame is None:
        return b  # nothing to read (a test double): URL, title and age are still checked
    if reader is None:
        from ..apply import combobox
        reader = combobox.read_values
    try:
        raw = reader(frame, snapshot) or {}
    except Exception:  # noqa: BLE001
        raw = {}
    wanted = [f for f in snapshot.fields if f.kind not in ("file", "checkbox")]
    b.readable = bool(raw) or not wanted
    b.values = {k: _h(v) for k, v in raw.items()}
    b.labels = {f.selector: f.label for f in wanted}
    stateful = [f for f in snapshot.fields if f.kind in ("file", "checkbox")]
    if stateful:
        if state_reader is None:
            from ..apply import combobox
            state_reader = combobox.read_states
        try:
            st = state_reader(frame, snapshot) or {}
        except Exception:  # noqa: BLE001
            st = {}
        if not st:
            b.readable = False  # a checkbox or file that cannot be read cannot be compared
        b.values.update({STATE_PREFIX + k: _h(v) for k, v in st.items()})
        b.labels.update({STATE_PREFIX + f.selector: f.label for f in stateful})
    return b


def changed_keys(base: Baseline, cur: Baseline) -> list[str]:
    """Selectors (without the state prefix) whose value or checked/file state differs."""
    return sorted({k for k in set(base.values) | set(cur.values) if base.values.get(k) != cur.values.get(k)})


def read_raw(parked, reader=None, state_reader=None) -> dict:
    """The current raw values (selector -> text; checkbox and file entries keyed with STATE_PREFIX) of the parked
    page; {} when unreadable. Never logged."""
    snapshot, frame = getattr(parked, "snapshot", None), getattr(parked, "frame", None)
    if snapshot is None or frame is None:
        return {}
    from ..apply import combobox
    out: dict = {}
    try:
        out.update((reader or combobox.read_values)(frame, snapshot) or {})
    except Exception:  # noqa: BLE001
        pass
    try:
        out.update({STATE_PREFIX + k: v for k, v in ((state_reader or combobox.read_states)(frame, snapshot) or {}).items()})
    except Exception:  # noqa: BLE001
        pass
    return out


def verify(parked, base: Baseline | None, *, max_age_hours: float = DEFAULT_MAX_AGE_HOURS, now: float | None = None,
           reader=None, state_reader=None) -> list[str]:
    """Empty list = safe to submit. Otherwise plain reasons (never values)."""
    if base is None:
        return [f"This page was not checked after it was filled. {REFRESH_HINT}"]
    t = time.time() if now is None else now
    out: list[str] = []
    if max_age_hours and t - base.at > max_age_hours * 3600:
        out.append(f"The page was last checked {int((t - base.at) // 60)} minutes ago (limit {int(max_age_hours * 60)}). {REFRESH_HINT}")
    cur = capture(parked, now=t, reader=reader, state_reader=state_reader)
    if base.url and cur.url != base.url:
        out.append("The page address changed since you reviewed it.")
    if base.title and cur.title != base.title:
        out.append("The page title changed since you reviewed it.")
    if not cur.readable:
        out.append("The form values could not be read, so nothing can be compared.")
    else:
        changed = sorted({base.labels.get(k) or cur.labels.get(k) or "a field" for k in changed_keys(base, cur)})
        if changed:
            out.append("These fields differ from what you reviewed: " + ", ".join(changed[:8]) + ("..." if len(changed) > 8 else "") + ".")
    if out and not any(REFRESH_HINT in x for x in out):
        out[-1] += " " + REFRESH_HINT
    return out


def posting_open(db, job_id: str) -> bool:
    """False only when the database says the posting has closed (a missing row counts as open: no signal)."""
    try:
        row = db.conn.execute("SELECT is_open FROM jobs WHERE job_id = ?", (job_id,)).fetchone()
    except Exception:  # noqa: BLE001
        return True
    return True if row is None else bool(row["is_open"])
