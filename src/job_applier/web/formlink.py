"""The link the owner pastes for "Give the form link" (A114). https only; a public host; and the host must be the
company's own site or a known application-form (ATS) site. It reuses the Add company / fix-link checks, so a private,
loopback, numeric, user-info or javascript: address is refused the same way."""

from __future__ import annotations

from urllib.parse import urlsplit

from .. import checks
from ..apply.probe import _KNOWN_HOSTS

# Application sites beyond the ones the fill flow already knows by name.
_MORE_ATS = ("myworkdaysite.com", "recruitee.com", "teamtailor.com", "breezy.hr", "jazz.co", "applytojob.com",
             "ultipro.ca", "ultipro.com", "successfactors.com", "successfactors.eu", "hibob.com", "collage.co",
             "dayforcehiring.com", "oraclecloud.com", "paylocity.com", "rippling.com", "pinpointhq.com", "eightfold.ai")
ATS_SUFFIXES = tuple(dict.fromkeys(_KNOWN_HOSTS + _MORE_ATS))
_SECOND_LEVEL = {"co", "com", "org", "net", "gov", "ac", "edu"}

BAD_LINK = "That does not look like a web address. Paste the link the Apply button opens."
NOT_HTTPS = "The link must start with https://."


def _is_ats(host: str) -> bool:
    return any(host == h or host.endswith("." + h) for h in ATS_SUFFIXES)


def site_of(host: str) -> str:
    """The registrable part of a host: careers.acme.com -> acme.com, jobs.acme.co.uk -> acme.co.uk."""
    labels = [x for x in (host or "").lower().rstrip(".").split(".") if x]
    if len(labels) >= 3 and labels[-2] in _SECOND_LEVEL and len(labels[-1]) == 2:
        return ".".join(labels[-3:])
    return ".".join(labels[-2:])


def _company_sites(job, company) -> set[str]:
    urls = [getattr(job, "url", ""), getattr(job, "apply_url", "")]
    if company is not None:
        urls += [company.careers_url, company.resolved_url]
    out = set()
    for u in urls:
        h = (urlsplit(u or "").hostname or "") if u else ""
        if h and not _is_ats(h.lower()):  # a shared ATS host says nothing about the company
            out.add(site_of(h))
    return out


def check(raw: str, job, company) -> tuple[str | None, str]:
    """(url, "") when the link is acceptable, else (None, the plain reason)."""
    text = (raw or "").strip()
    if text.lower().startswith("http://"):
        return None, NOT_HTTPS
    url = checks.clean_url(text)
    if url is None:
        return None, BAD_LINK
    parts = urlsplit(url)
    if parts.scheme.lower() != "https":
        return None, NOT_HTTPS
    host = (parts.hostname or "").lower()
    if not (_is_ats(host) or site_of(host) in _company_sites(job, company)):
        return None, ("That link is not on this company's site or a known application site (Greenhouse, Lever, Ashby, Workday "
                      "and so on). Paste the link where the Apply button takes you.")
    if not checks.resolves_public(url):
        return None, BAD_LINK
    return url, ""
