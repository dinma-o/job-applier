"""Oracle Recruiting Cloud (HCM "Candidate Experience") adapter, via the public REST API the careers site calls.

``GET https://{host}/hcmRestApi/resources/latest/recruitingCEJobRequisitions?...finder=findReqs;siteNumber={site},...``
Verified live (2026-12): one item carries ``TotalJobsCount``, the ``locationsFacet`` (country entries such as
{"Name": "Canada", "Id": ...}) and ``requisitionList`` (the page). ``locationId=<country id>`` filters server-side
(it also matches jobs that list Canada as a secondary location), ``limit`` is 25 per page, ``offset`` pages.
The facet only lists the largest locations, so when Canada is missing from it a ``location=Canada`` search is used to
make the facet show it. The list has a short description only; ``enrich`` fetches the full text of one job.

ats_config: ``host`` (``<tenant>.fa.<dc>.oraclecloud.com``), ``site`` (``CX_1``, ``CX_2001``...), optional
``public_host`` (a custom careers domain, used only to build the human posting URL).
"""

from __future__ import annotations

import dataclasses
import logging
import re
import time
from typing import Any
from urllib.parse import quote, urlsplit

from ..models import AtsType, Company, Job, Remote
from ..net import HttpClient
from ..textutil import html_to_text, infer_remote
from ._common import as_str, config_value, get_json, iso_date
from .base import FetchError, FetchResult, malformed_partial

log = logging.getLogger(__name__)

CANADA_FACET = "canada_facet"  # == pipeline.filter.CANADA_FACET (kept local: fetchers do not import the pipeline)
PAGE_SIZE = 25
MAX_PAGES = 20  # 500 Canadian postings; more is reported as a partial list
RETRY_BACKOFF = 2.0  # seconds before the one retry of a failed page
_sleep = time.sleep  # tests replace this

_HOST_RE = re.compile(r"^(?=.{1,200}$)[a-z0-9]([a-z0-9-]*[a-z0-9])?(\.[a-z0-9]([a-z0-9-]*[a-z0-9])?)*\.oraclecloud\.com$")
_PUBLIC_HOST_RE = re.compile(r"^(?=.{1,200}$)[a-z0-9]([a-z0-9-]*[a-z0-9])?(\.[a-z0-9]([a-z0-9-]*[a-z0-9])?)+$")
_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,40}$")
_JUNK_TITLE_RE = re.compile(r"^(showing \d+|\d+ (jobs?|results?|locations?))\b|^\W*$", re.IGNORECASE)

_LIST = ("https://{host}/hcmRestApi/resources/latest/recruitingCEJobRequisitions?onlyData=true"
         "&expand=requisitionList.secondaryLocations&finder=findReqs;siteNumber={site},facetsList=LOCATIONS,"
         "limit={limit},offset={offset}{extra}")
_DETAIL = ("https://{host}/hcmRestApi/resources/latest/recruitingCEJobRequisitionDetails?expand=all&onlyData=true"
           "&finder=ById;Id=%22{id}%22,siteNumber={site}")


def _config(company: Company) -> tuple[str, str, str]:
    host = as_str(company.ats_config.get("host")).lower()
    if not _HOST_RE.fullmatch(host):
        raise FetchError(f"{company.company_id}: invalid oracle_hcm host {host!r}")
    public = as_str(company.ats_config.get("public_host")).lower()
    if public and not _PUBLIC_HOST_RE.fullmatch(public):
        raise FetchError(f"{company.company_id}: invalid oracle_hcm public_host {public!r}")
    return host, config_value(company, "site"), public or host


def _post_url(host: str, public_host: str, site: str, source_id: str) -> str:
    if public_host != host:  # custom domain: /en/sites/{site}/job/{id}
        return f"https://{public_host}/en/sites/{site}/job/{source_id}"
    return f"https://{host}/hcmUI/CandidateExperience/en/sites/{site}/job/{source_id}"


def _item(data: Any, what: str) -> dict:
    items = data.get("items") if isinstance(data, dict) else None
    if not isinstance(items, list) or not items or not isinstance(items[0], dict):
        raise FetchError(f"{what}: unexpected response shape (no 'items')")
    return items[0]


