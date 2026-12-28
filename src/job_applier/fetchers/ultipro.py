"""UKG / UltiPro Recruiting job-board adapter (recruiting.ultipro.ca / .com / recruiting2.ultipro.com).

The board page is a JS app over a public JSON endpoint:
``POST https://{host}/{tenant}/JobBoard/{board}/JobBoardView/LoadSearchResults`` returns ``opportunities``
(Title, Id, Locations[].Address, PostedDate, BriefDescription) and ``totalCount``, 50 at a time.
The only server-side location filter is per physical-location id, not per country, so the whole board is
paged (capped) and postings located only outside Canada are dropped here. The full description is a
detail-page read (``OpportunityDetail``) done by ``enrich`` for jobs that survived the filters.

Config: ``{"host": "recruiting.ultipro.ca", "tenant": "MAC5000MCDW", "board": "<uuid>"}``.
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

PAGE_SIZE = 50
MAX_PAGES = 60  # 3000 postings; more than that is reported as a partial list
RETRY_DELAY = 1.5  # seconds before the one retry of a failed page

_HOST_RE = re.compile(r"^recruiting\d?\.ultipro\.(ca|com)$")
_TENANT_RE = re.compile(r"^[A-Za-z0-9]{1,40}$")
_UUID_RE = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")
_BOARD_PATH_RE = re.compile(r"/([A-Za-z0-9]{1,40})/JobBoard/([0-9a-fA-F-]{36})(?:/|$)", re.I)
_URL_IN_HTML_RE = re.compile(r"https?://recruiting\d?\.ultipro\.(?:ca|com)/[A-Za-z0-9]{1,40}/JobBoard/[0-9a-fA-F-]{36}", re.I)
_DETAIL_MARK = "CandidateOpportunityDetail("
_JUNK_TITLE_RE = re.compile(r"^(showing\s+\d+\s+locations?|\d+\s+locations?|view (all )?(jobs|locations?)|search.*)$", re.I)

_MATCH_CRITERIA = {"PreferredJobs": [], "Educations": [], "LicenseAndCertifications": [], "Skills": [],
                   "hasNoLicenses": False, "SkippedSkills": []}


def _board_url(host: str, tenant: str, board: str) -> str:
    return f"https://{host}/{tenant}/JobBoard/{board}"


def config_from_url(url: str) -> dict | None:
    """ats_config for an UltiPro board or posting URL, else None."""
    try:
        parts = urlsplit(url.strip())
    except ValueError:
        return None
    host = (parts.hostname or "").lower()
    if parts.scheme not in ("http", "https") or not _HOST_RE.fullmatch(host):
        return None
    m = _BOARD_PATH_RE.match(parts.path)
    if not m or not _UUID_RE.fullmatch(m.group(2)):
        return None
    return {"host": host, "tenant": m.group(1), "board": m.group(2).lower()}


def detect_config(html_text: str, final_url: str) -> dict | None:
    """ats_config when the final URL, or a link/iframe in the page, is an UltiPro board."""
    if cfg := config_from_url(final_url or ""):
        return cfg
    m = _URL_IN_HTML_RE.search(html_text or "")
    return config_from_url(m.group(0)) if m else None


def _config(company: Company) -> tuple[str, str, str]:
    cfg = company.ats_config
    host, tenant, board = (as_str(cfg.get(k)) for k in ("host", "tenant", "board"))
    host = host.lower()
    if not _HOST_RE.fullmatch(host) or not _TENANT_RE.fullmatch(tenant) or not _UUID_RE.fullmatch(board):
        raise FetchError(f"{company.company_id}: invalid ultipro ats_config (host/tenant/board)")
    return host, tenant, board.lower()


class UltiProFetcher:
    ats_type = AtsType.ULTIPRO

    def fetch(self, company: Company, http: HttpClient, *, search_terms: list[str]) -> list[Job]:
        host, tenant, board = _config(company)
        label = f"ultipro {tenant}"
        url = f"{_board_url(host, tenant, board)}/JobBoardView/LoadSearchResults"
        raw: list[dict] = []
        partial = False
        note = ""
        total = None
        for page in range(MAX_PAGES):
            skip = page * PAGE_SIZE
            try:
                data = _load_page(http, url, skip, label)
            except FetchError as e:
                if not raw:
                    raise
                log.warning("%s: page %d failed (%s); keeping %d postings", label, page, e, len(raw))
                partial, note = True, f"page {page} failed"
                break
            opps = data.get("opportunities")
            if not isinstance(opps, list):
                if not raw:
                    raise FetchError(f"{label}: unexpected response shape (no 'opportunities' list)")
                partial, note = True, f"page {page} malformed"
                break
            if isinstance(data.get("totalCount"), int):
                total = data["totalCount"]
            raw.extend(o for o in opps if isinstance(o, dict))
            if len(opps) < PAGE_SIZE or (total is not None and skip + PAGE_SIZE >= total):
                break
        else:
            partial, note = True, f"{MAX_PAGES}-page cap reached"
        jobs: list[Job] = []
        skipped = 0
        for r in raw:
            job = _to_job(company, host, tenant, board, r)
            if job is None:
                skipped += 1
            elif job is not False:
                jobs.append(job)
        log.info("%s: %d jobs (%d records read)%s", label, len(jobs), len(raw), " (partial)" if partial else "")
        return FetchResult(jobs, partial=partial or malformed_partial(skipped), note=note)

    def enrich(self, job: Job, company: Company, http: HttpClient) -> Job:
        """Fill the full description from the posting page's embedded opportunity JSON."""
        host, tenant, board = _config(company)
        try:
            resp = http.get(job.url)
            resp.raise_for_status()
            text = resp.text()
        except HttpError as e:
            raise FetchError(f"ultipro {tenant}: detail {job.source_job_id}: {e}") from e
        detail = _embedded_detail(text)
        if not detail:
            raise FetchError(f"ultipro {tenant}: detail {job.source_job_id}: no embedded opportunity data")
        desc = html_to_text(as_str(detail.get("Description")))
        locs = _location_text(detail.get("Locations"))[0] or job.location
        return dataclasses.replace(
            job, description_text=desc or job.description_text, location=locs,
            remote=infer_remote(locs, job.title), posted_at=iso_date(detail.get("PostedDate")) or job.posted_at)


