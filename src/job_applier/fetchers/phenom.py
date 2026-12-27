"""Phenom People career-site adapter (public ``/widgets`` search endpoint).

Phenom career sites (careers.cisco.com, careers.thalesgroup.com ...) render their search page from one
public POST, ``https://{host}/widgets`` with ``ddoKey: refineSearch``. Verified live (2026-12-27):

* ``selected_fields: {"country": ["Canada"]}`` filters server-side; ``size`` up to 100 works (500 too, but we
  stay at 100); ``from`` pages; ``refineSearch.totalHits`` is the total; ``pageId`` is not needed.
* each record has ``jobId``, ``title``, ``cityStateCountry``/``location``, ``postedDate``, ``category``, ``type``
  and only a short ``descriptionTeaser``. The full description sits in the job page's ``phApp.ddo`` JSON
  (``jobDetail.data.job.description``), which ``enrich`` reads for the few jobs that passed the filter.
* the human posting page is ``https://{host}/{locale}/job/{jobId}/{title-slug}``.

Config: ``{"host": "careers.cisco.com", "locale": "global/en"}`` plus optional ``"country"`` (facet value,
default "Canada") and ``"refnum"`` (informational; the search does not need it).
"""

from __future__ import annotations

import dataclasses
import json
import logging
import re
import time
from urllib.parse import urlsplit

from ..models import AtsType, Company, Job
from ..net import HttpClient, HttpError
from ..textutil import html_to_text, infer_remote
from ._common import as_str, iso_date
from .base import FetchError, FetchResult, malformed_partial

log = logging.getLogger(__name__)

CANADA_FACET = "canada_facet"  # == pipeline.filter.CANADA_FACET (fetchers do not import the pipeline)
PAGE_SIZE = 100
MAX_PAGES = 20  # 2000 postings; hitting the cap is reported as partial
RETRY_PAUSE = 1.5  # seconds before the single retry of a failed page

_HOST_RE = re.compile(r"^(?=.{4,200}$)[a-z0-9]([a-z0-9-]*[a-z0-9])?(\.[a-z0-9]([a-z0-9-]*[a-z0-9])?)+$")
_LOCALE_RE = re.compile(r"^[A-Za-z0-9]{2,10}/[A-Za-z]{2,3}([_-][A-Za-z]{2,4})?$")
_COUNTRY_RE = re.compile(r"^[A-Za-z][A-Za-z .'()-]{1,60}$")
_REFNUM_RE = re.compile(r"^[A-Za-z0-9_-]{1,60}$")
_JOB_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,40}$")
_COUNT_TITLE_RE = re.compile(r"\(\d+\)\s*$")


class PhenomFetcher:
    ats_type = AtsType.PHENOM

    def fetch(self, company: Company, http: HttpClient, *, search_terms: list[str]) -> list[Job]:
        host, locale, country = _config(company)
        label = f"phenom {host}"
        by_id: dict[str, Job] = {}
        skipped = 0
        partial = False
        note = ""
        offset = 0
        total = 0
        for page in range(MAX_PAGES):
            try:
                data = _search(http, host, locale, country, offset, label=label)
            except FetchError as e:
                if page == 0:
                    raise
                partial, note = True, f"page {page + 1} failed: {e}"
                log.warning("%s: %s; keeping %d jobs", label, note, len(by_id))
                break
            total = data["total"]
            records = data["jobs"]
            for r in records:
                job = _to_job(company, host, locale, r)
                if job is None:
                    skipped += 1
                else:
                    by_id.setdefault(job.source_job_id, job)
            offset += len(records)
            if not records or offset >= total:
                break
        else:
            partial, note = True, f"page cap of {MAX_PAGES} reached ({offset} of {total})"
        log.info("%s: %d jobs%s", label, len(by_id), " (partial)" if partial else "")
        if skipped and not note:
            note = f"{skipped} malformed or non-job records skipped"
        return FetchResult(by_id.values(), partial=partial or malformed_partial(skipped), note=note)

    def enrich(self, job: Job, company: Company, http: HttpClient) -> Job:
        host, _locale, _country = _config(company)
        if urlsplit(job.url).hostname != host:
            return job
        try:
            resp = http.get(job.url)
            resp.raise_for_status()
            text = resp.text()
        except HttpError as e:
            raise FetchError(f"phenom {host}: job page {job.source_job_id}: {e}") from e
        detail = _job_detail(text)
        if not detail:
            return job
        description = html_to_text(as_str(detail.get("description")))
        return dataclasses.replace(
            job,
            description_text=description or job.description_text,
            posted_at=iso_date(detail.get("postedDate")) or job.posted_at,
        )


def _config(company: Company) -> tuple[str, str, str]:
    cfg = company.ats_config
    host = as_str(cfg.get("host")).lower()
    if not _HOST_RE.fullmatch(host):
        raise FetchError(f"{company.company_id}: invalid phenom host {host!r}")
    locale = as_str(cfg.get("locale")).strip("/")
    if not _LOCALE_RE.fullmatch(locale):
        raise FetchError(f"{company.company_id}: missing or invalid ats_config['locale'] ({locale!r})")
    country = as_str(cfg.get("country")) or "Canada"
    if not _COUNTRY_RE.fullmatch(country):
        raise FetchError(f"{company.company_id}: invalid ats_config['country'] {country!r}")
    refnum = as_str(cfg.get("refnum"))
    if refnum and not _REFNUM_RE.fullmatch(refnum):
        raise FetchError(f"{company.company_id}: invalid ats_config['refnum'] {refnum!r}")
    return host, locale, country


