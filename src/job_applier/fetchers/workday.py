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
import threading
from datetime import date, datetime, timedelta, timezone

from ..models import AtsType, Company, Job
from ..net import BlockedUrlError, HttpClient, HttpError
from ..textutil import html_to_text, infer_remote
from . import hints as _hints
from ._common import HostPacer, RateLimitedError, as_str, config_value, iso_date
from .base import FetchError, FetchResult, malformed_partial

CANADA_FACET = "canada_facet"  # == pipeline.filter.CANADA_FACET (kept local: fetchers do not import the pipeline)

log = logging.getLogger(__name__)

PAGE_SIZE = 20  # the API rejects anything larger
MAX_PAGES = 10  # hard cap per search term -> at most 200 jobs per term
_HOST_RE = re.compile(r"^[A-Za-z0-9-]+(\.[A-Za-z0-9-]+)*$")
_HOST_SUFFIXES = (".myworkdayjobs.com", ".myworkdaysite.com")
# externalPath is untrusted and gets appended to a URL: allow only path characters.
_PATH_RE = re.compile(r"^/[A-Za-z0-9._~%+,()=@-]+(/[A-Za-z0-9._~%+,()=@-]+)*$")


FIRST_REQUEST_RETRIES = 5  # a 429 on a company's first search: backoff + retry this many times...
FIRST_REQUEST_BUDGET = 300.0  # ...but never spend more than this many seconds on it
LATER_PAGE_RETRIES = 2  # mid-pagination 429: the pacer's patient retries per attempt (PAGE_RETRY_DELAYS adds more)
LATER_PAGE_BUDGET = 90.0
DETAIL_RETRIES = 2
DETAIL_BUDGET = 90.0
PAGE_RETRY_DELAYS = (2.0, 5.0, 15.0)  # a list page that fails (network error, timeout, 5xx) is retried after these waits

_pacer_lock = threading.Lock()


def pacer_for(http) -> HostPacer:
    """The HostPacer shared by everything using this HttpClient (one per run), created on first use."""
    with _pacer_lock:
        pacer = getattr(http, "_workday_pacer", None)
        if pacer is None:
            pacer = HostPacer()
            try:
                http._workday_pacer = pacer
            except AttributeError:
                pass
        return pacer


def set_pacer(http, pacer: HostPacer) -> None:
    """Install a specific pacer (tests inject fake sleep/clock/jitter this way)."""
    http._workday_pacer = pacer


def _no_429_retry(http):
    """HttpClient retries 429 on its own, quickly; the pacer does it properly, so hand 429s straight back."""
    view = getattr(http, "without_429_retry", None)
    return view() if callable(view) else http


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

        ctx = _Ctx(http, host, tenant)
        first = _page(ctx, url, {}, terms[0], 0, label=label, retries=_first_retries(),
                      budget=_first_budget())  # also tells us which facets exist
        facet = _canada_facet(first)
        partial = False
        skipped = 0  # malformed postings dropped
        if facet:
            postings, partial = _paged(ctx, url, {facet[0]: [facet[1]]}, "", label=label, first=None)
            mode = "canada facet"
            for posting in postings:
                job = _to_job(company, host, site, posting, today, scope=CANADA_FACET)
                if job:
                    by_path.setdefault(job.source_job_id, job)
                else:
                    skipped += 1
        else:
            mode = f"{len(terms)} search term(s)"
            partial = True  # no Canada facet: term searches can miss postings, so a missing job proves nothing
            errors: list[str] = []
            for i, term in enumerate(terms):
                try:
                    postings, term_partial = _paged(ctx, url, {}, term, label=label, first=first if i == 0 else None)
                except FetchError as e:
                    errors.append(str(e))
                    partial = True
                    continue
                partial = partial or term_partial
                for posting in postings:
                    job = _to_job(company, host, site, posting, today)
                    if not job:
                        skipped += 1
                    elif job.source_job_id not in by_path:
                        by_path[job.source_job_id] = job
            if errors and not by_path:
                raise FetchError(errors[0])
        log.info("workday %s: %d jobs via %s%s", tenant, len(by_path), mode, " (partial)" if partial else "")
        return FetchResult(by_path.values(), partial=partial or malformed_partial(skipped), note=mode)

    def detail_info(self, job: Job, company: Company, http: HttpClient) -> dict:
        """The ``jobPostingInfo`` document of one posting (paced, 429-aware). Raises FetchError/RateLimitedError."""
        host, tenant, site = _config(company)
        path = job.source_job_id
        if not _PATH_RE.fullmatch(path) or ".." in path:
            raise FetchError(f"workday {tenant}: unsafe job path {path!r}")
        pacer = pacer_for(http)
        if pacer.is_tripped(host):
            raise RateLimitedError(f"workday {tenant} detail: HTTP 429, host cooling down (left for the next run)")
        what = f"workday {tenant} detail"
        durl = f"https://{host}/wday/cxs/{tenant}/{site}{path}"
        raw = _no_429_retry(http)
        try:
            resp = pacer.request(host, tenant, lambda: raw.get(durl, headers={"Accept": "application/json"}),
                                 retries=DETAIL_RETRIES, budget=DETAIL_BUDGET)
            if resp.status == 429:
                raise RateLimitedError(f"{what}: HTTP 429 for {durl} (rate limited; left for the next run)")
            resp.raise_for_status()
            data = resp.json()
        except HttpError as e:
            raise FetchError(f"{what}: {e}") from e
        except ValueError as e:
            raise FetchError(f"{what}: response is not valid JSON ({e})") from e
        info = data.get("jobPostingInfo") if isinstance(data, dict) else None
        if not isinstance(info, dict):
            raise FetchError(f"workday {tenant} detail: no jobPostingInfo")
        return info

    def enrich(self, job: Job, company: Company, http: HttpClient) -> Job:
        info = self.detail_info(job, company, http)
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
            closes_at=iso_date(info.get("endDate")) or job.closes_at,
        )


