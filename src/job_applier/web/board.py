"""Board data and selection actions, shared by the pages and the API (read-only except the selections table)."""

from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime, timedelta, timezone

from .. import dashboard
from . import stats
from ..config import Settings
from ..db import SELECTION_ACTIVE, Database
from ..models import JobState, Stage
from ..pipeline import tailor_queue
from ..pipeline.filter import is_internship
from . import plain

REF_LEN = 8
NEW = "new"
# a job in one of these states can be picked (again); everything else is already on its way
PICKABLE = frozenset({NEW, "failed", "cancelled", "skipped", "needs_you", "interrupted"})
LABELS = {"selected": "picked", "tailoring": "tailoring", "filling": "filling the form", "needs_you": "needs you",
          "needs_human": "needs you", "interrupted": "stopped", "ready_to_review": "ready to check", "submitted": "sent",
          "held": "held", "skipped": "skipped", "failed": "failed", "cancelled": NEW, NEW: NEW}


def job_ref(job_id: str) -> str:
    """The same short handle the CLI prints (`./run list`)."""
    return hashlib.sha1(job_id.encode()).hexdigest()[:REF_LEN]


def status_map(db: Database) -> dict[str, tuple[str, str]]:
    """job_id -> (status key, message): picks first, then the apply queue, then recorded applications."""
    out: dict[str, tuple[str, str]] = {}
    for r in db.conn.execute("SELECT job_id FROM applications WHERE status != 'draft' AND status != 'withdrawn'"):
        out[r["job_id"]] = ("submitted", "")
    for q in db.list_queue():
        out[q["job_id"]] = (q["status"], q["detail"] or q["reason"] or "")
    for s in db.list_selections():
        if s["status"] == "cancelled":
            continue
        out[s["job_id"]] = (s["status"], s["message"])
    return out


def label(status: str) -> str:
    return LABELS.get(status, status.replace("_", " "))


def ready_label(rows) -> str:
    """The name of a Ready to check group or column: when every item there needs a re-open, say so."""
    rows = list(rows)
    if rows and all(r.get("needs_reopen") for r in rows):
        return "Re-open and check"
    return label("ready_to_review").capitalize()


def _board_row(r: dict, status: dict) -> dict:
    key, msg = status.get(r["job_id"], (NEW, ""))
    return {"ref": job_ref(r["job_id"]), "job_id": r["job_id"], "company": r["company"], "title": r["title"],
            "location": r["location"], "posted": r["posted"], "years": r["years"], "years_n": r["years_n"],
            "tier": r["tier"], "pct": r["pct"], "url": r["url"], "flags": list(r["flags"] or []),
            "new": bool(r["new"]), "iso": (r["state"].job.posted_at or "")[:10], "seen": _seen_day(r["state"]), "status": key,
            "message": plain.fix_pronoun(msg, r["company"]),
            "pickable": key in PICKABLE, "source": r["state"].job.source, "link": r["link"],
            "intern": is_internship(r["state"].job), "maybe": r.get("maybe", ""),
            "rank": r.get("rank_score", -1), "band": BAND_WORDS.get(r.get("rank_band", ""), ""),
            "whyrank": r.get("why_rank", ""), "whyfull": r.get("why_rank_full", "") or r.get("why_rank", ""), "closing": bool(r.get("closing_soon")), "marked": bool(r.get("marked")), "gave_up": bool(r.get("gave_up")),
            "closes": r.get("closes", ""), "remote": _is_remote(r["state"].job), "reqs": _requirements(r["state"])}


def _is_remote(job) -> bool:
    return getattr(job.remote, "value", job.remote) == "remote" or "remote" in (job.location or "").lower()


def _requirements(state) -> list[list]:
    """[[requirement, met|partial|gap, dealbreaker], ...] from the stored score (already loaded with the job row);
    [] when the role was not scored or the JSON cannot be read."""
    if not state.score_json:
        return []
    try:
        reqs = json.loads(state.score_json)["assessment"]["requirements"]
        return [[str(x["requirement"]), str(x["status"]), bool(x.get("dealbreaker"))] for x in reqs][:12]
    except (ValueError, KeyError, TypeError):
        return []


def _seen_day(state) -> str:
    """The local date a role was first seen, 'YYYY-MM-DD' (the Board's day filter keys on it)."""
    t = dashboard._parse(getattr(state, "first_seen", "") or "")
    return t.astimezone().date().isoformat() if t is not None else ""


BAND_WORDS = {"High": "Strong", "Medium": "OK"}  # Low shows nothing: a guide, never a verdict


