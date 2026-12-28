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
from urllib.parse import quote

from .. import dashboard
from ..packet import export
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
    if key in ("assessment", "oa", "online test"):
        return AppStatus.ASSESSMENT
    if key == "sent":
        return AppStatus.APPLIED
    if key in ("employer said no", "no"):
        return AppStatus.REJECTED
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
                    "title": a.role, "submitted_at": a.date_applied, "stage": stage_label(a.status), "key": a.status.value,
                    "url": a.url, "next_follow_up": "" if a.status in _CLOSED else a.next_action_date, "due": due,
                    "notes": a.notes})
    try:  # email flags: confirmed_by_email, email_configured, no_confirmation, email_suggestion (never breaks the list)
        from ..mailtrack import apply as mail_apply

        mail_apply.annotate(db, out)
    except Exception:  # noqa: BLE001
        pass
    return out


def resolve(db: Database, ref: str) -> str:
    """An application id, a 8-hex ref or a unique id prefix -> the application id."""
    ref = (ref or "").strip()
    ids = [a.application_id for a in db.list_applications()]
    hits = [i for i in ids if i == ref or app_ref(i) == ref] or [i for i in ids if ref and i.startswith(ref)]
    if len(hits) != 1:
        raise OutcomeError("No such application." if not hits else "That reference matches several applications; use more characters.")
    return hits[0]


def update_stage(db: Database, ref: str, stage: str, *, followup_days: int = 7, today: str | None = None,
                 source: str = "web"):
    """Move one application to a stage. Offer, Rejected and Withdrawn end the follow-up nudge; moving back to
    Applied starts a fresh one."""
    status = stage_status(stage)
    app_id = resolve(db, ref)
    if status in _CLOSED:
        return update_status(db, app_id, status, next_action="", next_action_date="", source=source)
    base = date.fromisoformat(today) if today else date.today()
    nxt = (base.fromordinal(base.toordinal() + followup_days)).isoformat() if status == AppStatus.APPLIED else None
    return update_status(db, app_id, status, next_action="Follow up" if nxt else None, next_action_date=nxt,
                         source=source)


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


# History page: the six stages the owner moves an application through. The key is the stored status; the label is
# what the page says ("Sent" for Applied, "Employer said no" for Rejected). The API still takes the older names.
HISTORY_STAGES = (("applied", "Sent"), ("assessment", "Online test"), ("interview", "Interview"), ("offer", "Offer"),
                  ("rejected", "Employer said no"), ("withdrawn", "Withdrawn"))
_HIST_LABEL = dict(HISTORY_STAGES)
_HIST_GROUP = {"screen": "interview", "ghosted": "rejected"}  # filter chips fold these two into their neighbour
_API_NAME = {"applied": "Applied", "assessment": "Online assessment", "interview": "Interview", "offer": "Offer",
             "rejected": "Rejected", "withdrawn": "Withdrawn"}


def stage_chip_label(key: str) -> str:
    return _HIST_LABEL.get(key) or key.capitalize()


def chip_key(key: str) -> str:
    """The filter chip a stored status belongs to."""
    return _HIST_GROUP.get(key, key)


def history_summary(rows: list[dict]) -> dict:
    """Totals for the History header. ``rate`` is the share of applications (withdrawn ones left out) that got any
    reply (online test, screen, interview, offer or a no); None when there is nothing to divide by."""
    total = len(rows)
    by = {}
    for r in rows:
        by[chip_key(r["key"])] = by.get(chip_key(r["key"]), 0) + 1
    base = total - by.get("withdrawn", 0)
    replied = sum(1 for r in rows if r["key"] not in ("applied", "withdrawn", "ghosted"))
    return {"total": total, "interviews": by.get("interview", 0), "offers": by.get("offer", 0), "by": by,
            "rate": round(100 * replied / base) if base > 0 else None}


def month_key(iso: str) -> str:
    return (iso or "")[:7]


def month_title(key: str) -> str:
    try:
        d = date.fromisoformat(key + "-01")
    except ValueError:
        return "Date not recorded"
    return f"{d:%B %Y}"


