"""Dayforce HCM candidate portals (https://jobs.dayforcehcm.com/{locale}/{tenant}/{site}).

The portal is a Next.js app that calls ``POST /api/geo/{tenant}/jobposting/search`` (verified live 2026-12).
The call needs a NextAuth double-submit CSRF pair: ``GET /api/auth/csrf`` returns ``{"csrfToken": ...}`` and sets
the cookie ``__Host-next-auth.csrf-token``; the POST then sends both the ``X-CSRF-TOKEN`` header and that cookie.

The search returns 25 postings per page (``paginationStart`` is a row offset, ``maxCount`` the total) with the full
description HTML, so no enrichment is needed. There is no country filter (a ``locationString`` of "Canada" is
rejected with HTTP 400), so the whole board is paged (capped) and non-Canadian jobs are dropped later by the pipeline.
"""

from __future__ import annotations

import logging
import re
import time
import urllib.parse

from ..models import AtsType, Company, Job
from ..net import HttpClient, HttpError
from ..textutil import html_to_text, infer_remote
from ._common import as_str, config_value, iso_date
from .base import FetchError, FetchResult, malformed_partial

log = logging.getLogger(__name__)

HOST = "jobs.dayforcehcm.com"
PAGE_SIZE = 25
MAX_PAGES = 40  # 1000 postings
RETRY_PAUSE = 1.0
DEFAULT_LOCALE = "en-CA"
_LOCALE_RE = re.compile(r"^[a-z]{2}-[A-Z]{2}$")
_URL_RE = re.compile(r"^/(?P<locale>[a-z]{2}-[A-Za-z]{2})/(?P<tenant>[A-Za-z0-9._-]{1,100})/(?P<site>[A-Za-z0-9._-]{1,100})(?:/|$)")
_CSRF_COOKIE = "__Host-next-auth.csrf-token"
_COUNTRIES = {"CA": "Canada", "US": "United States"}

_sleep = time.sleep


class DayforceFetcher:
    ats_type = AtsType.DAYFORCE

    def fetch(self, company: Company, http: HttpClient, *, search_terms: list[str]) -> list[Job]:
        tenant, site = config_value(company, "tenant"), config_value(company, "site")
        locale = as_str(company.ats_config.get("locale")) or DEFAULT_LOCALE
        if not _LOCALE_RE.fullmatch(locale):
            raise FetchError(f"{company.company_id}: invalid ats_config['locale']")
        label = f"dayforce {tenant}"
        csrf = _csrf(http, label)
        api = f"https://{HOST}/api/geo/{tenant}/jobposting/search"
        jobs: dict[str, Job] = {}
        skipped = 0
        partial, note = False, ""
        total: int | None = None
        for page in range(MAX_PAGES):
            body = {"clientNamespace": tenant, "jobBoardCode": site, "cultureCode": locale,
                    "paginationStart": page * PAGE_SIZE, "distanceUnit": 0, "exactLocationOnly": False}
            try:
                data = _post(http, api, body, csrf, label)
            except FetchError as e:
                if page == 0:
                    raise
                partial, note = True, f"page {page} failed: {e}"
                log.warning("%s: %s", label, note)
                break
            raw = data.get("jobPostings") if isinstance(data, dict) else None
            if not isinstance(raw, list):
                raise FetchError(f"{label}: unexpected response shape (no 'jobPostings' list)")
            if isinstance(data.get("maxCount"), int):
                total = data["maxCount"]
            for item in raw:
                job = _to_job(company, tenant, site, locale, item)
                if job is None:
                    skipped += 1
                else:
                    jobs.setdefault(job.source_job_id, job)
            if len(raw) < PAGE_SIZE or (total is not None and (page + 1) * PAGE_SIZE >= total):
                break
            if page == MAX_PAGES - 1:
                partial, note = True, f"page cap {MAX_PAGES} reached"
        if total is not None and len(jobs) + skipped < total and not partial:
            partial, note = True, f"read {len(jobs)} of {total} postings"
        log.info("%s: %d jobs%s", label, len(jobs), " (partial)" if partial else "")
        return FetchResult(jobs.values(), partial=partial or malformed_partial(skipped), note=note)


