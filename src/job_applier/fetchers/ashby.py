"""Ashby public job-board API adapter.

Remote status: ``workplaceType`` is the reliable field. ``isRemote`` is NOT
(observed live: it is true for Hybrid postings too), so it is only a fallback
when ``workplaceType`` is missing.
"""

from __future__ import annotations

import logging

from ..models import AtsType, Company, Job, Remote
from ..net import HttpClient
from ..textutil import html_to_text, infer_remote
from ._common import as_str, config_value, get_json
from .base import FetchError, FetchResult, malformed_partial

log = logging.getLogger(__name__)

API = "https://api.ashbyhq.com/posting-api/job-board/{token}"
_WORKPLACE = {"remote": Remote.REMOTE, "hybrid": Remote.HYBRID, "onsite": Remote.ONSITE}


class AshbyFetcher:
    ats_type = AtsType.ASHBY

    def fetch(self, company: Company, http: HttpClient, *, search_terms: list[str]) -> list[Job]:
        token = config_value(company, "token")
        data = get_json(http, API.format(token=token), what=f"ashby {token}")
        raw = data.get("jobs") if isinstance(data, dict) else None
        if not isinstance(raw, list):
            raise FetchError(f"ashby {token}: unexpected response shape (no 'jobs' list)")
        listed = [r for r in raw if not (isinstance(r, dict) and r.get("isListed") is False)]
        jobs = [j for r in listed if isinstance(r, dict) and (j := _to_job(company, r))]
        skipped = len(listed) - len(jobs)
        log.info("ashby %s: %d listed jobs", token, len(jobs))
        return FetchResult(jobs, partial=malformed_partial(skipped), note=f"{skipped} malformed records skipped" if skipped else "")


def _to_job(company: Company, r: dict) -> Job | None:
    source_id, title = as_str(r.get("id")), as_str(r.get("title"))
    if not source_id or not title:
        log.warning("ashby %s: skipping posting without id/title", company.company_id)
        return None
    location = _location(r)
    job_url = as_str(r.get("jobUrl"))
    return Job(
        job_id=Job.make_id(company.company_id, AtsType.ASHBY.value, source_id),
        company_id=company.company_id,
        source=AtsType.ASHBY.value,
        source_job_id=source_id,
        title=title,
        location=location,
        remote=_remote(r, location, title),
        url=job_url,
        apply_url=as_str(r.get("applyUrl")) or job_url,
        posted_at=as_str(r.get("publishedAt")),
        description_text=as_str(r.get("descriptionPlain")) or html_to_text(as_str(r.get("descriptionHtml"))),
        department=as_str(r.get("department")) or as_str(r.get("team")),
        employment_type=as_str(r.get("employmentType")),
    )


def _remote(r: dict, location: str, title: str) -> Remote:
    by_flag = _WORKPLACE.get(as_str(r.get("workplaceType")).lower())
    if by_flag:
        return by_flag
    if r.get("isRemote") is True:
        return Remote.REMOTE
    return infer_remote(location, title)


def _location(r: dict) -> str:
    names = [as_str(r.get("location"))]
    for sec in r.get("secondaryLocations") or []:
        if isinstance(sec, dict):
            names.append(as_str(sec.get("location")))
    return "; ".join(dict.fromkeys(n for n in names if n))
