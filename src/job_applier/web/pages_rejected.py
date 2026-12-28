"""The Rejected page: roles the rules turned away, in plain-word groups, with one tap to Rescue.

Reads with the CURRENT rules (pipeline.rescue.rejected_groups). Rescue is the only write, and Undo takes it back.
Only the title judgments can be rescued (see pipeline.rescue.RESCUABLE_CODES); roles rejected for years, location or
age are counted in one line and never listed, because there is nothing to do with them."""

from __future__ import annotations

import logging
import threading
from datetime import datetime, timedelta, timezone
from html import escape

from .. import dashboard
from ..db import Database
from ..models import Stage
from ..pipeline import criteria_edit
from ..pipeline import rescue as rs
from ..pipeline.filter import evaluate
from ..pipeline.ingest import refilter_detail
from . import board, pages_board, views

log = logging.getLogger(__name__)
PER_GROUP = 20
WINDOWS = (("today", "Today"), ("week", "7 days"))
# Plain words for each rescuable reason, and what the "matched" phrase means for it.
PLAIN = {
    "TITLE_NOT_INCLUDED": ("Title doesn't look like software", "None of your include words are in the title."),
    "TITLE_EXCLUDED": ("Title has a word you excluded", ""),
    "NOT_TECHNICAL": ("Looks like a non-technical job", ""),
}
_ACTIVE_PICK = ("selected", "tailoring", "filling", "needs_you", "interrupted", "ready_to_review", "submitted")


def window_start(window: str, now: datetime | None = None) -> datetime:
    now = (now or datetime.now(timezone.utc)).astimezone()
    if window == "week":
        return (now - timedelta(days=7)).astimezone(timezone.utc)
    return now.replace(hour=0, minute=0, second=0, microsecond=0).astimezone(timezone.utc)


def undo_rescue(db: Database, job_id: str, criteria, *, now: datetime | None = None) -> tuple[bool, str]:
    """Take a rescue back: drop the rescue row and judge the job again with the current rules. Refused when the job
    has been picked or has moved on, so Undo never pulls work out from under the owner."""
    now = now or datetime.now(timezone.utc)
    st = db.get_job(job_id)
    if st is None or not rs.is_rescued(db, job_id):
        return False, "That role is not rescued."
    sel = db.get_selection(job_id)
    if sel and sel["status"] in _ACTIVE_PICK:
        return False, "You already picked this role. Unpick it from the Board first."
    if st.stage not in (Stage.PASSED_FILTER, Stage.SCORED, Stage.PROVISIONAL):
        return False, "That role has moved on, so it cannot be put back."
    db.remove_rescue(job_id)
    stage, reason = evaluate(st.job, criteria, now=now)
    db.set_stage(job_id, stage, filter_reason=reason)
    return True, "Put back where it was."


def _row(r: rs.RejectedRole, ref: str) -> str:
    url = dashboard.safe_url(r.url) if r.url else ""
    title = (f'<a href="{escape(url)}" target="_blank" rel="noopener noreferrer">{escape(r.title)}</a>' if url else escape(r.title))
    where = " · ".join(x for x in (r.company, r.location) if x)
    why = f'<span class="rj-why">Matched <q>{escape(r.phrase)}</q></span>' if r.phrase else ""
    return (f'<li class="rj-row" data-ref="{escape(ref)}"><div class="rj-main"><b class="rj-title">{title}</b>'
            f'<span class="sub">{escape(where)}</span>{why}</div>'
            f'<div class="rj-act"><button type="button" class="rj-btn" data-rescue>Rescue</button>'
            '<span class="rj-done" hidden>Moved to Board · <button type="button" class="rj-undo" data-undo>Undo</button></span>'
            '<span class="rj-err" role="status"></span></div></li>')


def _group(g: rs.RejectedGroup, window: str, open_: bool, show_all: bool) -> str:
    name, note = PLAIN.get(g.code, (g.label, ""))
    roles = g.roles if show_all else g.roles[:PER_GROUP]
    top = ", ".join(f"“{escape(p)}” × {n}" for p, n in g.phrases[:4])
    sub = f'<p class="sub rj-sub">Most often: {top}</p>' if top else (f'<p class="sub rj-sub">{escape(note)}</p>' if note else "")
    more = ""
    if g.count > len(roles):
        more = f'<p class="rj-more"><a href="/discover?view=filtered&window={window}&all={escape(g.code)}">Show all {g.count}</a></p>'
    return (f'<details class="rj-group"{" open" if open_ else ""}><summary><b>{escape(name)}</b><span class="rj-n">{g.count}</span></summary>'
            f'{sub}<ul class="rj-list">{"".join(_row(r, board.job_ref(r.job_id)) for r in roles)}</ul>{more}</details>')


def default_count(db: Database, criteria, now: datetime | None = None) -> int:
    """The number the page shows by default (today's roles turned away for their title): the switch on Discover uses it."""
    since = window_start("today", now)
    sig = None
    if now is None:  # cache only for the live clock: same data, same day -> same number (rejected_groups is ~0.7 s)
        from . import board
        sig = board._db_signature(db)
        hit = _COUNT_MEMO.get(str(getattr(db, "path", "")))
        if sig is not None and hit and hit[0] == (sig, since, repr(criteria)):
            return hit[1]
    rep = rs.rejected_groups(db, criteria, since=since, now=now)
    n = sum(g.count for g in rep.groups if g.code in rs.RESCUABLE_CODES)
    if sig is not None:
        _COUNT_MEMO[str(getattr(db, "path", ""))] = ((sig, since, repr(criteria)), n)
    return n


_COUNT_MEMO: dict = {}