def profile_scorer(settings):
    """The free profile pre-score as a callable, or None when there is no profile. Read in memory only."""
    try:
        from ..config import load_profile
        from ..scoring.prescore import PreScorer
        return PreScorer(load_profile(settings))
    except Exception:  # noqa: BLE001 - no profile / unreadable: rank without the skills signal
        return None


_ROLES_MEMO: dict = {}  # db path -> (signature, monotonic time, result)
ROLES_MEMO_TTL = 300.0  # seconds: ages like "posted 2d ago" never drift by more than this


_SIG_SQL = ("SELECT COUNT(*), MAX(last_seen), MAX(first_seen), SUM(is_open), MAX(closed_at), SUM(needs_refilter), "
            "TOTAL(LENGTH(stage) + 7*LENGTH(filter_code) + 11*LENGTH(IFNULL(tier,'')) + 13*IFNULL(match_pct,0) "
            "+ 17*LENGTH(closes_at) + 19*LENGTH(location) + 23*missed_runs) FROM jobs")


def _db_signature(db: Database):
    """A cheap (~20 ms) fingerprint of everything the counted-roles list reads: jobs (seen, open, closed, stage, filter,
    tier, score, deadline, place), hidden roles, inactive companies and the board overrides file. Any change -> recompute."""
    import os
    from ..netcheck import STATUS_FILE
    raw = str(getattr(db, "path", "") or "")
    if not raw or raw == ":memory:":
        return None
    try:
        jobs = tuple(db.conn.execute(_SIG_SQL).fetchone())
        hid = tuple(db.conn.execute("SELECT COUNT(*), MAX(hidden_at) FROM hidden_jobs").fetchone())
        cos = tuple(db.conn.execute("SELECT COUNT(*), SUM(active) FROM companies").fetchone())
        runs = tuple(db.conn.execute("SELECT (SELECT MAX(id) FROM fetch_runs), (SELECT MAX(id) FROM fetch_run_summaries), "
                                     "(SELECT COUNT(*) FROM fetch_run_summaries WHERE state = 'running')").fetchone())
    except Exception:  # noqa: BLE001 - no fingerprint, no cache
        return None
    try:
        resc = tuple(db.conn.execute("SELECT COUNT(*), MAX(rowid) FROM rescues").fetchone())
    except Exception:  # noqa: BLE001 - an old database without the table
        resc = (None,)
    extra = []
    for name in ("board_overrides.json", STATUS_FILE):
        try:
            extra.append(os.stat(os.path.join(os.path.dirname(raw), name)).st_mtime_ns)
        except OSError:
            extra.append(None)
    return jobs + hid + cos + runs + resc + tuple(extra)


def _counted_roles_memo(db: Database, criteria, scorer):
    """dashboard.counted_roles is the slow part of Home and Discover (~0.5 s on a real database). Reuse the last result
    while the database file is unchanged and it is younger than ROLES_MEMO_TTL. The caller gets a deep copy, because
    board_rows decorates the rows in place."""
    import copy
    import time
    sig = _db_signature(db)
    key = (str(getattr(db, "path", "")), repr(criteria), scorer is not None)
    hit = _ROLES_MEMO.get(key)
    now = time.monotonic()
    if sig is not None and hit and hit[0] == sig and now - hit[1] < ROLES_MEMO_TTL:
        return copy.deepcopy(hit[2])
    d = dashboard.counted_roles(db, criteria, scorer=scorer)
    if sig is not None:
        if len(_ROLES_MEMO) > 8:
            _ROLES_MEMO.clear()
        _ROLES_MEMO[key] = (sig, now, copy.deepcopy(d))
    return d


def board_rows(db: Database, criteria, scorer=None, giveup_attempts: int = 4) -> tuple[list[dict], dict]:
    """The dashboard's counted live roles plus a status each. Returns (rows, the raw dashboard dict).

    The Maybe roles (provisional: location not confirmed / waiting for the description) are never in ``rows`` (so
    the All count is the dashboard's count); they come as ``d["maybe_rows"]``, same shape plus a plain ``maybe`` reason."""
    d = _counted_roles_memo(db, criteria, scorer)
    status = status_map(db)
    try:
        from ..pipeline.ingest import gave_up_ids
        gave = gave_up_ids(db, giveup_attempts)
    except Exception:  # noqa: BLE001
        gave = set()
    for r in d.get("maybe", []):
        r["gave_up"] = r["job_id"] in gave
    d["maybe_rows"] = [_board_row(r, status) for r in d.get("maybe", [])]
    d["hidden_rows"] = [_board_row(r, status) for r in d.get("hidden", [])]
    return [_board_row(r, status) for r in d["roles"]], d