def sent_files(db: Database, settings, rows: list[dict]) -> None:
    """Add ``files`` ([(label, href)]) to each row: the resume and cover note kept in the application's packet
    folder, served by the existing /review/<ref>/file route. A row with no packet or no file gets no links."""
    from . import board, review
    for r in rows:
        r["files"] = []
        try:
            st = db.get_job(r["job_id"])
            if st is None:
                continue
            c = db.get_company(st.job.company_id)
            folder = review.packet_folder(settings, st, c.name if c else st.job.company_id)
            if not folder.is_dir():
                continue
            ref = board.job_ref(r["job_id"])
            resume = cover = ""
            for p in sorted(folder.iterdir()):
                if review.safe_file(folder, p.name) is None:
                    continue
                low = p.name.lower()
                if low.endswith(".pdf") and ".prev" not in low and not resume:
                    resume = p.name
                elif low == export.COVER_NAME:
                    cover = p.name
            for label, name in (("Resume", resume), ("Cover note", cover)):
                if name:
                    r["files"].append((label, f"/review/{ref}/file/{quote(name)}"))
        except Exception:  # noqa: BLE001 - a missing packet never breaks the page
            r["files"] = []


def _tags(r: dict) -> str:
    """Small marks after the company: 'Manual' (added by hand) and 'Confirmed by email' (a later phase fills the key)."""
    return ('<span class="mtag">Manual</span>' if r.get("manual") else "") + \
           ('<span class="mtag em">Confirmed by email</span>' if r.get("confirmed_by_email") else "")


def attach_source(db: Database, rows: list[dict]) -> None:
    """Set ``manual`` on each row from applications.source (the Application dataclass does not carry it)."""
    src = {x["application_id"]: x["source"] for x in db.conn.execute("SELECT application_id, source FROM applications")}
    for r in rows:
        r["manual"] = src.get(r["id"]) == "manual"


def _row_html(r: dict) -> str:
    key = r["key"]
    opts = "".join(f'<option value="{escape(_API_NAME[k])}"{" selected" if k == key else ""}>{escape(lbl)}</option>'
                   for k, lbl in HISTORY_STAGES)
    if key not in _API_NAME:
        opts = f'<option selected>{escape(stage_chip_label(key))}</option>' + opts
    nudge = (f'<span class="fu {"warn" if r["due"] else "mut"} small" data-fu>{escape(followup_text(r["next_follow_up"], r["due"]))}</span>'
             if r["next_follow_up"] else '<span class="fu mut small" data-fu></span>')
    url = dashboard.safe_url(r.get("url") or "") if r.get("url") else ""
    links = ([f'<a class="hl" href="{escape(url)}" target="_blank" rel="noopener noreferrer">Posting<span class="sr"> for {escape(r["company"])}</span> &#8599;</a>'] if url else [])
    links += [f'<a class="hl" href="{escape(h)}" target="_blank" rel="noopener noreferrer">{escape(lbl)}<span class="sr"> for {escape(r["company"])}</span></a>'
              for lbl, h in r.get("files", [])]
    text = " ".join((r["company"], r["title"])).lower()
    return (f'<li class="hrow card" id="app-{escape(r["ref"])}" data-stage="{escape(chip_key(key))}" data-text="{escape(text)}" data-ref="{escape(r["ref"])}" '
            f'data-due="{1 if r["due"] else 0}" data-email="{1 if r.get("confirmed_by_email") else 0}">'
            f'<div class="hmain"><div class="h1l"><b class="hco">{escape(r["company"])}</b>{_tags(r)}<span class="hrole">{escape(r["title"])}</span></div>'
            f'<div class="h2l small"><span class="hmeta mut">Sent {escape(short_date(r["submitted_at"]))}</span>{nudge}'
            f'{"".join(links)}</div></div>'
            f'<div class="stagebox"><select class="stagesel st-{escape(chip_key(key))}" id="st-{escape(r["ref"])}" data-ref="{escape(r["ref"])}" '
            f'aria-label="Stage for {escape(r["company"])}">{opts}</select>'
            '<span class="actmsg stagemsg" role="status" aria-live="polite"></span></div></li>')