def page(db: Database, criteria, query: dict, *, csrf: str, counts: dict | None = None, now: datetime | None = None) -> str:
    window = "week" if query.get("window") == "week" else "today"
    show_all = query.get("all", "")
    rep = rs.rejected_groups(db, criteria, since=window_start(window, now), now=now)
    can = [g for g in rep.groups if g.code in rs.RESCUABLE_CODES]
    other = sum(g.count for g in rep.groups if g.code not in rs.RESCUABLE_CODES)
    cur = ' aria-current="page"'
    switch = "".join(f'<a class="chip{" on" if k == window else ""}" href="/discover?view=filtered&window={k}"{cur if k == window else ""}>{t}</a>'
                     for k, t in WINDOWS)
    words = "today" if window == "today" else "in the last 7 days"
    n_can = sum(g.count for g in can)
    if can:
        lead = f'<p class="mut">{n_can} {"role was" if n_can == 1 else "roles were"} turned away {words} for their title. Rescue the ones that look right to you.</p>'
        groups = "".join(_group(g, window, i == 0, show_all == g.code) for i, g in enumerate(can))
    else:
        lead = ""
        groups = (f'<p class="mut empty">Nothing was turned away for its title {words}.'
                  + (' <a href="/discover?view=filtered&window=week">Look at the last 7 days</a>.' if window == "today" else "") + "</p>")
    tail = (f'<p class="mut small">{other} more {"was" if other == 1 else "were"} turned away for years of experience, location or age. '
            "A rescue cannot change those, so they are not listed.</p>") if other else ""
    hint = ""
    try:
        sugg = rs.suggest_rule_changes(db, criteria)[:3]
    except Exception:  # noqa: BLE001 - a hint never breaks the page
        sugg = []
    sugg = [x for x in sugg if x.kind == "add_include" and x.plain and criteria_edit.clean_word(x.term)[0]]
    if sugg:
        items = "".join(
            f'<li class="rj-rule" data-word="{escape(x.term)}"><span class="rj-rule-t">{escape(x.plain)}</span>'
            '<span class="rj-rule-act"><button type="button" class="rj-btn" data-rule-add>Let them through</button>'
            '<span class="rj-done" hidden><span class="rj-rule-msg"></span> <button type="button" class="rj-undo" data-rule-undo>Undo</button></span>'
            '<span class="rj-err" role="status"></span></span></li>' for x in sugg)
        hint = f'<section class="rj-hint" id="rj-rules"><h2>Rules you keep rescuing</h2><ul class="rj-rules">{items}</ul></section>'
    body = (f'<div class="dhead">{pages_board.switch(sum(g.count for g in can) if window == "today" else default_count(db, criteria, now), active="filtered")}</div>'
            f'<h1 class="ph">Filtered out roles</h1><div class="rj-switch" role="group" aria-label="Time window">{switch}</div>'
            f'{lead}<div id="rj" data-csrf="1">{groups}</div>{tail}{hint}')
    return views.layout("Filtered out roles", body, csrf=csrf, active="/rejected", counts=counts, scripts=("ui.js", "rejected.js"), styles=("discover.css",))


def rescue_post(db: Database, criteria, ref: str) -> tuple[int, dict]:
    st = board.resolve_ref(db, ref)
    if st is None:
        return 404, {"ok": False, "message": "That role is not there anymore. Reload the page."}
    res = rs.rescue(db, st.job.job_id, criteria=criteria)
    if not res.ok:
        return 409, {"ok": False, "message": res.message}
    return 200, {"ok": True, "message": "Moved to the Board.", "already": res.already}


def undo_post(db: Database, criteria, ref: str) -> tuple[int, dict]:
    st = board.resolve_ref(db, ref)
    if st is None:
        return 404, {"ok": False, "message": "That role is not there anymore. Reload the page."}
    ok, msg = undo_rescue(db, st.job.job_id, criteria)
    return (200 if ok else 409), {"ok": ok, "message": msg}


def _count_new(db: Database, criteria, word: str) -> int:
    """How many rejected open roles with ``word`` in the title now pass the rules (they will be on the Board)."""
    rescued = db.rescued_ids()
    now = datetime.now(timezone.utc)
    n = 0
    for st in db.list_jobs(stages=[Stage.FILTERED_OUT]):
        if word in st.job.title.lower() and st.job.job_id not in rescued and evaluate(st.job, criteria, now=now)[0] == Stage.PASSED_FILTER:
            n += 1
    return n


def _refilter_in_background(open_db, load_criteria) -> threading.Thread:
    def work() -> None:
        db = open_db()
        try:
            refilter_detail(db, load_criteria())
        except Exception:  # noqa: BLE001 - the next daily run re-judges everything anyway
            log.warning("background refilter failed", exc_info=True)
        finally:
            db.close()
    t = threading.Thread(target=work, name="rule-refilter", daemon=True)
    t.start()
    return t


def rule_post(db: Database, criteria_path, word: object, *, undo: bool, open_db, load_criteria,
              refilter=_refilter_in_background) -> tuple[int, dict]:
    """Add ``word`` to (or take it out of) the weak title list, then re-run the rules in the background."""
    change = criteria_edit.remove_weak_word if undo else criteria_edit.add_weak_word
    ok, msg, w = change(criteria_path, word)
    if not ok:
        return 400, {"ok": False, "message": msg}
    if undo:
        refilter(open_db, load_criteria)
        return 200, {"ok": True, "message": "Taken out again.", "word": w}
    try:
        n = _count_new(db, load_criteria(), w)
    except Exception:  # noqa: BLE001
        log.warning("could not count the roles a new rule lets through", exc_info=True)
        n = 0
    refilter(open_db, load_criteria)
    return 200, {"ok": True, "word": w, "count": n,
                 "message": f"Added. {n} {'role is' if n == 1 else 'roles are'} now on your Board."}
