"""SAP SuccessFactors Recruiting Marketing ("RMK") career sites on custom domains.

Three public surfaces, all verified live (2026-12):

* classic list: ``https://{host}/search/?q=&locationsearch=Canada&sortColumn=referencedate&sortDirection=desc&startrow=N``
  is server-rendered, 25 ``tr.data-row`` rows a page, total in "Results 1 - 25 of N";
* tile list (e.g. ATS Automation): the first page is the same URL with ``li.job-tile`` items; later pages come
  from ``/tile-search-results/?...&startrow=N`` ("Showing 1 to 25 of N Jobs");
* newer React sites (Deloitte Canada): the HTML page is an empty shell, and ``POST /services/recruiting/v1/jobs``
  returns 10 jobs a page as JSON (``totalJobs``).

``locationsearch=Canada`` is a fuzzy text search, so a few non-Canadian jobs can come back; the pipeline drops
them. A page that fails is retried once, then the jobs read so far are returned as a partial list. Some sites
(SAP's own) sit behind a bot wall and answer plain HTTP with 403: that surfaces as a FetchError.
"""

from __future__ import annotations

import dataclasses
import logging
import re
import time
import urllib.parse
from datetime import datetime
from html.parser import HTMLParser

from ..models import AtsType, Company, Job
from ..net import HttpClient, HttpError
from ..textutil import html_to_text, infer_remote
from ._common import as_str, config_value
from .base import FetchError, FetchResult, malformed_partial
from .jsonld import jsonld_description

log = logging.getLogger(__name__)

PAGE_SIZE = 25  # classic and tile lists
JSON_PAGE_SIZE = 10
MAX_PAGES = 40  # 1000 jobs
MAX_JSON_PAGES = 100  # 1000 jobs
RETRY_PAUSE = 1.0

_HOST_RE = re.compile(r"^(?=.{4,200}$)[a-z0-9]([a-z0-9-]*[a-z0-9])?(\.[a-z0-9]([a-z0-9-]*[a-z0-9])?)+$")
_LOCALE_RE = re.compile(r"^[a-z]{2}_[A-Z]{2}$")
_COUNTRY_PARAM_RE = re.compile(r"^[A-Za-z0-9_]{1,60}=[A-Za-z0-9_]{1,30}$")
_JOB_PATH_RE = re.compile(r"^(?:/[^/\s?#]+)?/job/[^\s?#]+/(\d+)/?$")
_TOTAL_RES = (
    re.compile(r"Results\s*<b>\s*\d+\s*[^<\d]+\s*\d+\s*</b>\s*of\s*<b>\s*(\d+)\s*</b>", re.I),
    re.compile(r"Showing\s+\d+\s+to\s+\d+\s+of\s+(\d+)\s+Jobs", re.I),
)
_RMK_MARKERS = ("rmkcdn.successfactors.com", "/platform/js/j2w/", "j2w.searchResults")
_JUNK_TITLE_RE = re.compile(r"^\s*(showing\s+\d+|\d+\s+results?|search results?|no (jobs|results)\b)", re.I)

_sleep = time.sleep


# --- config ---------------------------------------------------------------------------------------


def _host(company: Company) -> str:
    host = as_str(company.ats_config.get("host")).lower()
    if not _HOST_RE.fullmatch(host):
        raise FetchError(f"{company.company_id}: invalid successfactors host {host!r}")
    return host


def _optional(company: Company, key: str, rx: re.Pattern) -> str:
    value = company.ats_config.get(key)
    if value in (None, ""):
        return ""
    if not isinstance(value, str) or not rx.fullmatch(value):
        raise FetchError(f"{company.company_id}: invalid ats_config[{key!r}]")
    return value


def _search_url(host: str, locale: str, country_param: str, start: int, *, tile: bool = False) -> str:
    path = "tile-search-results" if tile else "search"
    q = "q=&locationsearch=Canada&sortColumn=referencedate&sortDirection=desc"
    if country_param:
        q += "&" + country_param
    q += f"&startrow={start}"
    if locale:
        q += f"&locale={locale}"
    return f"https://{host}/{path}/?{q}"


# --- HTML parsing ---------------------------------------------------------------------------------


class _Row:
    __slots__ = ("href", "title", "location", "location2", "date")

    def __init__(self) -> None:
        self.href = self.title = self.location = self.location2 = self.date = ""