def applied_fragment(rows: list[dict], *, stage: str = "", q: str = "") -> str:
    """The body of the History page (put it inside views.layout): title, counts, search, stage chips with counts and
    the rows grouped by month, newest first. Filtering is done in static/applied.js (the same ``stage`` and ``q``
    come in from the URL so a link from the Board opens already filtered). The stage <select> in each row is wired
    by applied.js, which posts {"stage": ...} to /api/applied/<ref>/stage."""
    if not rows:
        return '<h1 class="ph">History</h1><p class="mut empty">Nothing sent yet. Every application you send will be listed here.</p>'
    sm = history_summary(rows)
    rate = f'<div class="hstat b2"><b>{sm["rate"]}%</b><span>heard back</span></div>' if sm["rate"] is not None else ""
    stats = (f'<div class="hstats"><div class="hstat"><b>{sm["total"]}</b><span>sent</span></div>'
             f'<div class="hstat g2"><b data-hn="interview">{sm["interviews"]}</b><span>{"interview" if sm["interviews"] == 1 else "interviews"}</span></div>'
             f'<div class="hstat g2"><b data-hn="offer">{sm["offers"]}</b><span>{"offer" if sm["offers"] == 1 else "offers"}</span></div>{rate}</div>')
    stage = stage if stage in _HIST_LABEL else ""
    chips = (f'<button type="button" class="chip{" on" if not stage else ""}" data-hstage="" aria-pressed="{"false" if stage else "true"}">All · <span data-hn="all">{sm["total"]}</span></button>'
             + "".join(f'<button type="button" class="chip hs-{k}{" on" if k == stage else ""}" data-hstage="{k}" aria-pressed="{"true" if k == stage else "false"}">'
                       f'{escape(lbl)} · <span data-hn="{k}">{sm["by"].get(k, 0)}</span></button>' for k, lbl in HISTORY_STAGES))
    groups, cur, items = [], None, []
    ordered = sorted(rows, key=lambda r: r["submitted_at"] or "", reverse=True)
    for r in ordered:
        mk = month_key(r["submitted_at"])
        if mk != cur and items:
            groups.append((cur, items))
            items = []
        cur = mk
        items.append(_row_html(r))
    if items:
        groups.append((cur, items))
    body = "".join(f'<section class="hmonth" data-month="{escape(mk or "")}"><h2>{escape(month_title(mk or ""))} <span class="mut small" data-mn></span></h2>'
                   f'<ul class="cards" id="hm-{escape(mk or "none")}">{"".join(its)}</ul></section>' for mk, its in groups)
    return (f'<h1 class="ph">History <small>every application you have sent</small></h1>{stats}'
            f'<label class="search hsearch"><span class="sr">Search history</span><input type="search" id="hsearch" value="{escape(q)}" placeholder="Search company or role" aria-label="Search history"></label>'
            f'<div class="chips hchips" role="group" aria-label="Filter by stage">{chips}</div>'
            f'<p class="mut empty" id="hnone" hidden>Nothing matches. Clear the search or pick All.</p>'
            f'<div id="applied" data-stage="{escape(stage)}">{body}</div>')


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


# ---------------------------------------------------------------------------------------------- Sent list (UI reorg)
RATE_MIN = 30  # no response rate below this many sent
OUTCOME_TAG = {"assessment": "Test", "screen": "Interview", "interview": "Interview", "offer": "Offer",
               "rejected": "Closed", "ghosted": "Closed", "withdrawn": "Closed"}  # the latest outcome as a small tag


def age_days(iso: str, today: date | None = None) -> int:
    """Whole days since an ISO date (0 for a bad or future date)."""
    try:
        return max(0, ((today or date.today()) - date.fromisoformat(str(iso)[:10])).days)
    except ValueError:
        return 0


def age_text(iso: str, today: date | None = None) -> str:
    try:
        d = date.fromisoformat(str(iso)[:10])
    except ValueError:
        return ""
    n = ((today or date.today()) - d).days
    if n < 0 or n > 45:
        return short_date(iso, today)
    return "today" if n == 0 else f"{n}d ago"


def is_closed_key(key: str) -> bool:
    return chip_key(key) in ("rejected", "withdrawn")


def add_toolbar(today: str) -> str:
    """+ Add an application and its form (an inline panel on desktop, a bottom sheet on a phone)."""
    return ('<button type="button" class="btn addbtn" id="addopen" aria-expanded="false" aria-controls="addpanel">'
            '<span aria-hidden="true">+</span> Add an application</button>'
            '<form class="addpanel" id="addpanel" hidden novalidate aria-label="Add an application">'
            '<h2>Add an application</h2><p class="mut small">For one you sent outside the tool.</p>'
            '<label>Company <span class="req">(required)</span><input type="text" name="company" id="addco" autocomplete="off" required maxlength="120"></label>'
            '<label>Role title <span class="req">(required)</span><input type="text" name="title" id="addtitle" autocomplete="off" required maxlength="160"></label>'
            '<label>Posting link <span class="mut">(optional)</span><input type="url" name="url" id="addurl" inputmode="url" placeholder="https://" maxlength="500"></label>'
            f'<label>Date applied<input type="date" name="date" id="adddate" value="{escape(today)}" max="{escape(today)}"></label>'
            '<div class="addact"><button type="submit" class="btn primary" id="addgo">Add</button>'
            '<button type="button" class="ghost" id="addcancel">Cancel</button></div>'
            '<p class="addmsg small" id="addmsg" role="status" aria-live="polite"></p></form>')


