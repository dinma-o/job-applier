"""Recognize which applicant tracking system (ATS) a careers URL or page uses.

Pure functions, no network. The returned ``ats_config`` values are later spliced
into API URLs by the fetchers, so every token is validated against a strict
pattern here (``^[A-Za-z0-9._-]{1,100}$``); anything else yields UNKNOWN rather
than letting odd characters reach a request URL.
"""

from __future__ import annotations

import html
import re
from collections import Counter
from urllib.parse import parse_qs, urlsplit

from ..models import AtsType

MAX_HTML_CHARS = 3 * 1024 * 1024
_TOKEN_RE = re.compile(r"^[A-Za-z0-9._-]{1,100}$")
_LOCALE_RE = re.compile(r"^[a-z]{2}-[A-Za-z]{2,4}$")  # en-US, fr-CA (hyphen required: "hr" may be a site)
_WORKDAY_HOST_RE = re.compile(r"^([a-z0-9-]+)\.(wd\d+)\.myworkdayjobs\.com$")
_WORKDAYSITE_HOST_RE = re.compile(r"^(?:([a-z0-9-]+)\.)?(wd\d+)\.myworkdaysite\.com$")
_WORKDAY_NON_SITES = {"job", "jobs", "details", "login", "apply", "wday", "userhome", "account"}

# Known ATS hosts we cannot fetch from. Matched on a dot boundary and only for
# subdomains (company.icims.com), so a vendor's own marketing site is not a hit.
_OTHER_ATS_SUFFIXES = (
    "icims.com", "taleo.net", "successfactors.com", "successfactors.eu", "jobvite.com",
    "bamboohr.com", "recruitee.com", "teamtailor.com", "breezy.hr", "applytojob.com",
    "personio.de", "personio.com", "eightfold.ai", "avature.net",
)

Detection = tuple[AtsType, dict[str, str]]
_UNKNOWN: Detection = (AtsType.UNKNOWN, {})


def _tok(value: str | None) -> str | None:
    return value if value and _TOKEN_RE.match(value) else None


def _segments(path: str) -> list[str]:
    return [s for s in path.split("/") if s]


def detect_from_url(url: str) -> Detection:
    """Classify one URL. Returns (AtsType.UNKNOWN, {}) when nothing matches."""
    try:
        parts = urlsplit(url.strip())
        host = (parts.hostname or "").lower()
    except ValueError:
        return _UNKNOWN
    if parts.scheme not in ("http", "https") or not host:
        return _UNKNOWN
    segs = _segments(parts.path)

    if host in ("boards.greenhouse.io", "job-boards.greenhouse.io"):
        if segs and segs[0] == "embed":  # embed/job_board?for=TOKEN, embed/job_board/js?for=TOKEN
            token = _tok((parse_qs(parts.query).get("for") or [None])[0])
        else:
            token = _tok(segs[0]) if segs else None
        return (AtsType.GREENHOUSE, {"token": token}) if token else _UNKNOWN
    if host == "boards-api.greenhouse.io":
        token = _tok(segs[2]) if len(segs) >= 3 and segs[:2] == ["v1", "boards"] else None
        return (AtsType.GREENHOUSE, {"token": token}) if token else _UNKNOWN

    if host in ("jobs.lever.co", "jobs.eu.lever.co"):
        token = _tok(segs[0]) if segs else None
    elif host in ("api.lever.co", "api.eu.lever.co"):
        token = _tok(segs[2]) if len(segs) >= 3 and segs[:2] == ["v0", "postings"] else None
    else:
        token = None
    if host.endswith(".lever.co"):
        if not token:
            return _UNKNOWN
        cfg = {"token": token}
        if ".eu." in host:
            cfg["region"] = "eu"
        return AtsType.LEVER, cfg

    if host == "jobs.ashbyhq.com":
        token = _tok(segs[0]) if segs else None
        return (AtsType.ASHBY, {"token": token}) if token else _UNKNOWN
    if host == "api.ashbyhq.com":
        ok = len(segs) >= 3 and segs[:2] == ["posting-api", "job-board"]
        token = _tok(segs[2]) if ok else None
        return (AtsType.ASHBY, {"token": token}) if token else _UNKNOWN

    if m := _WORKDAY_HOST_RE.match(host):
        return _workday(host, m.group(1), segs)
    if _WORKDAYSITE_HOST_RE.match(host):
        return _workdaysite(host, segs)

    if host in ("jobs.smartrecruiters.com", "careers.smartrecruiters.com"):
        token = _tok(segs[0]) if segs else None
        return (AtsType.SMARTRECRUITERS, {"token": token}) if token else _UNKNOWN
    if host == "apply.workable.com":
        if segs[:3] == ["api", "v3", "accounts"] and len(segs) >= 4:
            token = _tok(segs[3])
        else:
            token = _tok(segs[0]) if segs and segs[0] != "api" else None
        return (AtsType.WORKABLE, {"token": token}) if token else _UNKNOWN

    from ..fetchers.systems import from_url as _system_from_url  # A117: Eightfold, Oracle HCM, UltiPro, Collage...

    if hit := _system_from_url(url):
        return hit
    return _other_ats(host, parts.path)