def _load_page(http: HttpClient, url: str, skip: int, label: str) -> dict:
    payload = {"opportunitySearch": {
        "Top": PAGE_SIZE, "Skip": skip, "QueryString": "",
        "OrderBy": [{"Value": "postedDateDesc", "PropertyName": "PostedDate", "Ascending": False}],
        "Filters": []}, "matchCriteria": _MATCH_CRITERIA}
    last: Exception | None = None
    for attempt in range(2):  # one retry
        if attempt:
            time.sleep(RETRY_DELAY)
        try:
            resp = http.post_json(url, payload, headers={"Accept": "application/json"})
            resp.raise_for_status()
            data = resp.json()
            if not isinstance(data, dict):
                raise ValueError("not a JSON object")
            return data
        except (HttpError, ValueError) as e:
            last = e
    raise FetchError(f"{label}: {last}") from last


def _embedded_detail(page: str) -> dict | None:
    i = page.find(_DETAIL_MARK)
    if i < 0:
        return None
    try:
        obj, _ = json.JSONDecoder().raw_decode(page[i + len(_DETAIL_MARK):])
    except ValueError:
        return None
    return obj if isinstance(obj, dict) else None


def _is_canada(country: dict) -> bool:
    code, name = as_str(country.get("Code")).upper(), as_str(country.get("Name")).lower()
    return code in ("CAN", "CA") or name == "canada"


def _location_text(locations) -> tuple[str, bool | None]:
    """("City, ST, Canada; ...", in_canada) from Locations[].Address. in_canada is None with no usable address."""
    texts: list[str] = []
    flags: list[bool] = []
    for loc in locations if isinstance(locations, list) else []:
        addr = loc.get("Address") if isinstance(loc, dict) else None
        if not isinstance(addr, dict):
            continue
        state = addr.get("State") if isinstance(addr.get("State"), dict) else {}
        country = addr.get("Country") if isinstance(addr.get("Country"), dict) else {}
        parts = [as_str(addr.get("City")), as_str(state.get("Code")) or as_str(state.get("Name")),
                 as_str(country.get("Name")) or as_str(country.get("Code"))]
        text = ", ".join(p for p in parts if p)
        if text:
            texts.append(text)
            flags.append(_is_canada(country))
    if not texts:
        return "", None
    return "; ".join(dict.fromkeys(texts)), any(flags)


def _to_job(company: Company, host: str, tenant: str, board: str, r: dict):
    """A Job; None for a malformed/junk record; False for a posting located only outside Canada."""
    source_id, title = as_str(r.get("Id")), as_str(r.get("Title"))
    if not _UUID_RE.fullmatch(source_id) or not title or _JUNK_TITLE_RE.match(title):
        return None
    location, in_canada = _location_text(r.get("Locations"))
    if in_canada is False:
        return False
    url = f"{_board_url(host, tenant, board)}/OpportunityDetail?opportunityId={source_id}"
    return Job(
        job_id=Job.make_id(company.company_id, AtsType.ULTIPRO.value, source_id),
        company_id=company.company_id,
        source=AtsType.ULTIPRO.value,
        source_job_id=source_id,
        title=title,
        location=location,
        remote=infer_remote(location, title),
        url=url,
        apply_url=url,
        posted_at=iso_date(r.get("PostedDate")),
        # The list's BriefDescription is a one-line teaser: left out, so ingest reads the full text with ``enrich``
        # (the years and tech rules judged MDA's test-engineer roles on 179 characters) (A122).
        description_text="",
        department=as_str(r.get("JobCategoryName")),
        employment_type="full-time" if r.get("FullTime") is True else "",
        location_scope="",
    )
