"""SmartRecruiters public posting API adapter (Canada only, with per-job detail enrichment).

Verified live: ``GET /v1/companies/{token}/postings?limit=&offset=&country=ca`` answers ``{totalFound, content}``
and the posting's ``ref`` URL returns the detail document with ``jobAd.sections`` (HTML). ``limit`` is capped at 100.
"""

from __future__ import annotations

import dataclasses
import logging

from ..models import AtsType, Company, Job, Remote
from ..net import HttpClient
from ..textutil import html_to_text, infer_remote
from ._common import as_str, config_value, get_json, iso_date
from .base import FetchError, FetchResult, malformed_partial

log = logging.getLogger(__name__)

PAGE_SIZE = 100
MAX_PAGES = 10  # 1000 Canadian postings; more is reported as a partial list
_API = "https://api.smartrecruiters.com/v1/companies/{token}/postings"


class SmartRecruitersFetcher:
    ats_type = AtsType.SMARTRECRUITERS

    def fetch(self, company: Company, http: HttpClient, *, search_terms: list[str]) -> list[Job]:
        token = config_value(company, "token")
        jobs: dict[str, Job] = {}
        partial = False
        skipped = 0
        for page in range(MAX_PAGES):
            try:
                data = get_json(http, f"{_API.format(token=token)}?limit={PAGE_SIZE}&offset={page * PAGE_SIZE}&country=ca",
                                what=f"smartrecruiters {token}")
            except FetchError:
                if not jobs:
                    raise
                partial = True
                break
            items = data.get("content") if isinstance(data, dict) else None
            if not isinstance(items, list):
                raise FetchError(f"smartrecruiters {token}: unexpected response shape (no 'content' list)")
            for item in items:
                job = _to_job(company, token, item) if isinstance(item, dict) else None
                if not job:
                    skipped += 1
                else:
                    jobs.setdefault(job.source_job_id, job)
            if len(items) < PAGE_SIZE:
                break
        else:
            partial = True
        log.info("smartrecruiters %s: %d jobs%s", token, len(jobs), " (partial)" if partial else "")
        return FetchResult(jobs.values(), partial=partial or malformed_partial(skipped))

    def enrich(self, job: Job, company: Company, http: HttpClient) -> Job:
        token = config_value(company, "token")
        data = get_json(http, f"{_API.format(token=token)}/{_safe_id(job.source_job_id)}", what=f"smartrecruiters {token} detail")
        sections = ((data.get("jobAd") or {}).get("sections") or {}) if isinstance(data, dict) else {}
        parts = [as_str(sections.get(k, {}).get("text")) for k in
                 ("jobDescription", "qualifications", "additionalInformation") if isinstance(sections.get(k), dict)]
        text = html_to_text("\n".join(p for p in parts if p))
        url = as_str(data.get("postingUrl")) if isinstance(data, dict) else ""
        deadline = iso_date(data.get("applicationDeadline") or data.get("postingExpirationDate")
                            or data.get("expirationDate")) if isinstance(data, dict) else ""
        return dataclasses.replace(job, description_text=text or job.description_text,
                                   closes_at=deadline or job.closes_at,
                                   url=url if url.startswith("https://") else job.url,
                                   apply_url=as_str(data.get("applyUrl")) or job.apply_url if isinstance(data, dict) else job.apply_url)


def _safe_id(value: str) -> str:
    if not value.isalnum():
        raise FetchError(f"smartrecruiters: unsafe posting id {value!r}")
    return value


def _to_job(company: Company, token: str, p: dict) -> Job | None:
    ident, title = as_str(p.get("id")), as_str(p.get("name"))
    if not ident or not title or not ident.isalnum():
        return None
    loc = p.get("location") if isinstance(p.get("location"), dict) else {}
    location = as_str(loc.get("fullLocation")) or ", ".join(x for x in (as_str(loc.get("city")), as_str(loc.get("region"))) if x)
    if loc.get("remote") is True:
        remote = Remote.REMOTE
    elif loc.get("hybrid") is True:
        remote = Remote.HYBRID
    else:
        remote = infer_remote(location, title)
    dept = p.get("department") if isinstance(p.get("department"), dict) else {}
    emp = p.get("typeOfEmployment") if isinstance(p.get("typeOfEmployment"), dict) else {}
    url = f"https://jobs.smartrecruiters.com/{token}/{ident}"
    return Job(
        job_id=Job.make_id(company.company_id, AtsType.SMARTRECRUITERS.value, ident),
        company_id=company.company_id,
        source=AtsType.SMARTRECRUITERS.value,
        source_job_id=ident,
        title=title,
        location=location,
        remote=remote,
        url=url,
        apply_url=url,
        posted_at=as_str(p.get("releasedDate")),
        department=as_str(dept.get("label")),
        employment_type=as_str(emp.get("label")),
    )