def _workday(host: str, tenant: str, segs: list[str]) -> Detection:
    if segs and _LOCALE_RE.match(segs[0]):
        segs = segs[1:]
    site = segs[0] if segs else ""
    if site.lower() in _WORKDAY_NON_SITES:
        return _UNKNOWN
    if _tok(tenant) and _tok(site):
        return AtsType.WORKDAY, {"host": host, "tenant": tenant, "site": site}
    return _UNKNOWN


def _workdaysite(host: str, segs: list[str]) -> Detection:
    # https://wd3.myworkdaysite.com/[xx-XX/]recruiting/{tenant}/{site}
    if segs and _LOCALE_RE.match(segs[0]):
        segs = segs[1:]
    if len(segs) >= 3 and segs[0].lower() == "recruiting" and _tok(segs[1]) and _tok(segs[2]):
        return AtsType.WORKDAY, {"host": host, "tenant": segs[1], "site": segs[2]}
    return _UNKNOWN


def _other_ats(host: str, path: str) -> Detection:
    if host == "ats.rippling.com":
        return AtsType.OTHER_ATS, {"host": host}
    if host.endswith(".oraclecloud.com") and re.search(r"hcmui/candidateexperience", path, re.I):
        return AtsType.OTHER_ATS, {"host": host}
    for suffix in _OTHER_ATS_SUFFIXES:
        if host.endswith("." + suffix) and host != "www." + suffix:
            return AtsType.OTHER_ATS, {"host": host}
    return _UNKNOWN


# ---------------------------------------------------------------------------- html

# Any absolute or protocol-relative URL; detect_from_url decides what is an ATS.
_URL_RE = re.compile(r"(?:https?:)?//[A-Za-z0-9.-]+\.[A-Za-z]{2,}(?::\d+)?(?:[/?#][^\s\"'<>\\)]*)?")
_JSONLD_RE = re.compile(
    r"<script[^>]+type\s*=\s*[\"']application/ld\+json[\"'][^>]*>(.*?)</script>", re.I | re.S
)


def _rank(ats: AtsType) -> int:
    if ats in (AtsType.GREENHOUSE, AtsType.LEVER, AtsType.ASHBY, AtsType.WORKDAY) or ats in _system_types():
        return 0
    return 2 if ats == AtsType.OTHER_ATS else 1


def _system_types():
    from ..fetchers.systems import TYPES

    return TYPES


def detect_from_html(html_text: str, base_url: str) -> Detection:
    """Find an ATS embedded in a page (iframe/script/link URLs).

    Returns the most frequent hit, preferring fetchable ATSs over OTHER_ATS. With no
    hit but a JSON-LD JobPosting block, returns (NONE, {"jsonld": "1"}); otherwise
    (NONE, {}). ``base_url`` only supplies the scheme for protocol-relative URLs.
    """
    text = html_text[:MAX_HTML_CHARS].replace("\\/", "/")  # JSON-escaped URLs in inline scripts
    scheme = urlsplit(base_url).scheme if urlsplit(base_url).scheme in ("http", "https") else "https"
    hits: Counter[tuple[AtsType, tuple[tuple[str, str], ...]]] = Counter()
    first_seen: dict[tuple[AtsType, tuple[tuple[str, str], ...]], int] = {}
    for m in _URL_RE.finditer(text):
        url = html.unescape(m.group(0))
        if url.startswith("//"):
            url = f"{scheme}:{url}"
        ats, cfg = detect_from_url(url)
        if ats == AtsType.UNKNOWN:
            continue
        key = (ats, tuple(sorted(cfg.items())))
        hits[key] += 1
        first_seen.setdefault(key, m.start())
    if hits:
        best = min(hits, key=lambda k: (_rank(k[0]), -hits[k], first_seen[k]))
        return best[0], dict(best[1])
    for m in _JSONLD_RE.finditer(text):
        if "JobPosting" in m.group(1):
            return AtsType.NONE, {"jsonld": "1"}
    return AtsType.NONE, {}
