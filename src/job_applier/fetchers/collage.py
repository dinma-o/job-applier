"""Collage HR job-board adapter (https://secure.collage.co/jobs/{token}).

Collage has no public JSON feed; the board is server-rendered HTML. The list page groups postings by
department (``h1.ATS-department``) and each posting is ``a[href=/jobs/{token}/{id}]`` holding the title
(``ATS-position-title``) and a "Full Time • City, PR • Hybrid" line (``ATS-commitment-and-location``).
The posting page carries the description (``ATS-position-description``); ``enrich`` reads it.

Config: ``{"token": "veerum"}``.
"""

from __future__ import annotations

import dataclasses
import logging
import re
from html.parser import HTMLParser
from urllib.parse import urlsplit

from ..models import AtsType, Company, Job
from ..net import HttpClient, HttpError
from ..textutil import html_to_text, infer_remote
from ._common import as_str, config_value
from .base import FetchError, FetchResult, malformed_partial

log = logging.getLogger(__name__)

BASE = "https://secure.collage.co/jobs/{token}"
_TOKEN_RE = re.compile(r"^[A-Za-z0-9_-]{1,100}$")
_POSTING_RE = re.compile(r"^/jobs/([A-Za-z0-9_-]+)/(\d+)(?:/apply)?/?$")
_JUNK_TITLE_RE = re.compile(r"^(showing\s+\d+\s+locations?|apply( now)?|view (all )?jobs|\d+ (open )?(jobs|positions))$", re.I)
_CA_PROVINCES = frozenset({"AB", "BC", "MB", "NB", "NL", "NS", "NT", "NU", "ON", "PE", "QC", "SK", "YT"})
_WORK_MODES = frozenset({"remote", "hybrid", "onsite", "on-site", "in office", "in-office"})
_COMMITMENTS = ("full time", "part time", "contract", "temporary", "intern", "internship", "casual", "permanent", "co-op")
_VOID = frozenset({"br", "img", "hr", "input", "meta", "link", "area", "base", "col", "embed", "source", "track", "wbr"})
_BLOCK = frozenset({"p", "div", "li", "ul", "ol", "h1", "h2", "h3", "h4", "h5", "h6", "tr", "br"})


def config_from_url(url: str) -> dict | None:
    try:
        parts = urlsplit(url.strip())
    except ValueError:
        return None
    if parts.scheme not in ("http", "https") or (parts.hostname or "").lower() != "secure.collage.co":
        return None
    m = re.match(r"^/jobs/([A-Za-z0-9_-]{1,100})(?:/|$)", parts.path)
    return {"token": m.group(1).lower()} if m else None


_URL_IN_HTML_RE = re.compile(r"https?://secure\.collage\.co/jobs/[A-Za-z0-9_-]{1,100}", re.I)


def detect_config(html_text: str, final_url: str) -> dict | None:
    if cfg := config_from_url(final_url or ""):
        return cfg
    m = _URL_IN_HTML_RE.search(html_text or "")
    return config_from_url(m.group(0)) if m else None


class CollageFetcher:
    ats_type = AtsType.COLLAGE

    def fetch(self, company: Company, http: HttpClient, *, search_terms: list[str]) -> list[Job]:
        token = config_value(company, "token")
        if not _TOKEN_RE.fullmatch(token):
            raise FetchError(f"{company.company_id}: invalid collage token")
        board = BASE.format(token=token)
        html = _get_html(http, board, f"collage {token}")
        page = _parse_list(html)
        if not page.sawBoard:
            raise FetchError(f"collage {token}: unexpected page (no Collage job board markup)")
        jobs: list[Job] = []
        skipped = 0
        for rec in page.records:
            job = _to_job(company, token, rec)
            if job is None:
                skipped += 1
            else:
                jobs.append(job)
        log.info("collage %s: %d jobs", token, len(jobs))
        return FetchResult(jobs, partial=malformed_partial(skipped), note=f"{skipped} malformed records skipped" if skipped else "")

    def enrich(self, job: Job, company: Company, http: HttpClient) -> Job:
        token = config_value(company, "token")
        html = _get_html(http, job.url, f"collage {token} posting {job.source_job_id}")
        d = _parse_detail(html)
        if not d.description:
            raise FetchError(f"collage {token}: posting {job.source_job_id}: no description found")
        location = _location_from_parts([m for m in d.meta if m != job.department])[0] or job.location
        return dataclasses.replace(job, description_text=html_to_text(d.description), location=location,
                                   remote=infer_remote(location, " ".join(d.meta), job.title))


def _get_html(http: HttpClient, url: str, what: str) -> str:
    try:
        resp = http.get(url)
        resp.raise_for_status()
        return resp.text()
    except HttpError as e:
        raise FetchError(f"{what}: {e}") from e


# ------------------------------------------------------------------ parsing