def _config(company: Company) -> tuple[str, str, str]:
    host = as_str(company.ats_config.get("host")).lower()
    if not _HOST_RE.fullmatch(host) or len(host) > 200 or not host.endswith(_HOST_SUFFIXES):
        raise FetchError(f"{company.company_id}: invalid workday host {host!r}")
    return host, config_value(company, "tenant"), config_value(company, "site")


FACET_MAX_PAGES = 100  # 2000 Canadian postings; more than that is reported as a partial list


class _Ctx:
    """What a list request needs: the client plus the Workday host/tenant that key the pacer."""

    def __init__(self, http, host: str, tenant: str) -> None:
        self.http, self.host, self.tenant = http, host, tenant
        self.raw = _no_429_retry(http)
        self.pacer = pacer_for(http)


_STATUS_RE = re.compile(r"HTTP (\d{3})\b")


class _PageError(FetchError):
    """A list page failed. ``transient`` = worth another try (network error, timeout, 5xx, 429, bad body)."""

    def __init__(self, msg: str, transient: bool) -> None:
        super().__init__(msg)
        self.transient = transient


def _transient(err: HttpError) -> bool:
    m = _STATUS_RE.search(str(err))
    if not m:
        return not isinstance(err, BlockedUrlError)  # DNS, reset, timeout
    status = int(m.group(1))
    return status >= 500 or status in (408, 429)  # 429: Workday limits list paging per IP, a later try gets through; other 4xx = bad config


def _page_with_retry(ctx: _Ctx, url: str, facets: dict, term: str, page: int, *, label: str) -> dict:
    """One list page, retried with a jittered backoff when it fails for a transient reason. The waits use the
    pacer's own sleep/clock, and every attempt goes through the pacer, so spacing and 429 handling are unchanged."""
    for attempt in range(len(PAGE_RETRY_DELAYS) + 1):
        try:
            return _page(ctx, url, facets, term, page, label=label, retries=LATER_PAGE_RETRIES, budget=LATER_PAGE_BUDGET)
        except _PageError as e:
            if not e.transient or attempt >= len(PAGE_RETRY_DELAYS):
                raise
            wait = PAGE_RETRY_DELAYS[attempt] * (1 + 0.25 * ctx.pacer.rng())
            log.warning("%s: page %d failed (%s); retry %d in %.0fs", label, page, e, attempt + 1, wait)
            ctx.pacer.sleep(wait)
    raise AssertionError("unreachable")


def _page(ctx: _Ctx, url: str, facets: dict, term: str, page: int, *, label: str,
          retries: int = 0, budget: float = 0.0) -> dict:
    payload = {"appliedFacets": facets, "limit": PAGE_SIZE, "offset": page * PAGE_SIZE, "searchText": term}
    try:
        resp = ctx.pacer.request(ctx.host, ctx.tenant, lambda: ctx.raw.post_json(url, payload),
                                 retries=retries, budget=budget)
        resp.raise_for_status()
        data = resp.json()
    except HttpError as e:
        raise _PageError(f"{label}: {e}", _transient(e)) from e
    except ValueError as e:
        raise _PageError(f"{label}: response is not valid JSON ({e})", True) from e
    if not isinstance(data, dict) or not isinstance(data.get("jobPostings"), list):
        raise _PageError(f"{label}: unexpected response shape (no 'jobPostings' list)")
    return data


def _first_budget() -> float:
    h = _hints.current()
    return h.first_budget if h.first_budget > 0 else FIRST_REQUEST_BUDGET


def _first_retries() -> int:
    h = _hints.current()
    return h.first_retries if h.first_retries >= 0 else FIRST_REQUEST_RETRIES