class _ListScan(HTMLParser):
    """Collects one _Row per ``tr.data-row`` / ``li.job-tile``; the first title/location/date seen wins."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.rows: list[_Row] = []
        self.tile = False
        self._row: _Row | None = None
        self._cap: tuple[str, str, int] | None = None  # (field, tag, depth)
        self._buf: list[str] = []

    def handle_starttag(self, tag, attrs):
        a = {k: (v or "") for k, v in attrs}
        classes = set(a.get("class", "").split())
        if (tag == "tr" and "data-row" in classes) or (tag == "li" and "job-tile" in classes):
            self._row = _Row()
            self.tile = self.tile or tag == "li"
            self.rows.append(self._row)
            if a.get("data-url"):
                self._row.href = a["data-url"]
            self._cap = None
            return
        if self._cap:
            if tag == self._cap[1]:
                self._cap = (self._cap[0], tag, self._cap[2] + 1)
            return
        row = self._row
        if row is None:
            return
        field = ""
        if tag == "a" and "jobTitle-link" in classes and not row.title:
            if a.get("href"):
                row.href = a["href"]
            field = "title"
        elif tag == "span" and "jobLocation" in classes and not row.location:
            field = "location"
        elif tag == "span" and "jobDate" in classes and not row.date:
            field = "date"
        elif tag == "div" and re.search(r"-desktop-section-location-value$", a.get("id", "")) and not row.location:
            field = "location"
        elif tag == "div" and re.search(r"-desktop-section-multilocation-value$", a.get("id", "")) and not row.location2:
            field = "location2"
        elif tag == "div" and re.search(r"-desktop-section-date-value$", a.get("id", "")) and not row.date:
            field = "date"
        if field:
            self._cap, self._buf = (field, tag, 1), []

    def handle_endtag(self, tag):
        if self._cap and tag == self._cap[1]:
            field, _, depth = self._cap
            if depth > 1:
                self._cap = (field, tag, depth - 1)
                return
            setattr(self._row, field, " ".join("".join(self._buf).split()))
            self._cap = None

    def handle_data(self, data):
        if self._cap:
            self._buf.append(data)


def _scan(text: str) -> _ListScan:
    scan = _ListScan()
    scan.feed(text)
    scan.close()
    return scan


def _total(text: str) -> int | None:
    for rx in _TOTAL_RES:
        if m := rx.search(text):
            return int(m.group(1))
    return None


def _parse_date(value: str) -> str:
    """'Dec 27, 2026' / '12/27/26' -> ISO date, else ''."""
    value = " ".join(value.split())
    for fmt in ("%b %d, %Y", "%B %d, %Y", "%m/%d/%y", "%m/%d/%Y", "%d %b %Y", "%Y-%m-%d"):
        try:
            return datetime.strptime(value, fmt).date().isoformat()
        except ValueError:
            continue
    return ""


def _html_location(raw: str) -> str:
    parts = [p.strip() for p in raw.replace("<br/>", ",").split(",") if p.strip()]
    return ", ".join("Canada" if p in ("CA", "CAN") else p for p in parts)


def _junk(title: str) -> bool:
    return not title or len(title) < 3 or bool(_JUNK_TITLE_RE.match(title))


def _row_job(company: Company, host: str, row: _Row) -> Job | None:
    m = _JOB_PATH_RE.match(urllib.parse.urlsplit(row.href).path) if row.href else None
    title = row.title.strip()
    if not m or _junk(title):
        return None
    source_id = m.group(1)
    url = f"https://{host}{urllib.parse.urlsplit(row.href).path}"
    location = _html_location(row.location or row.location2.split("\u2022")[0])
    return _make_job(company, source_id, title, location, url, _parse_date(row.date))


def _make_job(company: Company, source_id: str, title: str, location: str, url: str, posted: str,
              employment: str = "") -> Job:
    return Job(
        job_id=Job.make_id(company.company_id, AtsType.SUCCESSFACTORS.value, source_id),
        company_id=company.company_id,
        source=AtsType.SUCCESSFACTORS.value,
        source_job_id=source_id,
        title=title,
        location=location,
        remote=infer_remote(location, title),
        url=url,
        apply_url=url,
        posted_at=posted,
        employment_type=employment,
    )


# --- fetcher --------------------------------------------------------------------------------------


class SuccessFactorsFetcher:
    ats_type = AtsType.SUCCESSFACTORS

    def fetch(self, company: Company, http: HttpClient, *, search_terms: list[str]) -> list[Job]:
        host = _host(company)
        locale = _optional(company, "locale", _LOCALE_RE)
        country_param = _optional(company, "country_param", _COUNTRY_PARAM_RE)
        label = f"successfactors {host}"
        first_url = _search_url(host, locale, country_param, 0)
        first = _get_text(http, first_url, label=label)
        scan = _scan(first)
        if not scan.rows:
            if "rmk-jobs-search" in first or "reactWidgetLoader" in first:
                return self._fetch_json(company, http, host, locale or "en_US", label)
            if not any(mark in first for mark in _RMK_MARKERS):
                raise FetchError(f"{label}: not a SuccessFactors career site search page")
            log.info("%s: 0 jobs", label)
            return FetchResult([])
        tile = scan.tile
        total = _total(first)
        jobs: dict[str, Job] = {}
        skipped = 0
        partial = False
        note = ""
        page_rows = scan.rows
        start = 0
        for page in range(MAX_PAGES):
            for row in page_rows:
                job = _row_job(company, host, row)
                if job is None:
                    skipped += 1
                else:
                    jobs.setdefault(job.source_job_id, job)
            start += PAGE_SIZE
            if len(page_rows) < PAGE_SIZE or (total is not None and start >= total):
                break
            if page == MAX_PAGES - 1:
                partial, note = True, f"page cap {MAX_PAGES} reached"
                break
            url = _search_url(host, locale, country_param, start, tile=tile)
            try:
                page_rows = _scan(_get_text(http, url, label=label, retry=True)).rows
            except FetchError as e:
                partial, note = True, f"page at startrow={start} failed: {e}"
                log.warning("%s: %s", label, note)
                break
        if total is not None and len(jobs) + skipped < total and not partial:
            partial, note = True, f"read {len(jobs)} of {total} jobs"
        log.info("%s: %d jobs%s", label, len(jobs), " (partial)" if partial else "")
        return FetchResult(jobs.values(), partial=partial or malformed_partial(skipped), note=note)

    def _fetch_json(self, company: Company, http: HttpClient, host: str, locale: str, label: str) -> list[Job]:
        url = f"https://{host}/services/recruiting/v1/jobs"
        jobs: dict[str, Job] = {}
        skipped = 0
        partial, note = False, ""
        total: int | None = None
        for page in range(MAX_JSON_PAGES):
            payload = {"locale": locale, "pageNumber": page, "sortBy": "date", "keywords": "", "location": "Canada",
                       "facetFilters": {}, "brand": "", "skills": [], "categoryId": 0, "alertId": "",
                       "rcmCandidateId": ""}
            try:
                data = _post_json(http, url, payload, label=label, retry=True)
            except FetchError as e:
                if page == 0:
                    raise
                partial, note = True, f"page {page} failed: {e}"
                log.warning("%s: %s", label, note)
                break
            raw = data.get("jobSearchResult") if isinstance(data, dict) else None
            if isinstance(data, dict) and isinstance(data.get("totalJobs"), int):
                total = data["totalJobs"]
            if not isinstance(raw, list):
                if page == 0 and total == 0:
                    return FetchResult([])
                if page == 0:
                    raise FetchError(f"{label}: unexpected JSON shape (no 'jobSearchResult')")
                break
            for item in raw:
                job = _json_job(company, host, locale, item)
                if job is None:
                    skipped += 1
                else:
                    jobs.setdefault(job.source_job_id, job)
            if len(raw) < JSON_PAGE_SIZE or (total is not None and (page + 1) * JSON_PAGE_SIZE >= total):
                break
            if page == MAX_JSON_PAGES - 1:
                partial, note = True, f"page cap {MAX_JSON_PAGES} reached"
        if total is not None and len(jobs) + skipped < total and not partial:
            partial, note = True, f"read {len(jobs)} of {total} jobs"
        log.info("%s: %d jobs via JSON%s", label, len(jobs), " (partial)" if partial else "")
        return FetchResult(jobs.values(), partial=partial or malformed_partial(skipped), note=note or "json")

    def enrich(self, job: Job, company: Company, http: HttpClient) -> Job:
        host = _host(company)
        parts = urllib.parse.urlsplit(job.url)
        if parts.scheme != "https" or parts.hostname != host or not _JOB_PATH_RE.match(parts.path):
            raise FetchError(f"successfactors {host}: refusing to enrich foreign url {job.url!r}")
        page = _get_text(http, job.url, label=f"successfactors {host} detail")
        desc = _description(page, job.title)
        if not desc:
            return job
        return dataclasses.replace(job, description_text=desc)


def _description(page: str, title: str) -> str:
    scan = _DescScan()
    scan.feed(page)
    scan.close()
    if text := html_to_text("".join(scan.parts)):
        return text
    return jsonld_description(page, title)


class _DescScan(HTMLParser):
    """Inner HTML of the first span.jobdescription (else the first itemprop=description element)."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=False)
        self.parts: list[str] = []
        self._depth = 0
        self._tag = ""
        self._done = False
        self._fallback: list[str] = []
        self._fb_depth = 0
        self._fb_tag = ""

    def _open(self, tag, attrs):
        return "<" + tag + "".join(f' {k}="{v or ""}"' for k, v in attrs) + ">"

    def handle_starttag(self, tag, attrs):
        a = {k: (v or "") for k, v in attrs}
        if self._depth:
            self.parts.append(self._open(tag, attrs))
            if tag == self._tag:
                self._depth += 1
            return
        if not self._done and "jobdescription" in a.get("class", "").split():
            self._depth, self._tag = 1, tag
            return
        if self._fb_depth:
            self._fallback.append(self._open(tag, attrs))
            if tag == self._fb_tag:
                self._fb_depth += 1
        elif a.get("itemprop") == "description" and not self._fallback:
            self._fb_depth, self._fb_tag = 1, tag

    def handle_endtag(self, tag):
        if self._depth:
            if tag == self._tag:
                self._depth -= 1
                if not self._depth:
                    self._done = True
                    return
            self.parts.append(f"</{tag}>")
        elif self._fb_depth:
            if tag == self._fb_tag:
                self._fb_depth -= 1
                if not self._fb_depth:
                    return
            self._fallback.append(f"</{tag}>")

    def handle_data(self, data):
        if self._depth:
            self.parts.append(data)
        elif self._fb_depth:
            self._fallback.append(data)

    def handle_entityref(self, name):
        self.handle_data(f"&{name};")

    def handle_charref(self, name):
        self.handle_data(f"&#{name};")

    def close(self):
        super().close()
        if not self.parts and self._fallback:
            self.parts = self._fallback


