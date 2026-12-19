"""Lever postings API adapter (public). Returns a JSON list, not an object.

Lever gives a real ``workplaceType`` flag, so we only guess remote status from
text when it is "unspecified". ``createdAt`` is epoch milliseconds.
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone

from ..models import AtsType, Company, Job, Remote
from ..net import HttpClient
from ..textutil import html_to_text, infer_remote, normalize_whitespace
from ._common import as_str, config_value, get_json
from .base import FetchError, FetchResult, malformed_partial

log = logging.getLogger(__name__)

HOSTS = {"": "api.lever.co", "us": "api.lever.co", "eu": "api.eu.lever.co"}
_WORKPLACE = {"remote": Remote.REMOTE, "hybrid": Remote.HYBRID, "onsite": Remote.ONSITE}


class LeverFetcher:
    ats_type = AtsType.LEVER

    def fetch(self, company: Company, http: HttpClient, *, search_terms: list[str]) -> list[Job]:
        token = config_value(company, "token")
        region = as_str(company.ats_config.get("region")).lower()
        if region not in HOSTS:  # never build a host from config text
            raise FetchError(f"{company.company_id}: unsupported lever region {region!r}")
        url = f"https://{HOSTS[region]}/v0/postings/{token}?mode=json"
        data = get_json(http, url, what=f"lever {token}")
        if not isinstance(data, list):
            raise FetchError(f"lever {token}: unexpected response shape (expected a list)")
        jobs = [j for r in data if isinstance(r, dict) and (j := _to_job(company, r))]
        skipped = len(data) - len(jobs)
        log.info("lever %s: %d jobs", token, len(jobs))
        return FetchResult(jobs, partial=malformed_partial(skipped), note=f"{skipped} malformed records skipped" if skipped else "")


def _to_job(company: Company, r: dict) -> Job | None:
    source_id, title = as_str(r.get("id")), as_str(r.get("text"))
    if not source_id or not title:
        log.warning("lever %s: skipping posting without id/title", company.company_id)
        return None
    cats = r.get("categories") if isinstance(r.get("categories"), dict) else {}
    location = _location(cats)
    remote = _WORKPLACE.get(as_str(r.get("workplaceType")).lower()) or infer_remote(location, title)
    hosted = as_str(r.get("hostedUrl"))
    return Job(
        job_id=Job.make_id(company.company_id, AtsType.LEVER.value, source_id),
        company_id=company.company_id,
        source=AtsType.LEVER.value,
        source_job_id=source_id,
        title=title,
        location=location,
        remote=remote,
        url=hosted,
        apply_url=as_str(r.get("applyUrl")) or hosted,
        posted_at=_epoch_ms_to_iso(r.get("createdAt")),
        description_text=_description(r),
        department=as_str(cats.get("team")) or as_str(cats.get("department")),
        employment_type=as_str(cats.get("commitment")),
    )


def _location(cats: dict) -> str:
    """Primary location first, then any others, so a location filter sees all of them."""
    names = [as_str(cats.get("location"))]
    extra = cats.get("allLocations")
    if isinstance(extra, list):
        names += [as_str(x) for x in extra]
    unique = list(dict.fromkeys(n for n in names if n))
    return "; ".join(unique)


def _description(r: dict) -> str:
    parts = [as_str(r.get("descriptionPlain")) or html_to_text(as_str(r.get("description")))]
    for item in r.get("lists") or []:
        if isinstance(item, dict):
            parts.append(f"\n\n{as_str(item.get('text'))}:\n{html_to_text(as_str(item.get('content')))}")
    parts.append(as_str(r.get("additionalPlain")) or html_to_text(as_str(r.get("additional"))))
    return normalize_whitespace("\n".join(p for p in parts if p))


def _epoch_ms_to_iso(value: object) -> str:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return ""
    try:
        return datetime.fromtimestamp(value / 1000, tz=timezone.utc).isoformat(timespec="seconds")
    except (OverflowError, OSError, ValueError):
        return ""
