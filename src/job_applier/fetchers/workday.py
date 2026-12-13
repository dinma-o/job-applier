"""Workday "CXS" careers API adapter (list + per-job detail enrichment).

Workday boards can hold thousands of postings, and the list endpoint carries no
description. So:

* ``fetch`` runs one search per configured term (page size 20, at most
  ``MAX_PAGES`` pages per term) and returns light-weight jobs.
* ``enrich`` fetches one detail document; ``pipeline.ingest`` calls it only for
  jobs that already passed the title/location filter.

Verified live (2026-11-30): ``limit`` above 20 returns HTTP 400; ``total`` is
only filled on the first page (0 afterwards), so paging stops on a short page.
The human-facing URL is ``https://{host}/{site}{externalPath}``, which equals
``jobPostingInfo.externalUrl`` from the detail document.
"""

from __future__ import annotations

import dataclasses
import logging
import re
from datetime import date, datetime, timedelta, timezone

from ..models import AtsType, Company, Job
from ..net import HttpClient, HttpError
from ..textutil import html_to_text, infer_remote
from ._common import as_str, config_value, get_json
from .base import FetchError, FetchResult

log = logging.getLogger(__name__)

PAGE_SIZE = 20  # the API rejects anything larger
MAX_PAGES = 10  # hard cap per search term -> at most 200 jobs per term
_HOST_RE = re.compile(r"^[A-Za-z0-9-]+(\.[A-Za-z0-9-]+)*$")
_HOST_SUFFIXES = (".myworkdayjobs.com", ".myworkdaysite.com")
# externalPath is untrusted and gets appended to a URL: allow only path characters.
_PATH_RE = re.compile(r"^/[A-Za-z0-9._~%+,()=@-]+(/[A-Za-z0-9._~%+,()=@-]+)*$")


class WorkdayFetcher:
    ats_type = AtsType.WORKDAY

    def fetch(self, company: Company, http: HttpClient, *, search_terms: list[str]) -> list[Job]:
        """Canada-only through the tenant's country facet when it has one, else one search per term.

        The facet path is far cheaper (a handful of pages instead of terms x pages) and returns the whole
        Canadian board, newest first. Without a country facet we fall back to the configured search terms.
        A page that fails part-way gives a *partial* result (kept, but never used to close jobs).
        """
        host, tenant, site = _config(company)
        label = f"workday {tenant}"
        url = f"https://{host}/wday/cxs/{tenant}/{site}/jobs"
        today = datetime.now(timezone.utc).date()
        by_path: dict[str, Job] = {}
        terms = list(search_terms) or [""]

        first = _page(http, url, {}, terms[0], 0, label=label)  # also tells us which facets exist
        facet = _canada_facet(first)
        partial = False
        if facet:
            postings, partial = _paged(http, url, {facet[0]: [facet[1]]}, "", label=label, first=None)
            mode = "canada facet"
            for posting in postings:
                job = _to_job(company, host, site, posting, today)
                if job:
                    by_path.setdefault(job.source_job_id, job)
        else:
            mode = f"{len(terms)} search term(s)"
            errors: list[str] = []
            for i, term in enumerate(terms):
                try:
                    postings, term_partial = _paged(http, url, {}, term, label=label, first=first if i == 0 else None)
                except FetchError as e:
                    errors.append(str(e))
                    partial = True
                    continue
                partial = partial or term_partial
                for posting in postings:
                    job = _to_job(company, host, site, posting, today)
                    if job and job.source_job_id not in by_path:
                        by_path[job.source_job_id] = job
            if errors and not by_path:
                raise FetchError(errors[0])
        log.info("workday %s: %d jobs via %s%s", tenant, len(by_path), mode, " (partial)" if partial else "")
        return FetchResult(by_path.values(), partial=partial, note=mode)

    def enrich(self, job: Job, company: Company, http: HttpClient) -> Job:
        host, tenant, site = _config(company)
        path = job.source_job_id
        if not _PATH_RE.fullmatch(path) or ".." in path:
            raise FetchError(f"workday {tenant}: unsafe job path {path!r}")
        data = get_json(
            http,
            f"https://{host}/wday/cxs/{tenant}/{site}{path}",
            what=f"workday {tenant} detail",
            headers={"Accept": "application/json"},
        )
        info = data.get("jobPostingInfo") if isinstance(data, dict) else None
        if not isinstance(info, dict):
            raise FetchError(f"workday {tenant} detail: no jobPostingInfo")
        ext_url = as_str(info.get("externalUrl"))
        if not ext_url.startswith(("https://", "http://")):
            ext_url = job.url
        location = _detail_location(info) or job.location
        return dataclasses.replace(
            job,
            description_text=html_to_text(as_str(info.get("jobDescription"))),
            url=ext_url,
            apply_url=ext_url,
            location=location,
            remote=infer_remote(location, job.title),
            employment_type=as_str(info.get("timeType")) or job.employment_type,
            posted_at=as_str(info.get("startDate")) or job.posted_at,
        )


