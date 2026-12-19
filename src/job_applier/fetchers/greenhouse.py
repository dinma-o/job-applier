"""Greenhouse job-board API adapter (public, no key needed).

One request returns every posting with its full description
(``?content=true``), so no enrichment step is needed.
``absolute_url`` often points at the company's own site (e.g.
stripe.com/jobs/search?gh_jid=...), which is also where one applies.
"""

from __future__ import annotations

import logging

from ..models import AtsType, Company, Job
from ..net import HttpClient
from ..textutil import html_to_text, infer_remote
from ._common import as_str, config_value, get_json, iso_date
from .base import FetchError, FetchResult, malformed_partial

log = logging.getLogger(__name__)

API = "https://boards-api.greenhouse.io/v1/boards/{token}/jobs?content=true"


class GreenhouseFetcher:
    ats_type = AtsType.GREENHOUSE

    def fetch(self, company: Company, http: HttpClient, *, search_terms: list[str]) -> list[Job]:
        token = config_value(company, "token")
        data = get_json(http, API.format(token=token), what=f"greenhouse {token}")
        raw = data.get("jobs") if isinstance(data, dict) else None
        if not isinstance(raw, list):
            raise FetchError(f"greenhouse {token}: unexpected response shape (no 'jobs' list)")
        jobs = [j for r in raw if isinstance(r, dict) and (j := _to_job(company, r))]
        skipped = len(raw) - len(jobs)
        log.info("greenhouse %s: %d jobs", token, len(jobs))
        return FetchResult(jobs, partial=malformed_partial(skipped), note=f"{skipped} malformed records skipped" if skipped else "")


def _deadline(r: dict) -> str:
    """A closing date from the posting's custom metadata (a field named like 'deadline' / 'closing date'), else ''."""
    meta = r.get("metadata")
    for m in meta if isinstance(meta, list) else []:
        if isinstance(m, dict) and any(w in as_str(m.get("name")).lower() for w in ("deadline", "closing", "close date")):
            if d := iso_date(m.get("value")):
                return d
    return ""


def _to_job(company: Company, r: dict) -> Job | None:
    source_id, title = as_str(r.get("id")), as_str(r.get("title"))
    if not source_id or not title:
        log.warning("greenhouse %s: skipping posting without id/title", company.company_id)
        return None
    loc = r.get("location")
    location = as_str(loc.get("name")) if isinstance(loc, dict) else ""
    departments = r.get("departments") if isinstance(r.get("departments"), list) else []
    dept = next((as_str(d.get("name")) for d in departments if isinstance(d, dict) and d.get("name")), "")
    url = as_str(r.get("absolute_url"))
    return Job(
        job_id=Job.make_id(company.company_id, AtsType.GREENHOUSE.value, source_id),
        company_id=company.company_id,
        source=AtsType.GREENHOUSE.value,
        source_job_id=source_id,
        title=title,
        location=location,
        remote=infer_remote(location, title),
        url=url,
        apply_url=url,
        posted_at=as_str(r.get("first_published")) or as_str(r.get("updated_at")),
        description_text=html_to_text(as_str(r.get("content"))),
        department=dept,
        closes_at=_deadline(r),
    )
