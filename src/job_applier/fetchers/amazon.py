"""Amazon Jobs adapter (amazon.jobs public search JSON, no key needed).

``GET https://www.amazon.jobs/en/search.json?normalized_country_code[]=CAN&result_limit=100&offset=<n>``
returns ``jobs`` with description and qualifications inline, so no enrichment step is needed, and ``hits``
(the total). Canada has a few hundred jobs, so the list is paged in full up to ``MAX_JOBS``; hitting the cap or
a page failing after the retry returns a partial list (nothing is closed from it).

Config: ``{}``, or ``{"query": "software"}`` to narrow the search. Plain urllib does not ask for gzip, so no
``Accept-Encoding`` handling is needed.
"""

from __future__ import annotations

import logging
import re
import time
from datetime import datetime
from urllib.parse import quote, urlsplit

from ..models import AtsType, Company, Job
from ..net import HttpClient
from ..textutil import html_to_text, infer_remote
from ._common import as_str, get_json
from .base import FetchError, FetchResult, malformed_partial

log = logging.getLogger(__name__)

SITE = "https://www.amazon.jobs"
PAGE_SIZE = 100
MAX_JOBS = 1000
RETRIES = 2
BACKOFF = (3.0, 8.0)
_sleep = time.sleep  # tests replace this
_JUNK_TITLE_RE = re.compile(r"^(showing\s+\d+|\d+\s+(locations?|results?|jobs?))\b|\(\d+\)\s*$", re.I)


class AmazonFetcher:
    ats_type = AtsType.AMAZON

    def fetch(self, company: Company, http: HttpClient, *, search_terms: list[str]) -> list[Job]:
        query = company.ats_config.get("query", "")
        if not isinstance(query, str) or len(query) > 200:
            raise FetchError(f"{company.company_id}: invalid ats_config['query']")
        jobs: list[Job] = []
        seen: set[str] = set()
        skipped = 0
        offset = 0
        partial, note = False, ""
        while True:
            if offset >= MAX_JOBS:
                partial, note = True, f"job cap {MAX_JOBS} reached"
                break
            url = (f"{SITE}/en/search.json?normalized_country_code%5B%5D=CAN&sort=recent"
                   f"&result_limit={PAGE_SIZE}&offset={offset}" + (f"&base_query={quote(query)}" if query else ""))
            try:
                raw, hits = self._page(http, url, what=f"amazon offset={offset}")
            except FetchError as e:
                if offset == 0:
                    raise
                log.warning("amazon: page at %d failed (%s); returning %d jobs as partial", offset, e, len(jobs))
                partial, note = True, f"page at offset {offset} failed: {e}"
                break
            for r in raw:
                j = _to_job(company, r) if isinstance(r, dict) else None
                if j is None:
                    skipped += 1
                elif j.source_job_id not in seen:
                    seen.add(j.source_job_id)
                    jobs.append(j)
            offset += len(raw)
            if not raw or offset >= hits:
                break
        if malformed_partial(skipped):
            partial = True
            note = (note + "; " if note else "") + f"{skipped} malformed records skipped"
        log.info("amazon: %d jobs%s", len(jobs), " (partial)" if partial else "")
        return FetchResult(jobs, partial=partial, note=note)

    def _page(self, http: HttpClient, url: str, *, what: str) -> tuple[list, int]:
        last: FetchError | None = None
        for attempt in range(RETRIES + 1):
            if attempt:
                _sleep(BACKOFF[min(attempt - 1, len(BACKOFF) - 1)])
            try:
                body = get_json(http, url, what=what, headers={"Accept": "application/json"})
                raw = body.get("jobs") if isinstance(body, dict) else None
                if not isinstance(raw, list):
                    raise FetchError(f"{what}: unexpected response shape (no 'jobs' list)")
                hits = body.get("hits")
                return raw, hits if isinstance(hits, int) else len(raw)
            except FetchError as e:
                last = e
        assert last is not None
        raise last


def _location(r: dict) -> str:
    places: list[str] = []
    locs = r.get("locations")
    if isinstance(locs, list):
        import json
        for item in locs:
            try:
                d = json.loads(item) if isinstance(item, str) else item
            except ValueError:
                continue
            if isinstance(d, dict) and (p := as_str(d.get("normalizedLocation"))):
                places.append(p)
    if not places and (p := as_str(r.get("normalized_location"))):
        places.append(p)
    out: list[str] = []
    for p in places:
        p = re.sub(r"\bCAN$", "Canada", p)
        if p not in out:
            out.append(p)
    return "; ".join(out)


def _posted(value: object) -> str:
    text = as_str(value)
    for fmt in ("%B %d, %Y", "%b %d, %Y"):
        try:
            return datetime.strptime(text, fmt).date().isoformat()
        except ValueError:
            pass
    return ""


def _to_job(company: Company, r: dict) -> Job | None:
    source_id, title = as_str(r.get("id_icims")) or as_str(r.get("id")), as_str(r.get("title"))
    if not source_id or not title or _JUNK_TITLE_RE.search(title):
        return None
    path = as_str(r.get("job_path"))
    url = f"{SITE}{path}" if path.startswith("/en/jobs/") else f"{SITE}/en/jobs/{source_id}"
    location = _location(r)
    parts = [as_str(r.get(k)) for k in ("description", "basic_qualifications", "preferred_qualifications")]
    description = "\n\n".join(t for p in parts if p and (t := html_to_text(p)))
    return Job(
        job_id=Job.make_id(company.company_id, AtsType.AMAZON.value, source_id),
        company_id=company.company_id,
        source=AtsType.AMAZON.value,
        source_job_id=source_id,
        title=title,
        location=location,
        remote=infer_remote(location, title),
        url=url,
        apply_url=as_str(r.get("url_next_step")) or url,
        posted_at=_posted(r.get("posted_date")),
        description_text=description,
        department=as_str(r.get("job_category")),
        employment_type=as_str(r.get("job_schedule_type")),
        location_scope="canada_facet",
    )


# ----------------------------------------------------------------------------- detection

def config_from_url(url: str) -> dict | None:
    try:
        host = (urlsplit(url).hostname or "").lower()
    except ValueError:
        return None
    return {} if host in ("amazon.jobs", "www.amazon.jobs") else None


def detect_config(html_text: str, final_url: str) -> dict | None:
    """Amazon's careers pages are identified by their URL alone (the HTML is not consulted)."""
    return config_from_url(final_url)