def _canada_id(item: dict) -> int | str | None:
    for f in item.get("locationsFacet") or []:
        if isinstance(f, dict) and as_str(f.get("Name")).lower() == "canada" and f.get("Id") not in (None, ""):
            return f["Id"]
    return None


class OracleHcmFetcher:
    ats_type = AtsType.ORACLE_HCM

    def fetch(self, company: Company, http: HttpClient, *, search_terms: list[str]) -> list[Job]:
        host, site, public_host = _config(company)
        label = f"oracle_hcm {host} {site}"

        def page(extra: str, offset: int, limit: int = PAGE_SIZE) -> dict:
            url = _LIST.format(host=host, site=site, limit=limit, offset=offset, extra=extra)
            return _item(get_json(http, url, what=label), label)

        probe = page("", 0, 1)
        loc_id = _canada_id(probe)
        if loc_id is None:  # not among the largest locations: a location search makes the facet show it
            probe = page(",location=Canada", 0, 1)
            loc_id = _canada_id(probe)
        if loc_id is None:
            if int(probe.get("TotalJobsCount") or 0) == 0:
                return FetchResult([], note="no Canada jobs")
            raise FetchError(f"{label}: no Canada location id in the facet")
        extra = f",locationId={loc_id},sortBy=POSTING_DATES_DESC"

        by_id: dict[str, Job] = {}
        skipped = 0
        partial, note = False, ""
        total = None
        for n in range(MAX_PAGES):
            offset = n * PAGE_SIZE
            try:
                item = page(extra, offset)
            except FetchError as e:
                _sleep(RETRY_BACKOFF)
                try:
                    item = page(extra, offset)
                except FetchError as e2:
                    if n == 0:
                        raise e2
                    log.warning("%s: page %d failed twice (%s); keeping %d jobs", label, n, e2, len(by_id))
                    partial, note = True, f"page {n} failed: {e2}"
                    break
            reqs = item.get("requisitionList")
            if not isinstance(reqs, list):
                raise FetchError(f"{label}: unexpected response shape (no 'requisitionList')")
            total = int(item.get("TotalJobsCount") or 0)
            for r in reqs:
                job = _to_job(company, host, public_host, site, r) if isinstance(r, dict) else None
                if job:
                    by_id.setdefault(job.source_job_id, job)
                else:
                    skipped += 1
            if not reqs or offset + len(reqs) >= total:
                break
        else:
            partial, note = True, f"page cap ({MAX_PAGES}) hit"
        log.info("oracle_hcm %s: %d jobs%s", host, len(by_id), " (partial)" if partial else "")
        if skipped and not note:
            note = f"{skipped} records skipped"
        return FetchResult(by_id.values(), partial=partial or malformed_partial(skipped), note=note)

    def enrich(self, job: Job, company: Company, http: HttpClient) -> Job:
        host, site, _ = _config(company)
        if not _ID_RE.fullmatch(job.source_job_id):
            raise FetchError(f"oracle_hcm {host}: unsafe job id {job.source_job_id!r}")
        url = _DETAIL.format(host=host, site=site, id=quote(job.source_job_id))
        d = _item(get_json(http, url, what=f"oracle_hcm {host} detail {job.source_job_id}"), "oracle_hcm detail")
        parts = [as_str(d.get(k)) for k in ("ExternalDescriptionStr", "ExternalResponsibilitiesStr", "ExternalQualificationsStr")]
        text = html_to_text("\n".join(p for p in parts if p)) or job.description_text
        return dataclasses.replace(
            job,
            description_text=text,
            employment_type=as_str(d.get("JobSchedule")) if as_str(d.get("JobSchedule")).lower() != "none" else job.employment_type,
            department=as_str(d.get("Category")) or job.department,
            closes_at=iso_date(d.get("ExternalPostedEndDate")) or job.closes_at,
        )


def _location(r: dict) -> str:
    primary = as_str(r.get("PrimaryLocation"))
    if as_str(r.get("PrimaryLocationCountry")).upper() == "CA":
        return primary
    for s in r.get("secondaryLocations") or []:  # found via Canada as a secondary location
        name = as_str(s.get("Name")) if isinstance(s, dict) else ""
        if "canada" in name.lower():
            return name
    return primary


