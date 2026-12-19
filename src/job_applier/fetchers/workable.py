"""Workable public job-board API adapter (Canada only, with per-job detail enrichment).

Verified live: ``POST /api/v3/accounts/{token}/jobs`` with ``location: [{"country": "Canada"}]`` answers
``{results, nextPage, total}`` (pages of 10; send ``nextPage`` back as ``token``), and
``GET /api/v2/accounts/{token}/jobs/{shortcode}`` returns the description, requirements and benefits as HTML.
"""

from __future__ import annotations

import dataclasses
import logging
import re

from ..models import AtsType, Company, Job, Remote
from ..net import HttpClient, HttpError
from ..textutil import html_to_text, infer_remote
from ._common import as_str, config_value, get_json
from .base import FetchError, FetchResult, malformed_partial

log = logging.getLogger(__name__)

MAX_PAGES = 40  # 400 Canadian postings; more is reported as a partial list
_LIST = "https://apply.workable.com/api/v3/accounts/{token}/jobs"
_DETAIL = "https://apply.workable.com/api/v2/accounts/{token}/jobs/{code}"
_CODE_RE = re.compile(r"^[A-Za-z0-9]{3,40}$")


class WorkableFetcher:
    ats_type = AtsType.WORKABLE

    def fetch(self, company: Company, http: HttpClient, *, search_terms: list[str]) -> list[Job]:
        token = config_value(company, "token")
        jobs: dict[str, Job] = {}
        partial = False
        skipped = 0
        cursor = None
        for _ in range(MAX_PAGES):
            payload: dict = {"query": "", "location": [{"country": "Canada"}], "department": [], "worktype": [], "remote": []}
            if cursor:
                payload["token"] = cursor
            try:
                resp = http.post_json(_LIST.format(token=token), payload)
                resp.raise_for_status()
                data = resp.json()
            except (HttpError, ValueError) as e:
                if not jobs:
                    raise FetchError(f"workable {token}: {e}") from e
                partial = True
                break
            items = data.get("results") if isinstance(data, dict) else None
            if not isinstance(items, list):
                raise FetchError(f"workable {token}: unexpected response shape (no 'results' list)")
            for item in items:
                job = _to_job(company, token, item) if isinstance(item, dict) else None
                if not job:
                    skipped += 1
                else:
                    jobs.setdefault(job.source_job_id, job)
            cursor = as_str(data.get("nextPage"))
            if not cursor or not items:
                break
        else:
            partial = True
        log.info("workable %s: %d jobs%s", token, len(jobs), " (partial)" if partial else "")
        return FetchResult(jobs.values(), partial=partial or malformed_partial(skipped))

    def enrich(self, job: Job, company: Company, http: HttpClient) -> Job:
        token = config_value(company, "token")
        if not _CODE_RE.fullmatch(job.source_job_id):
            raise FetchError(f"workable {token}: unsafe job code {job.source_job_id!r}")
        data = get_json(http, _DETAIL.format(token=token, code=job.source_job_id), what=f"workable {token} detail")
        if not isinstance(data, dict):
            raise FetchError(f"workable {token} detail: unexpected response")
        html = "\n".join(as_str(data.get(k)) for k in ("description", "requirements", "benefits"))
        text = html_to_text(html)
        return dataclasses.replace(job, description_text=text or job.description_text)


def _to_job(company: Company, token: str, p: dict) -> Job | None:
    code, title = as_str(p.get("shortcode")), as_str(p.get("title"))
    if not title or not _CODE_RE.fullmatch(code):
        return None
    loc = p.get("location") if isinstance(p.get("location"), dict) else {}
    location = as_str(loc.get("display")) or ", ".join(x for x in (as_str(loc.get("city")), as_str(loc.get("region")), as_str(loc.get("country"))) if x)
    workplace = as_str(p.get("workplace")).lower()
    remote = Remote.REMOTE if p.get("remote") is True or workplace == "remote" else (
        Remote.HYBRID if workplace == "hybrid" else infer_remote(location, title))
    dept = p.get("department")
    url = f"https://apply.workable.com/{token}/j/{code}/"
    return Job(
        job_id=Job.make_id(company.company_id, AtsType.WORKABLE.value, code),
        company_id=company.company_id,
        source=AtsType.WORKABLE.value,
        source_job_id=code,
        title=title,
        location=location,
        remote=remote,
        url=url,
        apply_url=url,
        posted_at=as_str(p.get("published")),
        department=", ".join(as_str(d) for d in dept) if isinstance(dept, list) else as_str(dept),
    )