def _paged(ctx: _Ctx, url: str, facets: dict, term: str, *, label: str, first: dict | None,
           max_pages: int | None = None) -> tuple[list[dict], bool]:
    """Postings for one query, paging until a short page. Returns (postings, partial).

    A failure after at least one good page keeps what we have and marks the result partial; a failure on
    the very first page raises."""
    cap = max_pages or (FACET_MAX_PAGES if facets else MAX_PAGES)
    out: list[dict] = []
    for page in range(cap):
        try:
            if page == 0 and first is not None:
                data = first
            elif page == 0:  # the first request of this query; the very first of the company got its retries
                data = _page(ctx, url, facets, term, page, label=label, retries=_first_retries() if facets else 0,
                             budget=_first_budget())
            else:
                data = _page_with_retry(ctx, url, facets, term, page, label=label)
        except FetchError:
            if not out:
                raise
            log.warning("%s: page %d failed after retries; keeping the %d postings already read", label, page, len(out))
            return out, True
        postings = [p for p in data["jobPostings"] if isinstance(p, dict)]
        out.extend(postings)
        if len(postings) < PAGE_SIZE:
            return out, False
        h = _hints.current()
        if (h.stop_at_known and facets and h.known_ids
                and all(as_str(p.get("externalPath")) in h.known_ids for p in postings)):
            # D2: the list is newest first, so a whole page of postings we already hold means the rest is old news.
            # The list is reported partial, so nothing is closed from it (liveness closes what has really gone).
            log.info("%s: page %d holds only known postings; stopping early", label, page)
            return out, True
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


def _to_job(company: Company, host: str, site: str, p: dict, today: date, scope: str = "") -> Job | None:
    path, title = as_str(p.get("externalPath")), as_str(p.get("title"))
    if not title or not _PATH_RE.fullmatch(path) or ".." in path:
        log.warning("workday %s: skipping posting with bad title/path %r", company.company_id, path)
        return None
    location = _list_location(p)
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
        location_scope=scope,
    )


_PLACEHOLDER = re.compile(r"^(?:\d+\s+locations?|(?:multiple|various|several|many)\s+locations?|locations?|n/?a|tbd|tba|-+)$", re.I)
_REQ_ID = re.compile(r"^[A-Za-z]{0,5}[-_ ]?\d[\w-]*$")
_CANADA_HINT = re.compile(
    r"(?i:\b(?:canada|canadian|ontario|qu[e\u00e9]bec|british columbia|alberta|manitoba|saskatchewan|nova scotia|new brunswick|"
    r"newfoundland|prince edward island)\b)|,\s*(?:ON|BC|AB|QC|MB|NS|NB)\b")


def _list_location(p: dict) -> str:
    """The list row's own location text. A placeholder ('2 Locations', empty) is looked up in ``bulletFields`` (some
    tenants put the place there next to the requisition id) but only when that names Canada, so a guess can never
    turn a posting into a rejection. The posting path is read by the filter itself (``textutil.path_location``)."""
    text = as_str(p.get("locationsText"))
    if text.strip() and not _PLACEHOLDER.fullmatch(text.strip()):
        return text
    bullets = p.get("bulletFields")
    if isinstance(bullets, list):
        for b in bullets:
            b = as_str(b).strip()
            if b and not _REQ_ID.fullmatch(b) and _CANADA_HINT.search(b):
                return b
    return text


def _descriptor(x) -> str:
    if isinstance(x, dict):
        return as_str(x.get("descriptor"))
    return as_str(x)


def _detail_location(info: dict) -> str:
    """Primary + additional locations joined with '; '. The posting's country is appended to the primary one
    when its name does not already say it ('Toronto, ON' -> 'Toronto, ON, Canada'). Falls back to
    ``jobRequisitionLocation`` when ``location`` is empty; ``additionalLocations`` may hold strings or
    {descriptor} objects."""
    req = info.get("jobRequisitionLocation")
    primary = as_str(info.get("location")) or (_descriptor(req.get("descriptor")) if isinstance(req, dict) else "")
    country = info.get("country")
    if not country and isinstance(req, dict):
        country = req.get("country")
    country = _descriptor(country)
    if _PLACEHOLDER.fullmatch(primary.strip()):
        primary = ""  # "2 Locations" names nothing: the additional locations do
    if primary and country and country.lower() not in primary.lower():
        primary = f"{primary}, {country}"
    names = [primary]
    extra = info.get("additionalLocations")
    if isinstance(extra, list):
        names += [_descriptor(x) for x in extra]
    names = [n for n in names if n and not _PLACEHOLDER.fullmatch(n.strip())]
    return "; ".join(dict.fromkeys(names))


detail_location = _detail_location  # public name for pipeline.relocate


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
