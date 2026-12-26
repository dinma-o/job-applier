"""Recover real locations for stored open jobs whose location is empty or a placeholder ("2 Locations").

``Stage.PROVISIONAL`` hides such jobs, and many are real Canadian postings. This module re-reads each posting's
own page (Workday detail endpoint first; browser/JSON-LD jobs through the posting page), writes a real location
through ``db.upsert_seen_jobs`` (so the merge rules apply: a real location replaces a placeholder, an empty or
placeholder one never replaces a real one), then re-judges the stage with the existing rule filter.

Bounded and polite: ``limit`` jobs per run (default 300), Workday through its host pacer (Retry-After, adaptive
delay), a pause between page fetches for the browser kinds and a cap on those. A dry run makes no calls and
writes nothing. Nothing is guessed: a page that states no location leaves the job as it was.
"""

from __future__ import annotations

import dataclasses
import logging
import time
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timezone

from ..fetchers._common import RateLimitedError
from ..fetchers.base import FetchError
from ..fetchers.browser import BrowserFallbackFetcher, EnrichRejected
from ..fetchers.workday import WorkdayFetcher, detail_location
from ..models import AtsType, Criteria, Job, JobState, Remote, Stage
from ..textutil import infer_remote
from .filter import evaluate, is_placeholder_location, reason_code, relaxed_criteria

log = logging.getLogger(__name__)

SOURCES = ("workday", "jsonld", "browser")  # processing order: Workday detail is cheap and paced, so it goes first
DEFAULT_LIMIT = 300
BROWSER_CAP = 60  # page loads (possibly rendered) per run for browser + jsonld jobs
BROWSER_PAUSE_SECONDS = 2.0
_REJUDGED = (Stage.NEW, Stage.PASSED_FILTER, Stage.PROVISIONAL)  # stages the filter owns; later ones keep theirs


def needs_location(location: str) -> bool:
    return not (location or "").strip() or is_placeholder_location(location)


@dataclass
class RelocateReport:
    dry_run: bool = False
    candidates: Counter = field(default_factory=Counter)  # per source: open jobs with no usable location
    selected: Counter = field(default_factory=Counter)  # per source: what this run would / did try
    updated: int = 0  # a real location was stored
    unchanged: int = 0  # the page gave no (new) location
    failed: int = 0
    rate_limited: int = 0
    skipped: int = 0  # not tried: cap reached, company missing, host cooling down, list-page URL
    stages: Counter = field(default_factory=Counter)  # re-judged outcome: passed_filter / provisional / filtered_out
    codes: Counter = field(default_factory=Counter)  # filter codes of the jobs now filtered out
    kept_stage: int = 0  # located jobs past the filter (scored, shortlisted ...): location stored, stage untouched
    notes: list[str] = field(default_factory=list)


def candidates(db, *, source: str | None = None) -> list[JobState]:
    """Open jobs with an empty/placeholder location, Workday first. Rule-filtered jobs are not worth a fetch."""
    wanted = (source,) if source else SOURCES
    found = [s for s in db.list_jobs(open_only=True)
             if s.job.source in wanted and s.stage != Stage.FILTERED_OUT and needs_location(s.job.location)]
    return sorted(found, key=lambda s: (SOURCES.index(s.job.source), s.job.company_id, s.job.job_id))