def _csrf(http, label: str) -> dict[str, str]:
    """Headers that satisfy the portal's CSRF check (token header + the matching cookie)."""
    err: Exception | None = None
    for attempt in range(2):
        if attempt:
            _sleep(RETRY_PAUSE)
        try:
            resp = http.get(f"https://{HOST}/api/auth/csrf")
            resp.raise_for_status()
            data = resp.json()
            token = as_str(data.get("csrfToken")) if isinstance(data, dict) else ""
        except HttpError as e:
            err = e
            continue
        except ValueError as e:
            err = FetchError(f"csrf response is not valid JSON ({e})")
            continue
        cookie = ""
        for part in (resp.headers or {}).get("set-cookie", "").split("\n"):
            pair = part.split(";", 1)[0].strip()
            if pair.startswith(_CSRF_COOKIE + "="):
                cookie = pair
        if token and cookie:
            return {"X-CSRF-TOKEN": token, "Cookie": cookie}
        err = FetchError("no CSRF token/cookie in the response")
    raise FetchError(f"{label}: {err}") from err


def _post(http, url: str, body: dict, headers: dict[str, str], label: str):
    err: Exception | None = None
    for attempt in range(2):
        if attempt:
            _sleep(RETRY_PAUSE)
        try:
            resp = http.post_json(url, body, headers=headers)
            resp.raise_for_status()
            return resp.json()
        except HttpError as e:
            err = e
        except ValueError as e:
            err = FetchError(f"response is not valid JSON ({e})")
    raise FetchError(f"{label}: {err}") from err


def _location(item: dict) -> str:
    places: list[str] = []
    locs = item.get("postingLocations")
    for loc in locs if isinstance(locs, list) else []:
        if not isinstance(loc, dict):
            continue
        city, state = as_str(loc.get("cityName")), as_str(loc.get("stateCode"))
        country = _COUNTRIES.get(as_str(loc.get("isoCountryCode")).upper(), as_str(loc.get("isoCountryCode")))
        text = ", ".join(p for p in (city, state, country) if p)
        if not text:
            text = as_str(loc.get("formattedAddress"))
        if text and text not in places:
            places.append(text)
    return "; ".join(places)


def _to_job(company: Company, tenant: str, site: str, locale: str, item) -> Job | None:
    if not isinstance(item, dict):
        return None
    source_id, title = as_str(item.get("jobPostingId")), " ".join(as_str(item.get("jobTitle")).split())
    if not re.fullmatch(r"\d+", source_id) or len(title) < 3:
        return None
    url = f"https://{HOST}/{locale}/{tenant}/{site}/jobs/{source_id}"
    location = _location(item)
    return Job(
        job_id=Job.make_id(company.company_id, AtsType.DAYFORCE.value, source_id),
        company_id=company.company_id,
        source=AtsType.DAYFORCE.value,
        source_job_id=source_id,
        title=title,
        location=location,
        remote=infer_remote(location, title),
        url=url,
        apply_url=url,
        posted_at=iso_date(item.get("postingStartTimestampUTC")),
        description_text=html_to_text(as_str(item.get("jobDescription"))),
        closes_at="" if item.get("isEvergreen") else iso_date(item.get("postingExpiryTimestampUTC")),
    )


def config_from_url(url: str) -> dict | None:
    """``https://jobs.dayforcehcm.com/<locale>/<tenant>/<site>[/...]`` -> ``{"tenant", "site", "locale"}``."""
    try:
        parts = urllib.parse.urlsplit(url or "")
    except ValueError:
        return None
    if parts.scheme not in ("http", "https") or (parts.hostname or "").lower() != HOST:
        return None
    m = _URL_RE.match(parts.path)
    if not m:
        return None
    loc = m["locale"]
    return {"tenant": m["tenant"], "site": m["site"], "locale": f"{loc[:2].lower()}-{loc[3:].upper()}"}


_LINK_RE = re.compile(r"https?://jobs\.dayforcehcm\.com/[A-Za-z0-9._~%/-]+", re.I)


def detect_config(html_text: str, final_url: str) -> dict | None:
    """The config of the first jobs.dayforcehcm.com portal link in the page (or the page itself)."""
    if cfg := config_from_url(final_url):
        return cfg
    for m in _LINK_RE.finditer(html_text if isinstance(html_text, str) else ""):
        if cfg := config_from_url(m.group(0)):
            return cfg
    return None