_REMOTE = {"remote": Remote.REMOTE, "hybrid": Remote.HYBRID, "onsite": Remote.ONSITE, "on-site": Remote.ONSITE}


def _to_job(company: Company, host: str, public_host: str, site: str, r: dict) -> Job | None:
    source_id, title = as_str(r.get("Id")), as_str(r.get("Title"))
    if not _ID_RE.fullmatch(source_id) or not title or _JUNK_TITLE_RE.search(title):
        return None
    location = _location(r)
    remote = _REMOTE.get(as_str(r.get("WorkplaceType")).lower()) or infer_remote(location, title)
    url = _post_url(host, public_host, site, source_id)
    return Job(
        job_id=Job.make_id(company.company_id, AtsType.ORACLE_HCM.value, source_id),
        company_id=company.company_id,
        source=AtsType.ORACLE_HCM.value,
        source_job_id=source_id,
        title=title,
        location=location,
        remote=remote,
        url=url,
        apply_url=url,
        posted_at=iso_date(r.get("PostedDate")),
        description_text=html_to_text(as_str(r.get("ShortDescriptionStr"))),
        department=as_str(r.get("JobFamily")),
        location_scope=CANADA_FACET,
        closes_at=iso_date(r.get("PostingEndDate")),
    )


_URL_SITE_RE = re.compile(r"^/(?:hcmUI/CandidateExperience/)?(?:[a-z]{2}(?:-[A-Za-z]{2})?/)?sites/(CX_[A-Za-z0-9_]{1,40})(?:/|$)")
_HOST_IN_HTML_RE = re.compile(r"https?://([a-z0-9-]+(?:\.[a-z0-9-]+)*\.oraclecloud\.com)(?::\d+)?", re.IGNORECASE)
_SITE_IN_HTML_RE = re.compile(r"""(?:data-sitenumber\s*=\s*["']|siteNumber\s*[=:]\s*["']?|/sites/)(CX_[A-Za-z0-9_]{1,40})""", re.IGNORECASE)
_VANITY_RE = re.compile(r"""data-vanitybaseurl\s*=\s*["']https?://([^/"':]+)""", re.IGNORECASE)


def config_from_url(url: str) -> dict | None:
    """ats_config from a candidate-experience URL on an oraclecloud.com host; None for anything else."""
    try:
        parts = urlsplit(url)
    except ValueError:
        return None
    host = (parts.hostname or "").lower()
    m = _URL_SITE_RE.match(parts.path)
    if parts.scheme not in ("http", "https") or not m or not _HOST_RE.fullmatch(host):
        return None
    return {"host": host, "site": m.group(1)}


def detect_config(html_text: str, final_url: str) -> dict | None:
    """ats_config for a careers page that fronts an Oracle Recruiting Cloud site (own or custom domain), else None."""
    direct = config_from_url(final_url)
    if direct:
        return direct
    text = html_text or ""
    host_m = _HOST_IN_HTML_RE.search(text)
    if not host_m or not _HOST_RE.fullmatch(host_m.group(1).lower()):
        return None
    host = host_m.group(1).lower()
    try:
        parts = urlsplit(final_url)
    except ValueError:
        parts = urlsplit("")
    site_m = _URL_SITE_RE.match(parts.path or "")
    site = site_m.group(1) if site_m else None
    if not site:
        # prefer a site named in a link to this very host
        m = re.search(re.escape(host) + r"[^\"'\s<>]*?/sites/(CX_[A-Za-z0-9_]{1,40})", text, re.IGNORECASE)
        s = m or _SITE_IN_HTML_RE.search(text)
        site = s.group(1) if s else None
    if not site:
        return None
    cfg = {"host": host, "site": site}
    public = (parts.hostname or "").lower()
    vanity = _VANITY_RE.search(text)
    if site_m and public and not public.endswith(".oraclecloud.com") and _PUBLIC_HOST_RE.fullmatch(public):
        cfg["public_host"] = public
    elif vanity and _PUBLIC_HOST_RE.fullmatch(vanity.group(1).lower()):
        cfg["public_host"] = vanity.group(1).lower()
    return cfg
