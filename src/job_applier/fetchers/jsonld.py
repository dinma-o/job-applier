"""Fallback adapter for company-hosted careers pages: schema.org JobPosting JSON-LD.

Many sites embed ``<script type="application/ld+json">`` blocks describing each
posting (it feeds Google for Jobs). We read the listing page; if it has no
JobPosting data we follow a bounded number of same-host job-looking links and
read those. Everything on the page is untrusted: JSON is parsed with
``json.loads`` only and every field is type-checked.
"""

from __future__ import annotations

import hashlib
import json
import logging
from html.parser import HTMLParser
from typing import Any
from urllib.parse import urldefrag, urljoin, urlsplit

from ..models import AtsType, Company, Job, Remote
from ..net import HttpClient, HttpError
from ..textutil import html_to_text, infer_remote
from ._common import as_str
from .base import FetchError

log = logging.getLogger(__name__)

MAX_BYTES = 3 * 1024 * 1024
MAX_FOLLOWED_LINKS = 30
_LINK_HINTS = ("job", "career", "position", "opening")
_MAX_DEPTH = 6  # recursion guard for hostile nested JSON


class _PageScan(HTMLParser):
    """Collects ld+json script bodies and anchor hrefs in one pass."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.blocks: list[str] = []
        self.links: list[str] = []
        self._in_ld = False
        self._buf: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        a = dict(attrs)
        if tag == "script" and (a.get("type") or "").split(";")[0].strip().lower() == "application/ld+json":
            self._in_ld, self._buf = True, []
        elif tag == "a" and a.get("href"):
            self.links.append(a["href"])  # type: ignore[arg-type]

    def handle_endtag(self, tag: str) -> None:
        if tag == "script" and self._in_ld:
            self.blocks.append("".join(self._buf))
            self._in_ld = False

    def handle_data(self, data: str) -> None:
        if self._in_ld:
            self._buf.append(data)


class JsonLdFetcher:
    ats_type = AtsType.NONE

    def fetch(self, company: Company, http: HttpClient, *, search_terms: list[str]) -> list[Job]:
        start = company.resolved_url or company.careers_url
        if not start or urlsplit(start).scheme not in ("http", "https"):
            raise FetchError(f"{company.company_id}: no http(s) careers URL for JSON-LD fetch")
        page_url, html_text = _get_page(http, start)
        scan = _scan(html_text)
        jobs: dict[str, Job] = {}
        _collect(company, scan, page_url, jobs)
        if not jobs:
            _follow_links(company, http, scan, page_url, jobs)
        log.info("jsonld %s: %d jobs", company.company_id, len(jobs))
        return list(jobs.values())


def _get_page(http: HttpClient, url: str) -> tuple[str, str]:
    try:
        resp = http.get(url, max_bytes=MAX_BYTES)
        resp.raise_for_status()
        return resp.url or url, resp.text()
    except HttpError as e:
        raise FetchError(f"jsonld {url}: {e}") from e


def _scan(html_text: str) -> _PageScan:
    scan = _PageScan()
    scan.feed(html_text)
    scan.close()
    return scan


def _collect(company: Company, scan: _PageScan, page_url: str, jobs: dict[str, Job]) -> None:
    for raw in scan.blocks:
        try:
            doc = json.loads(raw)
        except ValueError:
            continue  # invalid JSON-LD is common; skip the block
        for posting in _find_postings(doc, 0):
            job = _to_job(company, posting, page_url)
            if job:
                jobs.setdefault(job.job_id, job)


def _find_postings(node: Any, depth: int) -> list[dict]:
    """JobPosting objects in a JSON-LD document (list roots, @graph, ItemList)."""
    if depth > _MAX_DEPTH:
        return []
    if isinstance(node, list):
        return [p for n in node for p in _find_postings(n, depth + 1)]
    if not isinstance(node, dict):
        return []
    types = node.get("@type")
    types = [types] if isinstance(types, str) else types if isinstance(types, list) else []
    if "JobPosting" in types:
        return [node]
    found: list[dict] = []
    for key in ("@graph", "itemListElement", "item"):
        if key in node:
            found += _find_postings(node[key], depth + 1)
    return found


def _follow_links(
    company: Company, http: HttpClient, scan: _PageScan, page_url: str, jobs: dict[str, Job]
) -> None:
    here = urldefrag(page_url)[0]
    host = (urlsplit(page_url).hostname or "").lower()
    seen = {here}
    targets: list[str] = []
    for href in scan.links:
        url = urldefrag(urljoin(page_url, href.strip()))[0]
        parts = urlsplit(url)
        if parts.scheme not in ("http", "https") or (parts.hostname or "").lower() != host:
            continue
        if url in seen or not any(h in parts.path.lower() for h in _LINK_HINTS):
            continue
        seen.add(url)
        targets.append(url)
        if len(targets) >= MAX_FOLLOWED_LINKS:
            break
    failures = 0
    for url in targets:
        try:
            final_url, text = _get_page(http, url)
        except FetchError as e:
            failures += 1
            log.warning("jsonld %s: skipping %s (%s)", company.company_id, url, e)
            continue
        _collect(company, _scan(text), final_url, jobs)
    # All followed pages failing looks like an outage, not "no jobs": don't report empty.
    if targets and failures == len(targets):
        raise FetchError(f"jsonld {company.company_id}: all {failures} followed job links failed")


def _to_job(company: Company, p: dict, page_url: str) -> Job | None:
    title = as_str(p.get("title"))
    if not title:
        return None
    url = _absolute(as_str(p.get("url")), page_url) or page_url
    location = _location(p.get("jobLocation"))
    if as_str(p.get("jobLocationType")).upper() == "TELECOMMUTE":
        remote = Remote.REMOTE
    else:
        remote = infer_remote(location, title)
    source_id = _identifier(p.get("identifier")) or hashlib.sha1(f"{url}{title}".encode()).hexdigest()[:16]
    return Job(
        job_id=Job.make_id(company.company_id, "jsonld", source_id),
        company_id=company.company_id,
        source="jsonld",
        source_job_id=source_id,
        title=title,
        location=location,
        remote=remote,
        url=url,
        apply_url=url,
        posted_at=as_str(p.get("datePosted")),
        description_text=html_to_text(as_str(p.get("description"))),
        employment_type=_employment_type(p.get("employmentType")),
    )


def _absolute(url: str, base: str) -> str:
    if not url:
        return ""
    full = urljoin(base, url)
    return full if urlsplit(full).scheme in ("http", "https") else ""


def _identifier(ident: Any) -> str:
    value = as_str(ident.get("value")) if isinstance(ident, dict) else as_str(ident)
    return value[:200]


def _employment_type(value: Any) -> str:
    if isinstance(value, list):
        return ", ".join(s for v in value if (s := as_str(v)))
    return as_str(value)


def _location(value: Any) -> str:
    places = value if isinstance(value, list) else [value]
    out: list[str] = []
    for place in places:
        if not isinstance(place, dict):
            if isinstance(place, str) and place.strip():
                out.append(place.strip())
            continue
        addr = place.get("address")
        if isinstance(addr, str):
            text = addr.strip()
        elif isinstance(addr, dict):
            country = addr.get("addressCountry")
            if isinstance(country, dict):
                country = country.get("name")
            parts = [as_str(addr.get("addressLocality")), as_str(addr.get("addressRegion")), as_str(country)]
            text = ", ".join(p for p in parts if p)
        else:
            text = as_str(place.get("name"))
        if text:
            out.append(text)
    return "; ".join(dict.fromkeys(out))


def jsonld_description(html_text: str, title: str = "") -> str:
    """Plain text of the JobPosting ``description`` in a page's JSON-LD ("" when there is none).

    The field is HTML, often entity-escaped (``&lt;p&gt;``), sometimes twice. A page that lists several
    postings is only trusted when one of them has the wanted ``title``; a single posting is taken as is."""
    postings: list[dict] = []
    for raw in _scan(html_text).blocks:
        try:
            postings += _find_postings(json.loads(raw), 0)
        except ValueError:
            continue
    texts = [(as_str(p.get("title") or p.get("name")), _description_text(as_str(p.get("description")))) for p in postings]
    texts = [(t, d) for t, d in texts if d]
    if len(texts) > 1:
        want = " ".join(title.lower().split())
        texts = [(t, d) for t, d in texts if want and " ".join(t.lower().split()) == want]
    return texts[0][1] if texts else ""


def _description_text(raw: str) -> str:
    import html as _html

    for _ in range(2):  # escaped once or twice
        if "&lt;" in raw or "&amp;lt;" in raw:
            raw = _html.unescape(raw)
    return html_to_text(raw)
