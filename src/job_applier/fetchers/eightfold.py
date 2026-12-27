"""Eightfold "PCS" career-site adapter (Ericsson, Eaton, Microsoft, ...).

The careers page itself calls a public JSON API on the same host:

* ``GET /api/pcsx/search?domain=<d>&query=&location=Canada&start=<n>`` -> ``data.positions`` (10 per page,
  ``data.count`` = total for the filter). The location filter is Eightfold's own, so only Canada comes back.
* ``GET /api/pcsx/position_details?position_id=<id>&domain=<d>&hl=en`` -> ``data.jobDescription`` (HTML).
  Used by ``enrich`` for NEW jobs only; the list carries no description.

Config: ``{"host": "<site host>", "domain": "<eightfold domain>"}``, e.g. ``jobs.ericsson.com`` / ``ericsson.com``.
Busy sites answer bursts with HTTP 429 ("Please try again later"): a failed page is retried with a backoff, and
if it still fails the jobs read so far are returned as a partial list (nothing is closed from it).
"""

from __future__ import annotations

import logging
import re
import time
from dataclasses import replace
from datetime import datetime, timezone
from urllib.parse import quote, urlsplit

from ..models import AtsType, Company, Job
from ..net import HttpClient
from ..textutil import html_to_text, infer_remote
from ._common import as_str, config_value, get_json
from .base import FetchError, FetchResult, malformed_partial

log = logging.getLogger(__name__)

PAGE_CAP = 100  # pages of 10 -> at most 1000 jobs per company
RETRIES = 2  # extra tries for a failed page
BACKOFF = (3.0, 8.0)  # seconds slept before each retry
_sleep = time.sleep  # tests replace this

HOST_RE = re.compile(r"^(?=.{4,253}$)[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?(\.[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?)+$")
_POSTAL_RE = re.compile(r"^[A-Za-z]\d[A-Za-z][ -]?\d[A-Za-z]\d$")
_JUNK_TITLE_RE = re.compile(r"^(showing\s+\d+|\d+\s+(locations?|results?|jobs?))\b|\(\d+\)\s*$", re.I)


def _host(company: Company) -> str:
    host = company.ats_config.get("host")
    if not isinstance(host, str) or not HOST_RE.fullmatch(host):
        raise FetchError(f"{company.company_id}: missing or invalid ats_config['host']")
    return host


def _domain(company: Company) -> str:
    return config_value(company, "domain")


class EightfoldFetcher:
    ats_type = AtsType.EIGHTFOLD

    def fetch(self, company: Company, http: HttpClient, *, search_terms: list[str]) -> list[Job]:
        host, domain = _host(company), _domain(company)
        what = f"eightfold {host}"
        jobs: list[Job] = []
        seen: set[str] = set()
        skipped = 0
        start = 0
        partial, note = False, ""
        for page in range(PAGE_CAP):
            url = (f"https://{host}/api/pcsx/search?domain={quote(domain)}&query=&location=Canada&start={start}")
            try:
                data = self._page(http, url, what=f"{what} start={start}")
            except FetchError as e:
                if page == 0:
                    raise
                log.warning("%s: page at %d failed (%s); returning %d jobs as partial", what, start, e, len(jobs))
                partial, note = True, f"page at offset {start} failed: {e}"
                break
            positions, count = data["positions"], data["count"]
            for r in positions:
                j = _to_job(company, host, r) if isinstance(r, dict) else None
                if j is None:
                    skipped += 1
                elif j.source_job_id not in seen:
                    seen.add(j.source_job_id)
                    jobs.append(j)
            start += len(positions)
            if not positions or start >= count:
                break
        else:
            partial, note = True, f"page cap {PAGE_CAP} reached"
        if malformed_partial(skipped):
            partial = True
            note = (note + "; " if note else "") + f"{skipped} malformed records skipped"
        log.info("%s: %d jobs%s", what, len(jobs), " (partial)" if partial else "")
        return FetchResult(jobs, partial=partial, note=note)

    def _page(self, http: HttpClient, url: str, *, what: str) -> dict:
        """One search page as ``{"positions": [...], "count": int}``; retried with backoff on any failure."""
        last: FetchError | None = None
        for attempt in range(RETRIES + 1):
            if attempt:
                _sleep(BACKOFF[min(attempt - 1, len(BACKOFF) - 1)])
            try:
                body = get_json(http, url, what=what, headers={"Accept": "application/json"})
                data = body.get("data") if isinstance(body, dict) else None
                positions = data.get("positions") if isinstance(data, dict) else None
                if not isinstance(positions, list):
                    raise FetchError(f"{what}: unexpected response shape (no data.positions list)")
                count = data.get("count")
                return {"positions": positions, "count": count if isinstance(count, int) else len(positions)}
            except FetchError as e:
                last = e
        assert last is not None
        raise last

    def enrich(self, job: Job, company: Company, http: HttpClient) -> Job:
        """Fill the description from the position-details call. Never raises: a failure leaves the job as is."""
        try:
            host, domain = _host(company), _domain(company)
            url = (f"https://{host}/api/pcsx/position_details?position_id={quote(job.source_job_id)}"
                   f"&domain={quote(domain)}&hl=en")
            body = get_json(http, url, what=f"eightfold {host} detail", headers={"Accept": "application/json"})
        except FetchError as e:
            log.warning("eightfold detail %s failed: %s", job.source_job_id, e)
            return job
        data = body.get("data") if isinstance(body, dict) else None
        desc = html_to_text(as_str(data.get("jobDescription"))) if isinstance(data, dict) else ""
        return replace(job, description_text=desc) if desc else job