def resolve_ref(db: Database, ref: str) -> JobState | None:
    ref = (ref or "").strip()
    if len(ref) != REF_LEN:
        return None
    for s in db.list_jobs(open_only=False):
        if job_ref(s.job.job_id) == ref:
            return s
    return None


def select_refs(db: Database, settings: Settings, criteria, refs: list[str],
                force: list[str] | tuple = ()) -> tuple[list[str], list[dict]]:
    """Pick jobs. Returns (accepted refs, refused [{ref, message}]). The rule filter and seniority gate apply now.
    A Maybe (provisional) role is refused with ``confirm: true`` and a question unless its ref is in ``force``
    (the owner confirmed); the override is recorded on the pick."""
    forced_refs = set(force or ())
    by_ref = {job_ref(s.job.job_id): s for s in db.list_jobs(open_only=False)}
    status = status_map(db)
    hidden = db.hidden_ids()
    max_years = getattr(criteria, "max_required_years", 0)
    accepted, refused = [], []
    for ref in dict.fromkeys(refs):
        state = by_ref.get(ref)
        if state is None:
            refused.append({"ref": ref, "message": "no such job"})
            continue
        if state.job.job_id in hidden:
            refused.append({"ref": ref, "message": "hidden by you"})
            continue
        cur = status.get(state.job.job_id, (NEW, ""))[0]
        if cur not in PICKABLE:
            refused.append({"ref": ref, "message": f"already {label(cur)}"})
            continue
        provisional = state.stage == Stage.PROVISIONAL
        why = tailor_queue.selection_refusal(db, state, criteria, max_years, forced=provisional and ref in forced_refs)
        if why:
            item = {"ref": ref, "message": why}
            if provisional and ref not in forced_refs and why == tailor_queue.maybe_confirm_message(state):
                item["confirm"] = True
            refused.append(item)
            continue
        if provisional:
            from ..pipeline.filter import maybe_reason
            db.select_job(state.job.job_id, forced_reason=maybe_reason(state.filter_reason) or "not confirmed yet")
        else:
            db.select_job(state.job.job_id)
        accepted.append(ref)
    return accepted, refused


def hide_refs(db: Database, refs: list[str], hide: bool = True) -> tuple[list[str], list[dict]]:
    """Hide (or unhide) roles for good. Keyed by job id, so a re-fetch never brings them back. Never touches picks."""
    by_ref = {job_ref(s.job.job_id): s for s in db.list_jobs(open_only=False)}
    done, refused = [], []
    statuses = status_map(db) if hide else {}  # once, not once per role
    for ref in dict.fromkeys(refs):
        state = by_ref.get(ref)
        if state is None:
            refused.append({"ref": ref, "message": "no such job"})
            continue
        if hide:
            cur = statuses.get(state.job.job_id, (NEW, ""))[0]
            if cur not in PICKABLE:
                refused.append({"ref": ref, "message": f"already {label(cur)}"})
                continue
            db.hide_job(state.job.job_id, "hidden by you")
        else:
            db.unhide_job(state.job.job_id)
        done.append(ref)
    return done, refused


def unselect_refs(db: Database, refs: list[str]) -> tuple[list[str], list[dict]]:
    """Cancel picks the worker has not started. A job already being worked on is refused."""
    by_ref = {job_ref(s.job.job_id): s for s in db.list_jobs(open_only=False)}
    done, refused = [], []
    for ref in dict.fromkeys(refs):
        state = by_ref.get(ref)
        row = db.get_selection(state.job.job_id) if state else None
        if row is None:
            refused.append({"ref": ref, "message": "not selected"})
        elif row["status"] in SELECTION_ACTIVE:
            refused.append({"ref": ref, "message": "already started"})
        elif row["status"] == "selected":
            db.set_selection(state.job.job_id, "cancelled", "cancelled by you")
            done.append(ref)
        else:
            refused.append({"ref": ref, "message": f"already {label(row['status'])}"})
    return done, refused


HANDOFF_STATES = frozenset({"needs_you", "needs_human", "interrupted"})


def needs_reopen(status: str, worker, job_id: str) -> bool:
    """A job that should have a browser page but has none: nothing is open, so it cannot be reviewed, continued or
    submitted until it is started again. A review needs its parked page; a hand-off (needs_you / needs_human) needs
    a parked or waiting page; an interrupted job (A110) never has one."""
    if worker is None:
        return False
    if status == "ready_to_review":
        return not worker.has_parked(job_id)
    if status in HANDOFF_STATES:
        return not worker.can_interact(job_id)
    return False


