"""Which jobs get tailored and queued, in what order, and how fast (no LLM, no network).

With ``[scoring] gate = false`` the AI score no longer decides eligibility: a job that passed the rule filter
(and has a description) is tailored. The rules (title include list, seniority gate, years rule) stay in front
of everything: ``rule_block`` is asked again here, whatever tier the database holds.

Pace: ``[pace] max_tailored_per_day`` caps new tailoring per local day; ``max_queued_unreviewed`` pauses new
tailoring while that many ready_to_review / needs_human items wait for the owner. A job that already has a
packet or a queue row is never tailored again.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import date, datetime
from pathlib import Path

from ..config import Settings
from ..db import Database
from ..models import Criteria, JobState, QueueStatus, Stage

log = logging.getLogger(__name__)

ELIGIBLE_STAGES = [Stage.PASSED_FILTER, Stage.SCORED, Stage.SHORTLISTED]
_PRIORITY_RANK = {"A": 0, "B": 1, "C": 2, "P1": 0, "P2": 1, "P3": 2}
READY, TAILORED, QUEUED = "ready to tailor", "tailored", "queued"


def has_packet(state: JobState) -> bool:
    return bool(state.packet_path) and Path(state.packet_path).is_file()


def label_of(db: Database, state: JobState) -> str:
    """'queued' (apply-queue row or application), 'tailored' (packet on disk) or 'ready to tailor'."""
    jid = state.job.job_id
    if db.get_queue(jid) is not None or db.get_application(jid) is not None:
        return QUEUED
    return TAILORED if has_packet(state) else READY


def order_key(state: JobState, priority: str = ""):
    """Scored jobs first (higher match first), unscored after; then newest posted/first_seen day,
    then company priority (A before B before C), then the exact first_seen time (newest first)."""
    scored = state.match_pct is not None
    day = (state.job.posted_at or state.first_seen or "")[:10]
    return (0 if scored else 1, -(state.match_pct or 0.0), _neg(day), _PRIORITY_RANK.get(priority.upper(), 3),
            _neg(state.first_seen or ""))


def _neg(text: str) -> tuple:
    return tuple(-ord(c) for c in text)


def _priority_of(db: Database, cache: dict[str, str], company_id: str) -> str:
    if company_id not in cache:
        c = db.get_company(company_id)
        cache[company_id] = (c.priority if c else "") or ""
    return cache[company_id]


def eligible(db: Database, criteria: Criteria | None = None, *, log_skips: bool = True) -> list[JobState]:
    """Open jobs that passed the filter, have a description and are not blocked by the rules, in order.
    Includes ones already tailored or queued (see ``label_of``); the score is never a condition."""
    prio: dict[str, str] = {}
    out = []
    rescued = db.rescued_ids()  # the owner rescued these from a title rejection: only the non-title rules apply
    for s in db.list_jobs(stages=ELIGIBLE_STAGES):
        if not s.job.description_text.strip():
            if log_skips:
                log.info("not tailored (no description after enrichment): %s", s.job.job_id)
            continue
        if criteria is not None:
            from .filter import _first_match, rule_block

            is_resc = s.job.job_id in rescued
            if not is_resc and criteria.title_include and _first_match(s.job.title, criteria.title_include) is None:
                continue  # the technical-title include list stays mandatory
            if rule_block(s.job, criteria, rescued=is_resc):
                continue
        out.append(s)
    out.sort(key=lambda s: order_key(s, _priority_of(db, prio, s.job.company_id)))
    return out


def tailored_today(db: Database, today: date | None = None) -> int:
    """Jobs whose packet file was written today (local date)."""
    today = today or date.today()
    n = 0
    for row in db.conn.execute("SELECT packet_path FROM jobs WHERE packet_path != ''"):
        try:
            if datetime.fromtimestamp(Path(row["packet_path"]).stat().st_mtime).date() == today:
                n += 1
        except OSError:
            continue
    return n


def waiting_for_owner(db: Database) -> int:
    return len(db.list_queue([QueueStatus.READY_TO_REVIEW, QueueStatus.NEEDS_HUMAN]))


@dataclass
class Pace:
    tailored_today: int
    waiting: int
    remaining_today: int
    paused: bool
    cap: int
    max_waiting: int

    def line(self) -> str:
        if self.paused:
            return f"paused: {self.waiting} waiting for you"
        return f"tailored today: {self.tailored_today} of {self.cap}"


def pace(db: Database, settings: Settings, today: date | None = None) -> Pace:
    p = settings.pace
    done, waiting = tailored_today(db, today), waiting_for_owner(db)
    paused = p.max_queued_unreviewed > 0 and waiting >= p.max_queued_unreviewed
    remaining = 0 if paused else max(0, p.max_tailored_per_day - done) if p.max_tailored_per_day > 0 else 10**9
    return Pace(done, waiting, remaining, paused, p.max_tailored_per_day, p.max_queued_unreviewed)


@dataclass
class Selection:
    jobs: list[JobState] = field(default_factory=list)
    pace: Pace | None = None
    capped: int = 0  # new jobs left for later because of the daily cap or the pause
    refused: list[tuple[str, str]] = field(default_factory=list)  # (job_id, why) picked jobs that no longer qualify


def is_selected_mode(settings: Settings) -> bool:
    return getattr(getattr(settings, "pace", None), "mode", "auto") == "selected"


_DONE_QUEUE = ("ready_to_review", "submitted", "held", "skipped")


def maybe_confirm_message(state: JobState) -> str:
    """The question shown before a Maybe role is queued (the rules could not judge it yet)."""
    from .filter import maybe_reason
    why = (maybe_reason(state.filter_reason) or "not confirmed yet").lower()
    return f"The rules couldn't confirm this yet ({why}). Tailor and apply anyway?"


def selection_refusal(db: Database, state: JobState | None, criteria: Criteria | None = None,
                      max_years: int = 0, *, forced: bool = False) -> str:
    """Why a picked job cannot be tailored now ('' = fine). The rule filter, the seniority gate and the years
    rule are asked again at pick time and again when the worker starts it. ``forced``: the owner confirmed a
    Maybe (provisional) role; that one refusal is lifted, every other rule still applies."""
    from .filter import _first_match, exceeds, required_years_info, rule_block
    from .rescue import is_rescued

    if state is None or not state.is_open:
        return "the posting is closed or gone"
    if state.stage == Stage.PROVISIONAL and not forced:
        return maybe_confirm_message(state)
    if state.stage not in ELIGIBLE_STAGES and not (forced and state.stage == Stage.PROVISIONAL):
        return f"it no longer passes the filter (stage {state.stage.value})"
    job = state.job
    if not job.description_text.strip():
        if job.source == "manual_link":
            return "Couldn't read the posting, so there is nothing to tailor from"
        return "no job description yet, so the rules cannot be checked"
    manual = job.source == "manual_link"  # the owner added this link by hand: the rules only advise, they never block it
    if criteria is not None and not manual:
        # A rescued job skips the title gate and the technical rule only; years, student-only and the rest still apply.
        rescued = is_rescued(db, job.job_id)
        if not rescued and criteria.title_include and _first_match(job.title, criteria.title_include) is None:
            return "the title has none of the include terms"
        if block := rule_block(job, criteria, rescued=rescued):
            return f"blocked by the rules: {block}"
    if not manual and exceeds(*required_years_info(job.description_text)[:2], max_years):
        return "it wants more years of experience than your limit"
    q = db.get_queue(job.job_id)
    if db.get_application(job.job_id) is not None:
        return "already tracked as applied"
    if q is not None and q["status"] in _DONE_QUEUE:
        return f"already in the apply queue ({q['status']})"
    return ""


def _select_picked(db: Database, settings: Settings, *, limit: int, criteria: Criteria | None,
                   max_years: int) -> Selection:
    """mode = selected: only the picks the worker has not started, oldest pick first. The daily cap does not
    apply (you chose them); the rules do, and a pick that fails them is marked failed with the reason."""
    sel = Selection(pace=pace(db, settings))
    for row in db.list_selections(["selected"]):
        state = db.get_job(row["job_id"])
        why = selection_refusal(db, state, criteria, max_years, forced=bool(row["forced_reason"]))
        if why:
            db.set_selection(row["job_id"], "failed", f"refused: {why}")
            sel.refused.append((row["job_id"], why))
            continue
        sel.jobs.append(state)
        if limit and len(sel.jobs) >= limit:
            break
    return sel


def select(db: Database, settings: Settings, *, limit: int, criteria: Criteria | None = None,
           max_years: int = 0, today: date | None = None) -> Selection:
    """Jobs to process now: tailored-but-unqueued ones first-come (their packet is reused, not rebuilt),
    new ones while the daily cap and the backlog pause allow. Queued jobs are never returned.
    With ``[pace] mode = "selected"`` only the jobs picked in the web app are returned."""
    from .filter import exceeds, required_years_info

    if is_selected_mode(settings):
        return _select_picked(db, settings, limit=limit, criteria=criteria, max_years=max_years)
    pc = pace(db, settings, today)
    sel = Selection(pace=pc)
    budget = pc.remaining_today
    hidden = db.hidden_ids()
    for s in eligible(db, criteria):
        if s.job.job_id in hidden:
            continue  # the owner hid it: never picked up on its own
        lab = label_of(db, s)
        if lab == QUEUED:
            continue
        if exceeds(*required_years_info(s.job.description_text)[:2], max_years):
            continue
        if lab == READY:
            if budget <= 0:
                sel.capped += 1
                continue
            budget -= 1
        sel.jobs.append(s)
        if limit and len(sel.jobs) >= limit:
            break
    return sel


def counts(db: Database, settings: Settings, criteria: Criteria | None = None, today: date | None = None) -> dict:
    """The numbers the digest and dashboard show when the score does not gate (no model, no network)."""
    pc = pace(db, settings, today)
    jobs = eligible(db, criteria, log_skips=False)
    return {"passed_rules": len(jobs), "ready_to_tailor": sum(1 for s in jobs if label_of(db, s) == READY),
            "tailored_today": pc.tailored_today, "waiting": pc.waiting, "paused": pc.paused,
            "cap": pc.cap, "max_waiting": pc.max_waiting}


def summary_text(c: dict) -> str:
    """'40 passed rules, 12 tailored today, 30 waiting for you' or '... paused: 120 waiting for you'."""
    parts = [f"{c['passed_rules']} passed rules", f"{c['tailored_today']} tailored today"]
    parts.append(f"paused: {c['waiting']} waiting for you" if c["paused"] else f"{c['waiting']} waiting for you")
    return ", ".join(parts)