def _config(company: Company) -> tuple[str, str, str]:
    host = as_str(company.ats_config.get("host")).lower()
    if not _HOST_RE.fullmatch(host) or len(host) > 200 or not host.endswith(_HOST_SUFFIXES):
        raise FetchError(f"{company.company_id}: invalid workday host {host!r}")
    return host, config_value(company, "tenant"), config_value(company, "site")


FACET_MAX_PAGES = 25  # 500 Canadian postings; more than that is reported as a partial list


def _page(http: HttpClient, url: str, facets: dict, term: str, page: int, *, label: str) -> dict:
    payload = {"appliedFacets": facets, "limit": PAGE_SIZE, "offset": page * PAGE_SIZE, "searchText": term}
    try:
        resp = http.post_json(url, payload)
        resp.raise_for_status()
        data = resp.json()
    except HttpError as e:
        raise FetchError(f"{label}: {e}") from e
    except ValueError as e:
        raise FetchError(f"{label}: response is not valid JSON ({e})") from e
    if not isinstance(data, dict) or not isinstance(data.get("jobPostings"), list):
        raise FetchError(f"{label}: unexpected response shape (no 'jobPostings' list)")
    return data


def _paged(http: HttpClient, url: str, facets: dict, term: str, *, label: str, first: dict | None,
           max_pages: int | None = None) -> tuple[list[dict], bool]:
    """Postings for one query, paging until a short page. Returns (postings, partial).

    A failure after at least one good page keeps what we have and marks the result partial; a failure on
    the very first page raises."""
    cap = max_pages or (FACET_MAX_PAGES if facets else MAX_PAGES)
    out: list[dict] = []
    for page in range(cap):
        try:
            data = first if (page == 0 and first is not None) else _page(http, url, facets, term, page, label=label)
        except FetchError:
            if not out:
                raise
            log.warning("%s: page %d failed; keeping the %d postings already read", label, page, len(out))
            return out, True
        postings = [p for p in data["jobPostings"] if isinstance(p, dict)]
        out.extend(postings)
        if len(postings) < PAGE_SIZE:
            return out, False
    log.warning("%s: query %r hit the %d-page cap; later results ignored", label, term, cap)
    return out, True


def _canada_facet(data: dict) -> tuple[str, str] | None:
    """(facetParameter, id) of the 'Canada' value of the tenant's country facet, if it has one."""
    def walk(node, depth=0):
        if depth > 8:
            return None
        if isinstance(node, dict):
            param = as_str(node.get("facetParameter"))
            values = node.get("values")
            if "country" in param.lower() and isinstance(values, list):
                for v in values:
                    if isinstance(v, dict) and as_str(v.get("descriptor")).strip().lower() == "canada" and v.get("id"):
                        return param, as_str(v["id"])
            for v in node.values():
                found = walk(v, depth + 1)
                if found:
                    return found
        elif isinstance(node, list):
            for v in node[:60]:
                found = walk(v, depth + 1)
                if found:
                    return found
        return None
    return walk(data.get("facets"))


def _to_job(company: Company, host: str, site: str, p: dict, today: date) -> Job | None:
    path, title = as_str(p.get("externalPath")), as_str(p.get("title"))
    if not title or not _PATH_RE.fullmatch(path) or ".." in path:
        log.warning("workday %s: skipping posting with bad title/path %r", company.company_id, path)
        return None
    location = as_str(p.get("locationsText"))
    return Job(
        job_id=Job.make_id(company.company_id, AtsType.WORKDAY.value, path),
        company_id=company.company_id,
        source=AtsType.WORKDAY.value,
        source_job_id=path,
        title=title,
        location=location,
        remote=infer_remote(location, title),
        url=f"https://{host}/{site}{path}",
        posted_at=parse_posted_on(as_str(p.get("postedOn")), today),
    )


def _detail_location(info: dict) -> str:
    names = [as_str(info.get("location"))]
    extra = info.get("additionalLocations")
    if isinstance(extra, list):
        names += [as_str(x) for x in extra]
    return "; ".join(dict.fromkeys(n for n in names if n))


_POSTED_RE = re.compile(r"posted\s+(\d+)(\+)?\s+days?\s+ago", re.I)


def parse_posted_on(text: str, today: date) -> str:
    """Turn Workday's relative text ("Posted 3 Days Ago") into an ISO date.

    "Posted 30+ Days Ago" is open-ended; we use today-30, an APPROXIMATION that
    makes such jobs look younger than they may be. Unknown text gives "".
    """
    t = text.strip().lower()
    if t == "posted today":
        return today.isoformat()
    if t == "posted yesterday":
        return (today - timedelta(days=1)).isoformat()
    m = _POSTED_RE.fullmatch(t)
    if m:
        return (today - timedelta(days=int(m.group(1)))).isoformat()
    return ""