# --- JSON mapping ---------------------------------------------------------------------------------


def _first(value) -> str:
    if isinstance(value, list):
        return as_str(value[0]) if value else ""
    return as_str(value)


def _json_location(resp: dict) -> str:
    places = [as_str(p) for p in resp.get("mfield1") or [] if isinstance(p, str)] if isinstance(resp.get("mfield1"), list) else []
    short = _first(resp.get("jobLocationShort")).replace("<br/>", "").strip()
    parts = [p.strip() for p in short.split(",") if p.strip()]
    if len(places) > 1:
        return "; ".join(places)
    if "CAN" in parts and len(parts) >= 2:
        city, prov = parts[0], parts[1]
        return f"{city}, {prov}, Canada"
    return places[0] if places else _html_location(short)


def _json_job(company: Company, host: str, locale: str, item) -> Job | None:
    resp = item.get("response") if isinstance(item, dict) else None
    if not isinstance(resp, dict):
        return None
    source_id = as_str(resp.get("id"))
    title = as_str(resp.get("unifiedStandardTitle"))
    slug = as_str(resp.get("unifiedUrlTitle")) or as_str(resp.get("urlTitle"))
    if not re.fullmatch(r"\d+", source_id) or _junk(title):
        return None
    if not re.fullmatch(r"[A-Za-z0-9._~%+,()@-]+", slug):
        slug = "job"
    url = f"https://{host}/job/{slug}/{source_id}-{locale}"
    return _make_job(company, source_id, title, _json_location(resp), url,
                     _parse_date(as_str(resp.get("unifiedStandardStart"))), _first(resp.get("employeeType")))