def lost_kind(db: Database, job_id: str, status: str) -> str:
    """Why a hand-off has no page: "noform" when the tool never found a form (a re-run would fail the same way, so
    the owner is sent to the posting), else "lost" (a page that was open and is gone: Resume)."""
    q = db.get_queue(job_id)
    sel = db.get_selection(job_id)
    if q is not None and q["status"] == "needs_human" and q["reason"] == "no_form" and (sel is None or sel["status"] == "needs_you"):
        return "noform"
    return "lost"


def lost_line(status: str, message: str = "") -> str:
    """The one plain line shown when a job has no page: the stored words after a restart, else the general line."""
    from . import review
    return message if status == "interrupted" and message else review.LOST_LINE


def queue_rows(db: Database, worker=None) -> list[dict]:
    """Every pick with its job, newest activity last in the worker's order (oldest pick first)."""
    out = []
    names: dict[str, str] = {}
    adds = db.link_adds()  # jobs added by link: the card says so and shows the advisory notes
    for r in db.list_selections():
        if r["status"] == "cancelled":
            continue
        st = db.get_job(r["job_id"])
        cid = st.job.company_id if st else ""
        if cid not in names:
            c = db.get_company(cid) if cid else None
            names[cid] = c.name if c else cid
        out.append({"ref": job_ref(r["job_id"]), "job_id": r["job_id"], "company": names[cid],
                    "title": st.job.title if st else r["job_id"], "status": r["status"],
                    "message": plain.fix_pronoun(r["message"], names[cid]),
                    "updated": r["updated_at"], "minutes": minutes_since(r["updated_at"]),
                    "needs_reopen": needs_reopen(r["status"], worker, r["job_id"]),
                    "kind": lost_kind(db, r["job_id"], r["status"]) if r["status"] in HANDOFF_STATES else "",
                    "url": (st.job.url if st else "") or "",
                    "by_link": bool(st and st.job.source == "manual_link"),
                    "readable": bool((adds.get(r["job_id"]) or {}).get("readable", True)), "link_warns": (adds.get(r["job_id"]) or {}).get("warnings", [])})
    # A ready-to-check form can live only in the apply queue (no pick row): the same sources review_rows and the
    # counts use, so Home, Needs you and the Applications board agree on "Ready to check".
    by_job = {r["job_id"]: r for r in out}
    for q in db.list_queue(["ready_to_review"]):
        jid = q["job_id"]
        row = by_job.get(jid)
        if row is not None:
            if row["status"] not in NEEDS_STATES and row["status"] != "ready_to_review":
                row["status"] = "ready_to_review"
                row["needs_reopen"] = needs_reopen("ready_to_review", worker, jid)
            continue
        st = db.get_job(jid)
        if st is None:
            continue
        c = db.get_company(st.job.company_id)
        name = c.name if c else st.job.company_id
        out.append({"ref": job_ref(jid), "job_id": jid, "company": name, "title": st.job.title, "status": "ready_to_review",
                    "message": "", "updated": q["updated_at"], "minutes": minutes_since(q["updated_at"]),
                    "needs_reopen": needs_reopen("ready_to_review", worker, jid), "kind": "", "url": st.job.url or "",
                    "by_link": st.job.source == "manual_link", "link_warns": (adds.get(jid) or {}).get("warnings", [])})
    return out


STEPS = ("selected", "tailoring", "filling", "needs_you", "ready_to_review", "submitted")

# The five steps of an application, and where each status sits (1 based). One place, used by the page and the poll.
STEP_NAMES = ("Picked", "Tailoring", "Filling", "Check", "Sent")
STEP_AT = {"selected": 1, "tailoring": 2, "filling": 3, "needs_you": 4, "needs_human": 4, "interrupted": 4,
           "ready_to_review": 4, "submitted": 5}
NEEDS_STATES = frozenset({"needs_you", "needs_human", "interrupted"})


def minutes_since(iso: str, now: datetime | None = None) -> float | None:
    t = _utc(iso)
    if t is None:
        return None
    return max(0.0, ((now or datetime.now(timezone.utc)) - t).total_seconds() / 60)


def span_words(minutes: float | None) -> str:
    """'just now', '22 min', '1 h', '3 h', '1 day'."""
    if minutes is None:
        return ""
    if minutes < 1:
        return "just now"
    if minutes < 90:
        return f"{minutes:.0f} min"
    if minutes < 36 * 60:
        return f"{minutes / 60:.0f} h"
    d = round(minutes / 1440)
    return f"{d} day" + ("" if d == 1 else "s")


_Q = re.compile(r"(\d+) questions? only you can answer")


