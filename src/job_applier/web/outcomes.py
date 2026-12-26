"""Outcomes: submitted applications and where each one stands (Applied, Online assessment, Interview, ...).

Uses the existing ``applications`` table (``status`` is the stage, ``date_applied`` the submit date,
``next_action_date`` the follow-up nudge), so no schema change. A successful submit already records the row
(the tracker's ``record_applied``) with a follow-up ``[web] followup_days`` later (default 7).
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from datetime import date
from html import escape

from ..db import Database
from ..models import AppStatus
from ..tracker import update_status

STAGES: list[tuple[str, AppStatus]] = [
    ("Applied", AppStatus.APPLIED), ("Online assessment", AppStatus.ASSESSMENT), ("Interview", AppStatus.INTERVIEW),
    ("Offer", AppStatus.OFFER), ("Rejected", AppStatus.REJECTED), ("Withdrawn", AppStatus.WITHDRAWN)]
_LABEL = {st: name for name, st in STAGES}
_CLOSED = (AppStatus.OFFER, AppStatus.REJECTED, AppStatus.WITHDRAWN, AppStatus.GHOSTED)
REF_LEN = 8


class OutcomeError(ValueError):
    """A plain-language problem (unknown stage, unknown or ambiguous application)."""


def app_ref(application_id: str) -> str:
    return hashlib.sha1(application_id.encode()).hexdigest()[:REF_LEN]


def stage_status(text: str) -> AppStatus:
    key = " ".join((text or "").lower().replace("_", " ").replace("-", " ").split())
    for name, st in STAGES:
        if key in (name.lower(), st.value):
            return st
    if key in ("assessment", "oa"):
        return AppStatus.ASSESSMENT
    raise OutcomeError("Stage must be one of: " + ", ".join(n for n, _ in STAGES))


def stage_label(status: AppStatus) -> str:
    return _LABEL.get(status, status.value.capitalize())


def list_applications(db: Database, today: str | None = None) -> list[dict]:
    """Newest first. ``due`` is true when an open application has reached its follow-up date."""
    today = today or date.today().isoformat()
    out = []
    for a in db.list_applications():
        if a.status == AppStatus.DRAFT:
            continue  # a packet that was never submitted is not an outcome
        due = bool(a.status not in _CLOSED and a.next_action_date and a.next_action_date <= today)
        out.append({"id": a.application_id, "ref": app_ref(a.application_id), "job_id": a.job_id, "company": a.company,
                    "title": a.role, "submitted_at": a.date_applied, "stage": stage_label(a.status),
                    "next_follow_up": "" if a.status in _CLOSED else a.next_action_date, "due": due, "notes": a.notes})
    return out


def resolve(db: Database, ref: str) -> str:
    """An application id, a 8-hex ref or a unique id prefix -> the application id."""
    ref = (ref or "").strip()
    ids = [a.application_id for a in db.list_applications()]
    hits = [i for i in ids if i == ref or app_ref(i) == ref] or [i for i in ids if ref and i.startswith(ref)]
    if len(hits) != 1:
        raise OutcomeError("No such application." if not hits else "That reference matches several applications; use more characters.")
    return hits[0]


def update_stage(db: Database, ref: str, stage: str, *, followup_days: int = 7, today: str | None = None):
    """Move one application to a stage. Offer, Rejected and Withdrawn end the follow-up nudge; moving back to
    Applied starts a fresh one."""
    status = stage_status(stage)
    app_id = resolve(db, ref)
    if status in _CLOSED:
        return update_status(db, app_id, status, next_action="", next_action_date="")
    base = date.fromisoformat(today) if today else date.today()
    nxt = (base.fromordinal(base.toordinal() + followup_days)).isoformat() if status == AppStatus.APPLIED else None
    return update_status(db, app_id, status, next_action="Follow up" if nxt else None, next_action_date=nxt)


def applied_rows_text(rows: list[dict]) -> list[str]:
    if not rows:
        return ["No submitted applications yet."]
    return [f"  {r['ref']}  {r['submitted_at'] or '-':10}  {r['stage']:17} {r['company'][:24]:24} {r['title'][:40]}"
            + (f"  follow up {r['next_follow_up']}" + (" (due)" if r["due"] else "") if r["next_follow_up"] else "") for r in rows]


def short_date(iso: str, today: date | None = None) -> str:
    """'2026-12-23' -> 'Dec 23' (with the year when it is not the current year). Anything else is returned as it is."""
    try:
        d = date.fromisoformat(str(iso)[:10])
    except ValueError:
        return str(iso or "")
    cur = (today or date.today()).year
    return f"{d:%b} {d.day}" + ("" if d.year == cur else f", {d.year}")


def followup_text(iso: str, due: bool) -> str:
    return f"Follow up {short_date(iso)}" + (" (due)" if due else "") if iso else ""


def applied_fragment(rows: list[dict]) -> str:
    """The body of an 'Applied' page (put it inside views.layout). The stage <select> is wired by static/applied.js,
    which posts {"stage": ...} to /api/applied/<ref>/stage."""
    if not rows:
        return '<h1 class="ph">Applied</h1><p class="mut">Nothing submitted yet.</p>'
    items = []
    for r in rows:
        opts = "".join(f'<option{" selected" if n == r["stage"] else ""}>{escape(n)}</option>' for n, _ in STAGES)
        if r["stage"] not in dict(STAGES):
            opts = f'<option selected>{escape(r["stage"])}</option>' + opts
        nudge = (f'<span class="fu {"warn" if r["due"] else "mut"} small" data-fu>{escape(followup_text(r["next_follow_up"], r["due"]))}</span>'
                 if r["next_follow_up"] else '<span class="fu mut small" data-fu></span>')
        items.append(f'<li class="card"><div class="qb"><b>{escape(r["company"])}</b><span>{escape(r["title"])}</span>'
                     f'<span class="mut small">Applied {escape(short_date(r["submitted_at"]))}</span>{nudge}</div>'
                     f'<div class="stagebox"><label class="small mut" for="st-{escape(r["ref"])}">Stage</label>'
                     f'<select class="stagesel" id="st-{escape(r["ref"])}" data-ref="{escape(r["ref"])}" aria-label="Stage for {escape(r["company"])}">{opts}</select>'
                     '<span class="actmsg stagemsg" role="status" aria-live="polite"></span></div></li>')
    return f'<h1 class="ph">Applied <small>{len(rows)}</small></h1><ul class="cards" id="applied">{"".join(items)}</ul>'


def handle_stage_post(db: Database, ref: str, body: dict, *, followup_days: int = 7) -> tuple[int, dict]:
    """Server helper: (http status, json) for POST /api/applied/<ref>/stage with {"stage": "Interview"}."""
    try:
        app = update_stage(db, ref, str(body.get("stage", "")), followup_days=followup_days)
    except OutcomeError as e:
        return 400, {"ok": False, "message": str(e)}
    except ValueError as e:
        return 404, {"ok": False, "message": str(e)}
    nxt = "" if app.status in _CLOSED else app.next_action_date
    due = bool(nxt and nxt <= date.today().isoformat())
    return 200, {"ok": True, "stage": stage_label(app.status), "next_follow_up": app.next_action_date,
                 "followup": followup_text(nxt, due), "due": due}