def sent_section(rows: list[dict], *, stage: str = "", q: str = "") -> str:
    """The Sent part of the List view: totals, search, filter chips and the rows by month. Filtering and the stage
    control are wired by static/applied.js (rows carry data-stage/data-due/data-email)."""
    if not rows:
        return ('<section class="card dayone" id="sentsec" aria-labelledby="d1h"><div class="d1art" aria-hidden="true"><i class="y"></i><i class="b"></i><i class="g"></i></div>'
                '<h2 id="d1h">Nothing sent yet</h2>'
                '<p class="mut">Applications you send land here: from Check and send, from Mark as applied on a role in Discover, '
                'or with Add an application.</p>'
                '<p class="d1btns"><button type="button" class="btn primary" id="addopen2">+ Add an application</button>'
                '<a class="btn" href="/discover">Open Discover</a></p>'
                '<p class="mut small">Applied outside the tool? Use <b>Mark as applied</b> on any role in Discover.</p></section>')
    sm = history_summary(rows)
    n_due = sum(1 for r in rows if r["due"])
    n_mail = sum(1 for r in rows if r.get("confirmed_by_email"))
    rate = (f'<div class="hstat b2"><b>{sm["rate"]}%</b><span>heard back</span></div>'
            if sm["rate"] is not None and sm["total"] >= RATE_MIN else "")
    stats = (f'<div class="hstats"><div class="hstat"><b>{sm["total"]}</b><span>sent</span></div>'
             f'<div class="hstat g2"><b data-hn="interview">{sm["interviews"]}</b><span>{"interview" if sm["interviews"] == 1 else "interviews"}</span></div>'
             f'<div class="hstat g2"><b data-hn="offer">{sm["offers"]}</b><span>{"offer" if sm["offers"] == 1 else "offers"}</span></div>{rate}</div>')
    stage = stage if stage in _HIST_LABEL else ""
    chips = (f'<button type="button" class="chip{" on" if not stage else ""}" data-hstage="" aria-pressed="{"false" if stage else "true"}">All <span class="n" data-hn="all">{sm["total"]}</span></button>'
             f'<button type="button" class="chip" data-hflt="due" aria-pressed="false">Needs follow-up <span class="n" data-hn="due">{n_due}</span></button>'
             + (f'<button type="button" class="chip" data-hflt="email" aria-pressed="false">From email <span class="n" data-hn="email">{n_mail}</span></button>' if n_mail else "")
             + "".join(f'<button type="button" class="chip hs-{k}{" on" if k == stage else ""}" data-hstage="{k}" aria-pressed="{"true" if k == stage else "false"}">'
                       f'{escape(lbl)} <span class="n" data-hn="{k}">{sm["by"].get(k, 0)}</span></button>' for k, lbl in HISTORY_STAGES))
    groups, cur, items = [], None, []
    for r in sorted(rows, key=lambda r: r["submitted_at"] or "", reverse=True):
        mk = month_key(r["submitted_at"])
        if mk != cur and items:
            groups.append((cur, items))
            items = []
        cur = mk
        items.append(_row_html(r))
    if items:
        groups.append((cur, items))
    months = "".join(f'<section class="hmonth" data-month="{escape(mk or "")}"><h2>{escape(month_title(mk or ""))} <span class="mut small" data-mn></span></h2>'
                     f'<ul class="cards" id="hm-{escape(mk or "none")}">{"".join(its)}</ul></section>' for mk, its in groups)
    return (f'<section id="sentsec" aria-labelledby="senth"><h2 class="sech" id="senth">Sent</h2>{stats}'
            f'<label class="search hsearch"><span class="sr">Search sent applications</span>'
            f'<input type="search" id="hsearch" value="{escape(q)}" placeholder="Search company or role" aria-label="Search sent applications"></label>'
            f'<div class="chips hchips wrapchips" role="group" aria-label="Filter">{chips}</div>'
            '<p class="mut empty" id="hnone" hidden>Nothing matches. Clear the search or pick All.</p>'
            f'<div id="applied" data-stage="{escape(stage)}">{months}</div></section>')