def needs_kind(r: dict) -> dict:
    """What kind of help a Needs-you row is, as {chip, action, kind}. ``chip`` is the small label, ``action`` the
    words on its one main button. Rows with no page behind them (``lost``) are Stopped or No form found."""
    text, reason = r.get("text", ""), (r.get("reason") or "").lower()
    if r.get("lost"):
        return ({"kind": "noform", "chip": "No form found", "action": "Open the posting"} if r.get("kind") == "noform"
                else {"kind": "stopped", "chip": "Stopped", "action": "Resume"})
    nk = (r.get("needs_kind") or "").lower()
    if nk in ("sign_in_needed", "sign_in_failed"):
        return {"kind": "signin", "chip": "Sign in", "action": "Save login", "form": nk}
    if nk == "create_account_confirm":
        return {"kind": "confirm", "chip": "Account", "action": "Create account"}
    if nk == "email_code":
        return {"kind": "account", "chip": "Email code", "action": "Enter email code"}
    if nk == "consent_boxes":
        return {"kind": "consent", "chip": "Consent", "action": "Tick consent boxes"}
    if reason in ("login", "verify_login", "needs_login") or text.startswith(("Create your", "Sign in to")):
        return {"kind": "account", "chip": "Account", "action": "Create account" if text.startswith("Create your") else "Sign in"}
    if reason == "needs_input" or "question" in text.lower():
        m = _Q.search(text)
        n = int(m.group(1)) if m else 0
        return {"kind": "question", "chip": "Question", "action": "Answer 1 question" if n == 1 else f"Answer {n} questions" if n else "Answer questions"}
    if reason == "verify":
        return {"kind": "account", "chip": "Email", "action": "Open"}
    if reason == "captcha":
        return {"kind": "captcha", "chip": "Captcha", "action": "Solve on the Mac", "note": "A captcha has to be solved in the Mac window."}
    if reason == "consent":
        return {"kind": "consent", "chip": "Consent", "action": "Tick consent boxes"}
    return {"kind": "other", "chip": "Needs you", "action": "Open"}


# One primary action per card, the same on the Applications board and list (Home and Needs you can use it too).
# Returns {"label", "href", "act", "secondary": [{"label", "href", "act"}], "note"}: exactly one of href (a link) or act
# (a button hook: start, reopen, login, account, formlink, confirm) is set. Needs-you labels come from needs_kind,
# so the words match the Needs you page; pages_board.action_buttons renders those same buttons.
UNREADABLE_HINT = "Couldn't read the posting. Open the link to check it first."


def card_action(r: dict, col: str = "") -> dict:
    """``col``: picked | filling | needs | ready | sent (derived from r["status"] when empty)."""
    ref = r.get("ref", "")
    col = col or {"selected": "picked", "tailoring": "filling", "filling": "filling", "ready_to_review": "ready",
                  "submitted": "sent"}.get(r.get("status", ""), "needs" if r.get("status") in NEEDS_STATES or r.get("text") else "sent")
    back = "?back=applications"
    if col == "picked":
        ahead = int(r.get("ahead") or 0)
        unread = r.get("by_link") and r.get("readable") is False
        return {"label": "Start now", "href": "", "act": "start", "note": f"Starts after {ahead} other{'' if ahead == 1 else 's'}" if ahead else "",
                "hint": UNREADABLE_HINT if unread else "", "hint_url": (r.get("url") or "") if unread else "",
                "secondary": [{"label": "Remove", "href": "", "act": "unselect"}]}
    if col == "filling":
        if r.get("needs_reopen"):
            return {"label": "Resume", "href": "", "act": "reopen", "note": "", "secondary": []}
        return {"label": "Watch", "href": f"/live/{ref}{back}", "act": "", "note": "", "secondary": []}
    if col == "needs":
        k = needs_kind(r)
        act = {"stopped": "reopen", "signin": "login", "confirm": "account", "noform": "formlink"}.get(k["kind"], "")
        href = "" if act else f"/live/{ref}{back}"
        if k["kind"] == "noform":
            return {"label": "Give the form link", "href": "", "act": "formlink", "note": "",
                    "secondary": [{"label": "Dismiss", "href": "", "act": "dismiss"}]}
        return {"label": k["action"], "href": href, "act": act, "note": k.get("note", ""), "secondary": []}
    if col == "ready":
        return {"label": "Re-open" if r.get("needs_reopen") else "Check and send", "href": f"/review/{ref}{back}", "act": "",
                "note": "", "secondary": []}
    # sent: email hooks first (nothing sets them today), else View opens the row in the Sent list
    if r.get("email_suggestion"):
        return {"label": f"Confirm: {r['email_suggestion']}", "href": "", "act": "confirm", "note": "", "secondary": []}
    if r.get("email_configured") and r.get("no_confirmation"):
        return {"label": "Add confirmation", "href": "", "act": "markconfirmed", "note": "", "secondary": []}
    return {"label": "View", "href": f"/applications?tab=sent#app-{ref}", "act": "", "note": "", "secondary": []}


