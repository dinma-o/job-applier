"""Per-posting liveness check: ask the ATS whether each open job still exists.

The listing-based ``mark_missing`` only closes a job after it is absent from
several successful fetches. This asks the posting's own endpoint instead, so a
job that has closed is caught in one run. Only a definite 404/410 closes a job;
timeouts, 5xx, rate limits and unknown ATSs leave it open ("unknown").
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass, field
from urllib.parse import urlsplit

from ..boards.overrides import apply_override_for
from ..db import Database, now_iso
from ..fetchers._common import TOKEN_RE
from ..models import AtsType, Company, JobState, Stage
from ..net import HttpClient, HttpError

log = logging.getLogger(__name__)

CHECK_STAGES = [Stage.PASSED_FILTER, Stage.SCORED, Stage.SHORTLISTED]
_GONE = (404, 410)
# If at least this many of a company's checked jobs ALL 404, the
# config or API probably changed rather than every job closing: close nothing.
_SUSPECT_MIN = 5


@dataclass
class LivenessReport:
    checked: int = 0
    closed: list[str] = field(default_factory=list)
    unknown: int = 0
    suspect: list[str] = field(default_factory=list)  # company ids whose 404s were not trusted
    skipped_inactive: int = 0  # companies switched off (active = 0): their postings are not asked about
    out_of_time: bool = False  # stopped at the time budget; the companies not reached are asked again next time

    def summary_lines(self) -> list[str]:
        lines = [f"Liveness: checked {self.checked}, closed {len(self.closed)}, could not tell {self.unknown}"]
        lines += [f"  not trusted (mass 404): {c}" for c in self.suspect]
        return lines


def _status(http: HttpClient, url: str) -> int | None:
    try:
        return http.get(url, max_bytes=200_000).status
    except HttpError as e:
        log.debug("liveness %s: %s", url, e)
        return None


def _url(state: JobState, company: Company | None) -> str | None:
    job = state.job
    cfg = company.ats_config if company else {}
    sid = job.source_job_id
    token = str(cfg.get("token", ""))
    if job.source == AtsType.GREENHOUSE.value and TOKEN_RE.fullmatch(token) and sid.isdigit():
        return f"https://boards-api.greenhouse.io/v1/boards/{token}/jobs/{sid}"
    if job.source == AtsType.LEVER.value and TOKEN_RE.fullmatch(token) and TOKEN_RE.fullmatch(sid):
        host = "api.eu.lever.co" if str(cfg.get("region", "")).lower() == "eu" else "api.lever.co"
        return f"https://{host}/v0/postings/{token}/{sid}"
    if job.source == AtsType.SMARTRECRUITERS.value and TOKEN_RE.fullmatch(token) and sid.isalnum():
        return f"https://api.smartrecruiters.com/v1/companies/{token}/postings/{sid}"
    if job.source == AtsType.WORKABLE.value and TOKEN_RE.fullmatch(token) and sid.isalnum():
        return f"https://apply.workable.com/api/v2/accounts/{token}/jobs/{sid}"
    if job.source in ("browser", "jsonld") and job.url.startswith(("http://", "https://")):
        # a careers-site posting: its own page. A closed one usually answers 404/410; one that redirects
        # to a search page answers 200 and is simply left open ("could not tell"), never closed by mistake.
        return job.url
    if job.source == AtsType.WORKDAY.value:
        host, tenant, site = (str(cfg.get(k, "")) for k in ("host", "tenant", "site"))
        if not (host and tenant and site) and job.url.endswith(sid):
            # config may be empty: the job URL is https://{host}/{site}{path}, tenant = first host label
            parts = urlsplit(job.url[: -len(sid)])
            host, site = (parts.hostname or ""), parts.path.strip("/")
            tenant = host.split(".")[0]
        if (host.endswith((".myworkdayjobs.com", ".myworkdaysite.com")) and TOKEN_RE.fullmatch(tenant)
                and TOKEN_RE.fullmatch(site) and sid.startswith("/") and ".." not in sid):
            return f"https://{host}/wday/cxs/{tenant}/{site}{sid}"
    return None


def _ashby_open_ids(http: HttpClient, token: str) -> set[str] | None:
    try:
        resp = http.get(f"https://api.ashbyhq.com/posting-api/job-board/{token}")
        if not resp.ok:
            return None
        data = resp.json()
    except (HttpError, ValueError):
        return None
    jobs = data.get("jobs") if isinstance(data, dict) else None
    if not isinstance(jobs, list):
        return None
    return {str(j.get("id")) for j in jobs if isinstance(j, dict) and j.get("isListed") is not False}


def verify_live(db: Database, http: HttpClient, *, company_ids: list[str] | None = None,
                apply: bool = True, skip_ids: set[str] | frozenset[str] | None = None,
                max_seconds: float = 0.0, clock=time.monotonic, wall_clock=time.time) -> LivenessReport:
    report = LivenessReport()
    t0, w0 = clock(), wall_clock()
    by_company: dict[str, list[JobState]] = {}
    for s in db.list_jobs(stages=CHECK_STAGES):  # list_jobs returns open jobs only by default
        if company_ids and s.job.company_id not in company_ids:
            continue
        by_company.setdefault(s.job.company_id, []).append(s)

    for cid, states in by_company.items():
        if max_seconds > 0 and (clock() - t0 > max_seconds or wall_clock() - w0 > max_seconds):
            report.out_of_time = True  # awake time or real time (a sleep in the middle counts): stop, nothing is closed by it
            break
        if skip_ids and cid in skip_ids:
            continue  # manual-only company: no job board to ask
        company = apply_override_for(db, db.get_company(cid))
        if company is not None and not company.active:
            report.skipped_inactive += 1
            continue
        gone: list[str] = []
        checked = 0
        ashby_ids: set[str] | None = None
        ashby_done = False
        for s in states:
            if s.job.source == AtsType.ASHBY.value:
                if not ashby_done:
                    token = str((company.ats_config if company else {}).get("token", ""))
                    ashby_ids = _ashby_open_ids(http, token) if TOKEN_RE.fullmatch(token) else None
                    ashby_done = True
                if ashby_ids is None:
                    report.unknown += 1
                    continue
                checked += 1
                if s.job.source_job_id not in ashby_ids:
                    gone.append(s.job.job_id)
                continue
            url = _url(s, company)
            code = _status(http, url) if url else None
            if code is None or not (code < 300 or code in _GONE):
                report.unknown += 1
                continue
            checked += 1
            if code in _GONE:
                gone.append(s.job.job_id)
        report.checked += checked
        if len(gone) >= _SUSPECT_MIN and len(gone) == checked:
            report.suspect.append(cid)
            continue
        if gone and apply:
            with db.transaction() as tx:
                tx.executemany("UPDATE jobs SET is_open = 0, closed_at = COALESCE(closed_at, ?) WHERE job_id = ?",
                               [(now_iso(), g) for g in gone])
            db.retire_closed(gone)  # a closed posting leaves the owner's Review, Queue and Needs you at once
        report.closed += gone
    return report
