"""Ashby public job-board API adapter.

Remote status: ``workplaceType`` is the reliable field. ``isRemote`` is NOT
(observed live: it is true for Hybrid postings too), so it is only a fallback
when ``workplaceType`` is missing.
"""

from __future__ import annotations

import logging

from ..models import AtsType, Company, Job, Remote
from ..net import HttpClient, HttpError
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
        try:
            data = get_json(http, API.format(token=token), what=f"ashby {token}")
        except FetchError as e:
            if "404" not in str(e):
                raise
            data = _from_graphql(http, token)  # the board's public posting API is off (EvenUp): read what its page reads
        raw = data.get("jobs") if isinstance(data, dict) else None
        if not isinstance(raw, list):
            raise FetchError(f"ashby {token}: unexpected response shape (no 'jobs' list)")
        listed = [r for r in raw if not (isinstance(r, dict) and r.get("isListed") is False)]
        jobs = [j for r in listed if isinstance(r, dict) and (j := _to_job(company, r))]
        skipped = len(listed) - len(jobs)
        log.info("ashby %s: %d listed jobs", token, len(jobs))
        return FetchResult(jobs, partial=malformed_partial(skipped), note=f"{skipped} malformed records skipped" if skipped else "")


GRAPHQL = "https://jobs.ashbyhq.com/api/non-user-graphql?op=ApiJobBoardWithTeams"
_BOARD_QUERY = ("query ApiJobBoardWithTeams($organizationHostedJobsPageName: String!) { jobBoard: jobBoardWithTeams("
                "organizationHostedJobsPageName: $organizationHostedJobsPageName) { jobPostings { id title locationName "
                "workplaceType employmentType secondaryLocations { locationName } } } }")


def _from_graphql(http: HttpClient, token: str) -> dict:
    """The job list the hosted board page itself loads, reshaped like the posting API (no descriptions) (A120).
    Used only when the posting API answers 404 for a board whose page exists."""
    payload = {"operationName": "ApiJobBoardWithTeams", "variables": {"organizationHostedJobsPageName": token},
               "query": _BOARD_QUERY}
    try:
        resp = http.post_json(GRAPHQL, payload)
        resp.raise_for_status()
        data = resp.json()
    except HttpError as e:
        raise FetchError(f"ashby {token}: {e}") from e
    except ValueError as e:
        raise FetchError(f"ashby {token}: board page data is not valid JSON ({e})") from e
    board = (data.get("data") or {}).get("jobBoard") if isinstance(data, dict) else None
    posts = board.get("jobPostings") if isinstance(board, dict) else None
    if not isinstance(posts, list):
        raise FetchError(f"ashby {token}: no such board (posting API 404, board page has no job list)")
    jobs = []
    for p in posts:
        if not isinstance(p, dict):
            continue
        pid = as_str(p.get("id"))
        jobs.append({"id": pid, "title": p.get("title"), "location": p.get("locationName"),
                     "secondaryLocations": [{"location": as_str(x.get("locationName"))}
                                            for x in p.get("secondaryLocations") or [] if isinstance(x, dict)],
                     "workplaceType": p.get("workplaceType"), "employmentType": p.get("employmentType"),
                     "jobUrl": f"https://jobs.ashbyhq.com/{token}/{pid}" if pid else ""})
    return {"jobs": jobs}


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