# --- http -----------------------------------------------------------------------------------------


def _get_text(http, url: str, *, label: str, retry: bool = True) -> str:
    err: Exception | None = None
    for attempt in range(2 if retry else 1):
        if attempt:
            _sleep(RETRY_PAUSE)
        try:
            resp = http.get(url)
            resp.raise_for_status()
            return resp.text()
        except HttpError as e:
            err = e
    raise FetchError(f"{label}: {err}") from err


def _post_json(http, url: str, payload: dict, *, label: str, retry: bool = True):
    err: Exception | None = None
    for attempt in range(2 if retry else 1):
        if attempt:
            _sleep(RETRY_PAUSE)
        try:
            resp = http.post_json(url, payload)
            resp.raise_for_status()
            return resp.json()
        except HttpError as e:
            err = e
        except ValueError as e:
            err = FetchError(f"response is not valid JSON ({e})")
    raise FetchError(f"{label}: {err}") from err


# --- detection ------------------------------------------------------------------------------------


def config_from_url(url: str) -> dict | None:
    """RMK sites live on arbitrary custom domains, so a URL alone never identifies them."""
    return None


def detect_config(html_text: str, final_url: str) -> dict | None:
    """``{"host": <final host>}`` when the page is an RMK career site (served with rmkcdn.successfactors.com assets)."""
    if not isinstance(html_text, str) or "rmkcdn.successfactors.com" not in html_text:
        return None
    host = (urllib.parse.urlsplit(final_url or "").hostname or "").lower()
    if not _HOST_RE.fullmatch(host) or host.endswith("successfactors.com"):
        return None
    return {"host": host}