def relocate(db, criteria: Criteria, http, *, limit: int = DEFAULT_LIMIT, source: str | None = None,
             dry_run: bool = False, now: datetime | None = None, workday: WorkdayFetcher | None = None,
             browser: BrowserFallbackFetcher | None = None, browser_cap: int = BROWSER_CAP,
             sleep=time.sleep) -> RelocateReport:
    """See the module docstring. ``http`` may be None for a dry run."""
    now = now or datetime.now(timezone.utc)
    rep = RelocateReport(dry_run=dry_run)
    found = candidates(db, source=source)
    for s in found:
        rep.candidates[s.job.source] += 1
    chosen = found[:max(0, limit)]
    for s in chosen:
        rep.selected[s.job.source] += 1
    rep.skipped = len(found) - len(chosen)  # beyond --limit
    if dry_run:
        return rep

    workday = workday or WorkdayFetcher()
    browser = browser or BrowserFallbackFetcher()
    cooling: set[str] = set()  # companies whose Workday host answered 429 this run
    browser_tries = 0
    for state in chosen:
        job = state.job
        company = db.get_company(job.company_id)
        if company is None:
            rep.skipped += 1
            continue
        try:
            if job.source == "workday":
                if company.company_id in cooling or company.ats_type != AtsType.WORKDAY:
                    rep.skipped += 1
                    continue
                location = detail_location(workday.detail_info(job, company, http))
            else:
                if browser_tries >= browser_cap:
                    rep.skipped += 1
                    continue
                if browser_tries:
                    sleep(BROWSER_PAUSE_SECONDS)
                browser_tries += 1
                location = browser.detail_location(job, company, http)
        except RateLimitedError as e:
            log.warning("relocate %s: %s", job.job_id, e)
            rep.rate_limited += 1
            cooling.add(company.company_id)
            continue
        except EnrichRejected as e:
            log.info("relocate %s: %s", job.job_id, e)
            rep.skipped += 1
            if e.reason == "rate_limited":
                rep.rate_limited += 1
            continue
        except FetchError as e:
            log.warning("relocate %s: %s", job.job_id, e)
            rep.failed += 1
            continue
        except Exception as e:  # a bad page must not stop the batch
            log.warning("relocate %s: unexpected %s: %s", job.job_id, type(e).__name__, e)
            rep.failed += 1
            continue
        if needs_location(location) or location.strip() == job.location.strip():
            rep.unchanged += 1
            continue
        _apply(db, criteria, state, location.strip(), now, rep)
    return rep


def _apply(db, criteria: Criteria, state: JobState, location: str, now: datetime, rep: RelocateReport) -> None:
    job = state.job
    remote = infer_remote(location, job.title)
    updated: Job = dataclasses.replace(job, location=location, remote=remote if remote != Remote.UNKNOWN else job.remote)
    # upsert's merge rules do the writing; last_seen is passed through so a re-read does not look like a sighting
    db.upsert_seen_jobs([updated], now=state.last_seen or now.replace(microsecond=0).isoformat())
    rep.updated += 1
    if state.stage not in _REJUDGED:
        rep.kept_stage += 1  # the next fetch's refilter pass (needs_refilter) handles scored / shortlisted jobs
        return
    if job.job_id in db.rescued_ids():  # the owner rescued it from a title rejection: location and the rest still apply
        criteria = relaxed_criteria(criteria)
    stage, reason = evaluate(updated, criteria, now=now)
    db.set_stage(job.job_id, stage, filter_reason=reason)
    rep.stages[stage.value] += 1
    if stage == Stage.FILTERED_OUT:
        rep.codes[reason_code(reason, criteria) or "OTHER"] += 1


def format_report(rep: RelocateReport) -> list[str]:
    head = "Would try" if rep.dry_run else "Tried"
    lines = [f"Open jobs with no usable location: {sum(rep.candidates.values())}"
             + "".join(f"  {k}={v}" for k, v in sorted(rep.candidates.items()))]
    lines.append(f"{head} this run: {sum(rep.selected.values())}"
                 + "".join(f"  {k}={v}" for k, v in sorted(rep.selected.items())))
    if rep.dry_run:
        lines.append("Dry run: no requests were made and nothing was written.")
        return lines
    lines.append(f"Location found and stored: {rep.updated}; page gave none: {rep.unchanged}; failed: {rep.failed}; "
                 f"rate limited: {rep.rate_limited}; not tried: {rep.skipped}")
    if rep.stages or rep.kept_stage:
        lines.append("Re-judged: " + ", ".join(f"{k} {v}" for k, v in sorted(rep.stages.items()))
                     + (f"; {rep.kept_stage} past the filter (stage kept)" if rep.kept_stage else ""))
    for code, n in sorted(rep.codes.items()):
        lines.append(f"  filtered out {code}: {n}")
    return lines