def _location(raw: object) -> str:
    """'Mississauga,Ontario,Canada' / 'Canada, British Columbia, Vancouver' / 'Brossard, Quebec, CAN, J4Z 0N5'
    -> 'City, Province, Canada'. Several places are joined with '; '."""
    out: list[str] = []
    for loc in raw if isinstance(raw, list) else []:
        parts = [p.strip() for p in as_str(loc).split(",") if p.strip()]
        parts = [p for p in parts if not _POSTAL_RE.fullmatch(p)]
        parts = ["Canada" if p.upper() in ("CAN", "CA") else p for p in parts]
        if parts and parts[0] == "Canada":
            parts.reverse()
        deduped = [p for i, p in enumerate(parts) if i == 0 or p != parts[i - 1]]
        text = ", ".join(deduped)
        if text and text not in out:
            out.append(text)
    return "; ".join(out)


def _posted(ts: object) -> str:
    if isinstance(ts, (int, float)) and not isinstance(ts, bool) and ts > 0:
        try:
            return datetime.fromtimestamp(ts, tz=timezone.utc).date().isoformat()
        except (OverflowError, OSError, ValueError):
            return ""
    return ""


def _to_job(company: Company, host: str, r: dict) -> Job | None:
    source_id, title = as_str(r.get("id")), as_str(r.get("name"))
    if not source_id or not title or _JUNK_TITLE_RE.search(title):
        return None
    path = as_str(r.get("positionUrl")) or f"/careers/job/{source_id}"
    url = f"https://{host}{path}" if path.startswith("/") else f"https://{host}/careers/job/{source_id}"
    location = _location(r.get("locations"))
    work_option = as_str(r.get("workLocationOption")).lower()
    remote = infer_remote(location, title, "remote" if work_option == "remote" else "")
    return Job(
        job_id=Job.make_id(company.company_id, AtsType.EIGHTFOLD.value, source_id),
        company_id=company.company_id,
        source=AtsType.EIGHTFOLD.value,
        source_job_id=source_id,
        title=title,
        location=location,
        remote=remote,
        url=url,
        apply_url=url,
        posted_at=_posted(r.get("postedTs")) or _posted(r.get("creationTs")),
        department=as_str(r.get("department")),
        location_scope="canada_facet",
    )


# ----------------------------------------------------------------------------- detection

_DOMAIN_RES = (
    re.compile(r"(?:&#34;|&quot;|\")domain(?:&#34;|&quot;|\")\s*:\s*(?:&#34;|&quot;|\")([A-Za-z0-9.-]{3,100})(?:&#34;|&quot;|\")"),
    re.compile(r"[?&;]domain=([A-Za-z0-9.-]{3,100})"),
)


def _host_of(url: str) -> str:
    try:
        host = (urlsplit(url).hostname or "").lower()
    except ValueError:
        return ""
    return host if HOST_RE.fullmatch(host) else ""


def config_from_url(url: str) -> dict | None:
    """``https://eaton.eightfold.ai/careers`` -> {"host", "domain"}. The domain comes from ``?domain=`` when the
    URL has it, else it is guessed as ``<subdomain>.com`` (the page HTML, via ``detect_config``, is better)."""
    host = _host_of(url)
    if not host.endswith(".eightfold.ai") or host in ("app.eightfold.ai", "www.eightfold.ai"):
        return None
    m = re.search(r"[?&]domain=([A-Za-z0-9.-]{3,100})", url)
    domain = m.group(1).lower() if m else host.split(".")[0] + ".com"
    return {"host": host, "domain": domain}


def detect_config(html_text: str, final_url: str) -> dict | None:
    """Config for a careers page served by Eightfold PCS: the final URL's host plus the domain the page names."""
    host = _host_of(final_url)
    if not host or not html_text:
        return None
    low = html_text.lower()
    if "eightfold" not in low or "pcsx" not in low:
        return config_from_url(final_url)
    for rx in _DOMAIN_RES:
        m = rx.search(html_text)
        if m:
            return {"host": host, "domain": m.group(1).lower()}
    return config_from_url(final_url)