def progress_counts(rows: list[dict]) -> dict:
    """Counts for the 'In progress' line and the Applications chips. Needs-you picks are counted separately."""
    n = {"filling": 0, "tailoring": 0, "queued": 0, "ready": 0, "needs": 0}
    for r in rows:
        st = r["status"]
        if st in NEEDS_STATES:
            n["needs"] += 1
        elif st == "ready_to_review":
            n["ready"] += 1
        elif st == "filling":
            n["filling"] += 1
        elif st == "tailoring":
            n["tailoring"] += 1
        elif st == "selected":
            n["queued"] += 1
    n["working"] = n["filling"] + n["tailoring"] + n["queued"]
    return n


def progress_line(n: dict) -> str:
    bits = [f'{n["filling"]} filling'] if n["filling"] else []
    bits += [f'{n["tailoring"]} tailoring'] if n["tailoring"] else []
    bits += [f'{n["queued"]} waiting to start'] if n["queued"] else []
    bits += [f'{n["ready"]} ready to check'] if n["ready"] else []
    return " · ".join(bits)


def reason_text(reason: str, company: str, message: str = "") -> str:
    from .plain import plain_reason
    return plain_reason(reason, company, message)


def needs_counts(needs: list, ch: dict | None) -> dict:
    """(Applications + companies the check could not read.) The ONE place that says how many things need the owner: applications (the Needs-you list) and companies (the
    check's ``link_n``). The sidebar badge, the phone tab, the bell, the Board block and the Needs-you page all read
    this, so they cannot disagree."""
    apps = len(needs)
    cos = int((ch or {}).get("run_link_n", 0) or 0)  # companies the last check could not read; the quiet "never shown a job" ones stay out of the badge
    return {"apps": apps, "companies": cos, "total": apps + cos}


def counts(db: Database, needs: int) -> dict:
    review = {r["job_id"] for r in db.list_selections(["ready_to_review"])} | \
             {r["job_id"] for r in db.list_queue(["ready_to_review"])}
    waiting = {r["job_id"] for r in db.list_selections() if r["status"] not in ("cancelled", "submitted", "skipped", "failed", "held")}
    # the Applications badge counts what is in progress (Picked, Filling, Needs you, Ready to check), from every source
    waiting |= review | {r["job_id"] for r in db.list_queue(["needs_human"])}
    out = {"needs": needs, "review": len(review), "queue": len(waiting)}
    try:  # sidebar footer: the latest full / scheduled run (never a subset), honestly described
        run = last_full_run(db)
        if run:
            out["run"] = run
            out["lastrun"] = run["when"]
    except Exception:  # noqa: BLE001
        pass
    return out


def checks_view(db: Database, data_dir, now: datetime | None = None) -> dict:
    """What the sidebar, the banner and the Needs-you page need to know about the last check and any running one."""
    from .. import checks

    st = checks.status(db)
    t = _utc(st["finished"]) if st["finished"] else None
    st["when"] = local_when(t, now) if t else ""
    st["day"] = local_day(t, now) if t else ""
    st["today"] = st["day"] == "today"
    st["running"] = checks.running(data_dir)
    st["battery"] = checks.battery() if st["running"] else None
    st["nocheck"] = no_check_today(db, now)
    st["took"] = _took(db, st.get("run_id"))
    return st


def _took(db: Database, run_id) -> str:
    """'2 h 31 min' for the run the status describes (empty when its start or finish is unknown)."""
    if not run_id:
        return ""
    r = db.conn.execute("SELECT started_at, finished_at FROM fetch_run_summaries WHERE id = ?", (run_id,)).fetchone()
    a, b = (_utc(r["started_at"]), _utc(r["finished_at"])) if r else (None, None)
    if a is None or b is None or b <= a:
        return ""
    m = round((b - a).total_seconds() / 60)
    return f"{m} min" if m < 60 else f"{m // 60} h {m % 60:02d} min"


NOCHECK_HOUR = 10  # by this local hour a daily check should have started


DAILY_SCOPES = ("all", "scheduled", "quick", "aborted")  # a retry of one company or a subset says nothing; an
# outage-aborted run ran but stopped (the red banner covers it), so it is not "no check"


