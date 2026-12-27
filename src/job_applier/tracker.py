"""Application tracker: record applications, update status, list follow-ups.

Thin layer over the DB. The user (not the LLM) triggers every transition here.
"""

from __future__ import annotations

import logging
from dataclasses import replace
from datetime import date as _date
from datetime import datetime, timedelta, timezone

from .app_events import list_events, record_event
from .db import Database
from .models import AppStatus, Application, Criteria, JobState, Stage

log = logging.getLogger(__name__)

_ACTIVE_STATUSES = (AppStatus.APPLIED, AppStatus.SCREEN, AppStatus.ASSESSMENT, AppStatus.INTERVIEW)


def _parse_date(value: str) -> _date:
    try:
        return _date.fromisoformat(value)
    except ValueError as e:
        raise ValueError(f"invalid date {value!r}; expected YYYY-MM-DD") from e


def mark_applied(
    db: Database,
    job_id: str,
    *,
    date: str | None = None,
    resume_version: str = "",
    notes: str = "",
    followup_days: int = 7,
    source: str = "auto",
) -> Application:
    state = db.get_job(job_id)
    if state is None:
        raise ValueError(f"unknown job: {job_id}")
    applied_on = _parse_date(date) if date else datetime.now(timezone.utc).date()
    follow_up = (applied_on + timedelta(days=followup_days)).isoformat()
    company = db.get_company(state.job.company_id)

    existing = db.get_application(job_id)
    if existing:
        app = replace(
            existing,
            date_applied=applied_on.isoformat(),
            notes=notes or existing.notes,
            resume_version=resume_version or existing.resume_version,
            packet_path=state.packet_path or existing.packet_path,
        )
        if app.status == AppStatus.APPLIED:
            app.next_action_date = follow_up
            app.next_action = app.next_action or "Follow up"
    else:
        app = Application(
            application_id=job_id,
            job_id=job_id,
            company=company.name if company else state.job.company_id,
            role=state.job.title,
            url=state.job.apply_url or state.job.url,
            date_applied=applied_on.isoformat(),
            resume_version=resume_version,
            packet_path=state.packet_path,
            status=AppStatus.APPLIED,
            next_action="Follow up",
            next_action_date=follow_up,
            notes=notes,
        )
    db.upsert_application(app)
    if not existing or not list_events(db, job_id):
        record_event(db, job_id, app.status.value, from_status=existing.status.value if existing else None,
                     source=source, note=notes)
    db.set_stage(job_id, Stage.APPLIED, filter_reason=state.filter_reason)
    return app


def update_status(
    db: Database,
    application_id: str,
    status: AppStatus,
    *,
    next_action: str | None = None,
    next_action_date: str | None = None,
    notes: str | None = None,
    source: str = "manual",
) -> Application:
    app = db.get_application(application_id)
    if app is None:
        raise ValueError(f"unknown application: {application_id}")
    before = app.status
    if next_action_date:
        _parse_date(next_action_date)
    app = replace(
        app,
        status=status,
        next_action=app.next_action if next_action is None else next_action,
        next_action_date=app.next_action_date if next_action_date is None else next_action_date,
        notes=app.notes if notes is None else notes,
    )
    db.upsert_application(app)
    if status != before:
        record_event(db, application_id, status.value, from_status=before.value, source=source)
    return app


def due_followups(db: Database, today: str) -> list[Application]:
    due = [
        a for a in db.list_applications()
        if a.status in _ACTIVE_STATUSES and a.next_action_date and a.next_action_date <= today
    ]
    return sorted(due, key=lambda a: (a.next_action_date, a.application_id))


def _move(db: Database, job_id: str, stage: Stage) -> JobState:
    state = db.get_job(job_id)
    if state is None:
        raise ValueError(f"unknown job: {job_id}")
    if state.stage == Stage.APPLIED:
        raise ValueError(f"job {job_id} is already applied; refusing to move it back to {stage.value}")
    db.set_stage(job_id, stage, filter_reason=state.filter_reason)
    return db.get_job(job_id)  # type: ignore[return-value]


FORCED_PREFIX = "forced:"  # filter_reason kept by a job shortlisted with force; refilter leaves it alone


def shortlist(db: Database, job_id: str, *, criteria: Criteria | None = None, force: bool = False) -> JobState:
    """Shortlist a job. With ``criteria`` (every production caller passes them) a job the title/years rule
    excludes is refused, unless ``force`` is set, which keeps it and logs a warning."""
    from .pipeline.filter import rule_block

    state = db.get_job(job_id)
    if state is None:
        raise ValueError(f"unknown job: {job_id}")
    block = rule_block(state.job, criteria, rescued=job_id in db.rescued_ids()) if criteria is not None else ""
    if block and not force:
        raise ValueError(f"job {job_id} not shortlisted: {block} (use --force to override)")
    if block:
        log.warning("FORCED shortlist of %s against the rules: %s", job_id, block)
        if state.stage == Stage.APPLIED:
            raise ValueError(f"job {job_id} is already applied; refusing to move it back to shortlisted")
        db.set_stage(job_id, Stage.SHORTLISTED, filter_reason=f"{FORCED_PREFIX} {block}")
        return db.get_job(job_id)  # type: ignore[return-value]
    return _move(db, job_id, Stage.SHORTLISTED)


def skip(db: Database, job_id: str) -> JobState:
    return _move(db, job_id, Stage.SKIPPED)