def _search(http: HttpClient, host: str, locale: str, country: str, offset: int, *, label: str) -> dict:
    """One page of the refineSearch widget; retried once after a short pause, then FetchError."""
    region, _, language = locale.partition("/")
    payload = {
        "lang": f"{language.lower()}_{region.lower()}",
        "deviceType": "desktop",
        "country": region.lower(),
        "pageName": "search-results",
        "ddoKey": "refineSearch",
        "sortBy": "Most recent",
        "subsearch": "",
        "from": offset,
        "jobs": True,
        "counts": True,
        "all_fields": ["country"],
        "size": PAGE_SIZE,
        "clearAll": False,
        "jdsource": "facets",
        "isSliderEnable": False,
        "siteType": "external",
        "keywords": "",
        "global": True,
        "selected_fields": {"country": [country]},
        "locationData": {},
    }
    last: FetchError | None = None
    for attempt in range(2):
        if attempt:
            time.sleep(RETRY_PAUSE)
        try:
            resp = http.post_json(f"https://{host}/widgets", payload, headers={"Referer": f"https://{host}/"})
            resp.raise_for_status()
            body = resp.json()
        except HttpError as e:
            last = FetchError(f"{label}: {e}")
            continue
        except ValueError as e:
            last = FetchError(f"{label}: response is not valid JSON ({e})")
            continue
        parsed = _parse(body, label)
        if isinstance(parsed, FetchError):
            last = parsed
            continue
        return parsed
    assert last is not None
    raise last


def _parse(body, label: str) -> dict | FetchError:
    rs = body.get("refineSearch") if isinstance(body, dict) else None
    if not isinstance(rs, dict):
        return FetchError(f"{label}: unexpected response shape (no 'refineSearch')")
    data = rs.get("data")
    jobs = data.get("jobs") if isinstance(data, dict) else None
    total = rs.get("totalHits")
    total = total if isinstance(total, int) and not isinstance(total, bool) else None
    if jobs is None and total == 0:
        jobs = []  # an empty board answers without a jobs list
    if not isinstance(jobs, list):
        return FetchError(f"{label}: unexpected response shape (no 'jobs' list)")
    return {"jobs": [r for r in jobs if isinstance(r, dict)], "total": total if total is not None else len(jobs)}


def _slug(title: str) -> str:
    return re.sub(r"[^A-Za-z0-9]+", "-", title).strip("-") or "job"


def _to_job(company: Company, host: str, locale: str, r: dict) -> Job | None:
    source_id = as_str(r.get("jobId")) or as_str(r.get("reqId"))
    title = as_str(r.get("title"))
    if not source_id or not _JOB_ID_RE.fullmatch(source_id) or not title:
        return None
    location = as_str(r.get("cityStateCountry")) or as_str(r.get("location"))
    if _junk_title(title, r, location):
        return None
    url = f"https://{host}/{locale}/job/{source_id}/{_slug(title)}"
    return Job(
        job_id=Job.make_id(company.company_id, AtsType.PHENOM.value, source_id),
        company_id=company.company_id,
        source=AtsType.PHENOM.value,
        source_job_id=source_id,
        title=title,
        location=location,
        remote=infer_remote(f"{location} {as_str(r.get('RemoteType'))}".strip(), title),
        url=url,
        apply_url=url,
        posted_at=iso_date(r.get("postedDate")),
        department=as_str(r.get("category")),
        employment_type=as_str(r.get("type")),
        location_scope=CANADA_FACET,
    )


def _junk_title(title: str, r: dict, location: str) -> bool:
    low = title.lower()
    if low.startswith("showing ") or _COUNT_TITLE_RE.search(title):
        return True
    places = {as_str(r.get(k)).lower() for k in ("city", "state", "country", "cityState", "cityStateCountry")}
    return low in places - {""}


def _job_detail(page_html: str) -> dict:
    """``jobDetail.data.job`` from the page's ``phApp.ddo = {...}`` script, or {}."""
    m = re.search(r"phApp\.ddo\s*=\s*", page_html)
    if not m:
        return {}
    try:
        obj, _ = json.JSONDecoder().raw_decode(page_html[m.end():])
    except ValueError:
        return {}
    job = (((obj.get("jobDetail") or {}).get("data") or {}).get("job")) if isinstance(obj, dict) else None
    return job if isinstance(job, dict) else {}


_PATH_LOCALE_RE = re.compile(r"^/([A-Za-z0-9]{2,10})/([A-Za-z]{2,3}(?:[_-][A-Za-z]{2,4})?)(?:/|$)")
_REFNUM_PAGE_RE = re.compile(r'"refNum"\s*:\s*"([A-Za-z0-9_-]{1,60})"')


def config_from_url(url: str) -> dict | None:
    """Phenom sites live on each company's own domain, so a URL alone never identifies the system."""
    return None


def detect_config(html_text: str, final_url: str) -> dict | None:
    """ats_config for a Phenom career page (``phApp`` / phenompeople markers), else None. No network."""
    if not html_text or ("phApp" not in html_text and "phenompeople" not in html_text.lower()):
        return None
    if "phApp.ddo" not in html_text and "cdn.phenompeople.com" not in html_text.lower():
        return None
    try:
        parts = urlsplit(final_url)
    except ValueError:
        return None
    host = (parts.hostname or "").lower()
    if parts.scheme != "https" or not _HOST_RE.fullmatch(host):
        return None
    m = _PATH_LOCALE_RE.match(parts.path)
    if not m:
        return None
    config = {"host": host, "locale": f"{m.group(1).lower()}/{m.group(2).lower()}"}
    ref = _REFNUM_PAGE_RE.search(html_text)
    if ref:
        config["refnum"] = ref.group(1)
    return config