def no_check_today(db: Database, now: datetime | None = None) -> bool:
    """True when no daily-kind run (all / scheduled / quick; never a one-company retry or a subset) started OR
    finished today (local time) by 10:00, or the newest such run is more than 24 hours old (or there is none).
    Quiet before 10:00 unless the newest run is stale."""
    now = (now or datetime.now(timezone.utc)).astimezone()
    marks = ",".join("?" for _ in DAILY_SCOPES)
    rows = db.conn.execute(f"SELECT started_at, finished_at FROM fetch_run_summaries WHERE scope IN ({marks}) "
                           "AND state IN ('done','stopped') ORDER BY id DESC LIMIT 10", DAILY_SCOPES).fetchall()
    runs = []
    for r in rows:
        ts = [t.astimezone() for t in (_utc(r["started_at"]), _utc(r["finished_at"])) if t is not None]
        if ts:
            runs.append(ts)
    if not runs:
        return True
    if (now - max(runs[0])).total_seconds() > 24 * 3600:
        return True
    ran_today = any(t.date() == now.date() for ts in runs for t in ts)
    return now.hour >= NOCHECK_HOUR and not ran_today


def local_when(t: datetime, now: datetime | None = None) -> str:
    """Local time of day, with the date ('Dec 21, 10:41') when it is not today."""
    now = (now or datetime.now(timezone.utc)).astimezone()
    t = t.astimezone()
    hm = t.strftime("%H:%M")
    return hm if t.date() == now.date() else f"{t:%b} {t.day}, {hm}"


def local_day(t: datetime, now: datetime | None = None) -> str:
    now = (now or datetime.now(timezone.utc)).astimezone()
    t = t.astimezone()
    return "today" if t.date() == now.date() else f"{t:%b} {t.day}"


def _utc(iso: str) -> datetime | None:
    try:
        t = datetime.fromisoformat(str(iso).replace("Z", "+00:00"))
    except (ValueError, TypeError):
        return None
    return t if t.tzinfo else t.replace(tzinfo=timezone.utc)


def last_full_run(db: Database, now: datetime | None = None) -> dict | None:
    """The newest fetch run whose scope is 'all' or 'scheduled' (a subset run says nothing about coverage)."""
    r = db.conn.execute("SELECT * FROM fetch_run_summaries WHERE scope IN ('all','scheduled') "
                        "AND state IN ('done','stopped') ORDER BY id DESC LIMIT 1").fetchone()
    if not r:
        return None
    t = _utc(r["finished_at"]) or _utc(r["started_at"])
    if t is None:
        return None
    attempted, ok, failed = int(r["attempted"]), int(r["ok"]), int(r["failed"])
    return {"when": local_when(t, now), "day": local_day(t, now), "today": local_day(t, now) == "today",
            "attempted": attempted, "ok": ok, "failed": failed,
            "bad": attempted > 0 and failed * 2 > attempted, "finished": t}


def _batch_of(db: Database):
    inactive = {r["company_id"] for r in db.conn.execute("SELECT company_id FROM companies WHERE active = 0")}
    return dashboard._last_batch(db, inactive)


def _first_seen_days(rows: list[dict], now: datetime, days: int = 14) -> list[tuple[str, int]]:
    """New roles per local day for the last `days` days (by first_seen of the counted roles): [(label, n)]."""
    today = now.astimezone().date()
    per: dict = {}
    for r in rows:
        f = dashboard._parse(getattr(r.get("state"), "first_seen", "") or "")
        if f is not None:
            d = f.astimezone().date()
            per[d] = per.get(d, 0) + 1
    out = []
    for i in range(days - 1, -1, -1):
        d = today - timedelta(days=i)
        out.append((d.strftime("%b ") + str(d.day), per.get(d, 0)))
    return out


def overview(db: Database, rows: list[dict], d: dict, manual_n: int | None = None, now: datetime | None = None) -> dict:
    """Read-only numbers for the board's cards. A key is absent when its data is unavailable (the card is then hidden)."""
    now = now or datetime.now(timezone.utc)
    out: dict = {"total": len(rows), "new": sum(1 for r in rows if r["new"])}
    days = _first_seen_days(d["roles"], now)
    out["days"] = days
    out["week"] = sum(n for _l, n in days[-7:])
    sel = db.list_selections()
    wk = now - timedelta(days=7)
    picked_week = [r for r in sel if (dashboard._parse(r["selected_at"]) or now) >= wk]
    by = {}
    for r in sel:
        by[r["status"]] = by.get(r["status"], 0) + 1
    out["pipe"] = {"picked_week": len(picked_week), "selected": by.get("selected", 0),
                   "tailoring": by.get("tailoring", 0) + by.get("filling", 0), "needs": by.get("needs_you", 0) + by.get("interrupted", 0),
                   "review": by.get("ready_to_review", 0), "sent": by.get("submitted", 0)}
    try:
        n_old = db.conn.execute("SELECT COUNT(*) FROM jobs WHERE is_open = 1 AND filter_code LIKE 'YEARS_%'").fetchone()[0]
        n_tech = db.conn.execute("SELECT COUNT(*) FROM jobs WHERE is_open = 1 AND filter_code = 'NOT_TECHNICAL'").fetchone()[0]
        out["rules"] = {"pass": len(rows), "senior": n_old, "tech": n_tech}
        active = db.conn.execute("SELECT COUNT(*) FROM companies WHERE active = 1").fetchone()[0]
        from .. import checks
        st = checks.status(db, now)  # the same run the banner and the sidebar describe
        if st["state"] != "none":
            ok = st["read"] if st["of"] else st["sum_read"]
            out["cover"] = {"companies": active, "ok": ok, "manual": manual_n}
        else:
            batch, _s, _f = _batch_of(db)
            if batch:
                out["cover"] = {"companies": active, "ok": len({r["company_id"] for r in batch if r["ok"]}),
                                "manual": manual_n}
    except Exception:  # noqa: BLE001
        pass
    return out