class _Collector(HTMLParser):
    """Tracks open tags with their classes; subclasses react to start/end/text."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.stack: list[tuple[str, frozenset[str]]] = []

    def in_class(self, cls: str) -> bool:
        return any(cls in c for _, c in self.stack)

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        classes = frozenset((a.get("class") or "").split())
        self.on_start(tag, a, classes)
        if tag not in _VOID:
            self.stack.append((tag, classes))

    def handle_startendtag(self, tag, attrs):
        self.on_start(tag, dict(attrs), frozenset((dict(attrs).get("class") or "").split()))

    def handle_endtag(self, tag):
        for i in range(len(self.stack) - 1, -1, -1):
            if self.stack[i][0] == tag:
                popped = self.stack[i:]
                del self.stack[i:]
                for t, c in reversed(popped):
                    self.on_end(t, c)
                return

    def on_start(self, tag, attrs, classes): ...
    def on_end(self, tag, classes): ...


class _ListParser(_Collector):
    def __init__(self) -> None:
        super().__init__()
        self.records: list[dict] = []
        self.sawBoard = False
        self.department = ""
        self._dept_buf: list[str] | None = None
        self._cur: dict | None = None
        self._field: str | None = None
        self._buf: list[str] = []
        self._pieces: list[str] = []

    def on_start(self, tag, attrs, classes):
        if "ATS-positions" in classes or "ATS-department" in classes:
            self.sawBoard = True
        if tag == "h1" and "ATS-department" in classes:
            self._dept_buf = []
        elif tag == "a" and self._cur is None:
            m = _POSTING_RE.match(urlsplit(as_str(attrs.get("href"))).path)
            if m and self.in_class("ATS-positions"):
                self._cur = {"id": m.group(2), "department": self.department, "title": "", "parts": []}
        elif self._cur is not None and "ATS-position-title" in classes:
            self._field, self._buf = "title", []
        elif self._cur is not None and "ATS-commitment-and-location" in classes:
            self._field, self._buf, self._pieces = "meta", [], []
        elif self._field == "meta" and "ATS-bullet-point" in classes:
            self._pieces.append("".join(self._buf).strip())
            self._buf = []

    def on_end(self, tag, classes):
        if tag == "h1" and self._dept_buf is not None:
            self.department = " ".join("".join(self._dept_buf).split())
            self._dept_buf = None
        elif self._cur is not None and self._field == "title" and "ATS-position-title" in classes:
            self._cur["title"] = " ".join("".join(self._buf).split())
            self._field = None
        elif self._cur is not None and self._field == "meta" and "ATS-commitment-and-location" in classes:
            self._pieces.append("".join(self._buf).strip())
            self._cur["parts"] = [p for p in self._pieces if p]
            self._field = None
        elif tag == "a" and self._cur is not None:
            self.records.append(self._cur)
            self._cur = None

    def handle_data(self, data):
        if self._dept_buf is not None:
            self._dept_buf.append(data)
        if self._field is not None:
            self._buf.append(data)


class _DetailParser(_Collector):
    def __init__(self) -> None:
        super().__init__()
        self.description = ""
        self.meta: list[str] = []
        self._desc: list[str] | None = None
        self._desc_depth = 0
        self._meta_span = False
        self._span_buf: list[str] = []

    def on_start(self, tag, attrs, classes):
        if self._desc is not None:
            if tag in _BLOCK:
                self._desc.append("\n")
            if tag == "li":
                self._desc.append("- ")
        if "ATS-position-description" in classes and self._desc is None:
            self._desc = []
        elif tag == "span" and self.in_class("ATS-commitment-and-location") and "ATS-bullet-point" not in classes:
            self._meta_span, self._span_buf = True, []

    def on_end(self, tag, classes):
        if self._desc is not None:
            if "ATS-position-description" in classes:
                self.description = "".join(self._desc)
                self._desc = None
            elif tag in _BLOCK:
                self._desc.append("\n")
        if tag == "span" and self._meta_span:
            text = " ".join("".join(self._span_buf).split())
            if text:
                self.meta.append(text)
            self._meta_span = False

    def handle_data(self, data):
        if self._desc is not None:
            self._desc.append(data)
        if self._meta_span:
            self._span_buf.append(data)


def _parse_list(html: str) -> _ListParser:
    p = _ListParser()
    p.feed(html)
    p.close()
    return p


def _parse_detail(html: str) -> _DetailParser:
    p = _DetailParser()
    p.feed(html)
    p.close()
    return p


def _location_from_parts(parts: list[str]) -> tuple[str, str]:
    """(location text, work mode) from the commitment/location/mode pieces of a posting line."""
    location, mode = "", ""
    for part in parts:
        low = part.lower()
        if low in _WORK_MODES:
            mode = part
        elif low.startswith(_COMMITMENTS) or part.startswith("$") or len(part) > 60:
            continue
        elif not location and re.search(r"[A-Za-z]", part):
            location = part
    m = re.match(r"^(.*?),\s*([A-Z]{2})$", location)
    if m and m.group(2) in _CA_PROVINCES:
        location += ", Canada"
    return location, mode


def _to_job(company: Company, token: str, rec: dict) -> Job | None:
    source_id, title = as_str(rec.get("id")), as_str(rec.get("title"))
    if not source_id or not title or _JUNK_TITLE_RE.match(title):
        return None
    location, mode = _location_from_parts(rec.get("parts") or [])
    commitment = next((p for p in rec.get("parts") or [] if p.lower().startswith(_COMMITMENTS)), "")
    url = f"{BASE.format(token=token)}/{source_id}"
    return Job(
        job_id=Job.make_id(company.company_id, AtsType.COLLAGE.value, source_id),
        company_id=company.company_id,
        source=AtsType.COLLAGE.value,
        source_job_id=source_id,
        title=title,
        location=location,
        remote=infer_remote(mode, location, title),
        url=url,
        apply_url=url,
        department=as_str(rec.get("department")),
        employment_type=commitment.lower().replace(" ", "-"),
    )