_TL = {"selected": ("", "In queue"), "tailoring": ("now", "Tailoring resume and cover note"),
       "filling": ("now", "Filling the form"), "needs_you": ("wait", "Waiting for you"), "interrupted": ("wait", "The form closed"),
       "ready_to_review": ("ok", "Filled, ready to check"), "submitted": ("ok", "Sent"),
       "held": ("", "On hold"), "failed": ("", "Did not finish"), "skipped": ("", "Skipped")}


def timeline(db: Database, now: datetime | None = None, limit: int = 6, new_n: int | None = None) -> list[dict]:
    """Today's events: the daily run, then picks changed today (local time), then what is next in the queue."""
    now = now or datetime.now(timezone.utc)
    today = now.astimezone().date()
    out = []
    try:
        run = last_full_run(db, now)
        if run and run["today"]:
            out.append({"t": run["finished"].astimezone().strftime("%H:%M"), "kind": "" if run["bad"] else "ok",
                        "head": "Full check done", "status": "run",
                        "sub": f"{run['ok']} of {run['attempted']} boards read" + (f". {new_n} new roles" if new_n else "")})
    except Exception:  # noqa: BLE001
        pass
    nxt = []
    for r in db.list_selections():
        if r["status"] == "cancelled":
            continue
        st = db.get_job(r["job_id"])
        if st is None:
            continue
        c = db.get_company(st.job.company_id)
        name = f'{c.name if c else st.job.company_id} · {st.job.title}'
        kind, text = _TL.get(r["status"], ("", label(r["status"])))
        ref = job_ref(r["job_id"])
        if r["status"] == "selected":
            nxt.append({"t": "next", "kind": "", "head": name, "sub": text, "status": "selected", "ref": ref})
            continue
        u = dashboard._parse(r["updated_at"])
        if u is not None and u.astimezone().date() == today:
            out.append({"t": u.astimezone().strftime("%H:%M"), "kind": kind, "head": name, "sub": text, "_u": u,
                        "status": r["status"], "ref": ref})
    head, rest = out[:1], sorted(out[1:], key=lambda e: e["_u"])
    for e in rest:
        e.pop("_u", None)
    return (head + rest + nxt[:2])[-limit:]


def review_rows(db: Database, worker=None) -> list[dict]:
    ids = [r["job_id"] for r in db.list_queue(["ready_to_review"])]
    ids += [r["job_id"] for r in db.list_selections(["ready_to_review"]) if r["job_id"] not in ids]
    out = []
    for jid in ids:
        st = db.get_job(jid)
        if st is None:
            continue
        c = db.get_company(st.job.company_id)
        out.append({"ref": job_ref(jid), "company": c.name if c else st.job.company_id, "title": st.job.title,
                    "needs_reopen": needs_reopen("ready_to_review", worker, jid)})
    return out


def week_panel(db: Database, d: dict, now: datetime | None = None) -> dict:
    """Everything the Board's 'This week' section shows, from real data: new roles per day (first-seen dates of the
    counted roles), the 5-week grid with the days an application was sent, the stage counts after you apply, the
    follow-ups due and how many roles were filtered out today."""
    now = now or datetime.now(timezone.utc)
    today = now.astimezone().date()
    per_day = stats.first_seen_counts(d["roles"])
    apps = db.list_applications()
    return {"today": today.isoformat(), "compare": stats.week_compare(per_day, today),
            "grid": stats.heat_grid(per_day, stats.applied_days(db), today), "after": stats.after_apply_counts(apps),
            "followups": stats.followups_due(apps, today), "filtered": stats.filtered_out_today(db, now)}
