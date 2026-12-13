"""Fetcher for careers pages that need a real browser (JavaScript-rendered, no public ATS API).

``BrowserFallbackFetcher`` is used for companies on a custom careers site. It first tries the cheap
path (schema.org JSON-LD over plain HTTP, see ``jsonld``). When that finds nothing it renders the
page in headless Chromium and reads, in this order of trust:

1. JobPosting JSON-LD in the *rendered* page,
2. JSON the page itself fetched while loading (most single-page job boards call a JSON endpoint),
3. links that look like job postings (a last resort: title and link only, location when the row shows one).

Everything read from a page is untrusted: JSON is only walked, every value is type-checked and
length-capped, and only http(s) links are kept. The renderer is injectable so the extraction can be
tested without a browser.
"""

from __future__ import annotations

import contextlib
import dataclasses
import hashlib
import json
import logging
import queue
import re
import threading
from concurrent.futures import Future
from dataclasses import dataclass, field
from typing import Any, Callable
from urllib.parse import urldefrag, urljoin, urlsplit

from ..models import AtsType, Company, Job, LinkStatus, Remote
from ..net import HttpClient
from ..textutil import html_to_text, infer_remote
from ._common import as_str
from .base import FetchError, FetchResult
from .jsonld import JsonLdFetcher, _collect, _scan

log = logging.getLogger(__name__)

MAX_JSON_BYTES = 2_000_000
MAX_PAGE_BYTES = 2_000_000
MAX_DESCRIPTION_CHARS = 12_000
MAX_JOBS = 400
_MAX_DEPTH = 7
_TITLE_KEYS = ("title", "jobtitle", "job_title", "positiontitle", "externaltitle", "posting_title", "jobname")
_WEAK_TITLE_KEYS = ("name", "text", "position", "label")  # only trusted next to a job-looking link
_URL_KEYS = ("url", "joburl", "job_url", "applyurl", "apply_url", "externalpath", "absolute_url", "link", "href",
             "canonicalpositionurl", "externalurl")
_ID_KEYS = ("id", "jobid", "job_id", "reqid", "requisitionid", "requisition_id", "req_id", "positionid", "bulletfields")
_LOC_KEYS = ("location", "locations", "locationname", "joblocation", "city", "primarylocation", "locationstext",
             "location_name", "locationtext")
_JOB_PATH = re.compile(r"/(jobs?|positions?|openings?|requisitions?|reqs?|vacanc(y|ies)|opportunit(y|ies)|postings?|"
                       r"careers?/[^/]+/[^/]+)/", re.I)
_HAS_ID = re.compile(r"\d{3,}|[0-9a-f]{8}-[0-9a-f]{4}")
_NOT_A_JOB = re.compile(
    r"^(apply( now)?|search( jobs?)?|view (all )?(jobs?|openings|positions)|all jobs|see (all )?jobs?|careers?( home)?|"
    r"jobs?|sign in|log ?in|create (an )?account|join (our )?(talent )?(network|community)|learn more|read more|"
    r"back|next|previous|home|about( us)?|contact( us)?|privacy.*|cookie.*|terms.*|skip to .*|main content|menu|close|"
    r"(job )?alerts?|saved jobs?|filter.*|clear.*|show (more|less)|load more)$", re.I)
_LISTING_LINK = re.compile(
    r"^\s*(search|browse|view|see|explore|find)( all| our| current| open| available)*\s*(jobs?|openings?|roles?|positions?|"
    r"opportunities|vacancies|careers)\b.{0,25}$|^\s*(current|open|available)\s+(openings?|positions?|opportunities|jobs?|roles?)\s*$|"
    r"^\s*(student|students|new grads?|early careers?|internships?)\b.{0,30}(jobs?|openings?|roles?|opportunities)\s*$", re.I)
_PLACE_HINT = re.compile(r"\b(canada|remote|hybrid|on-?site|AB|BC|ON|QC|MB|NS|NB|SK|NL|PE)\b|,", re.I)


@dataclass
class Rendered:
    """What a rendered page gave us."""

    url: str
    html: str = ""
    json_payloads: list[Any] = field(default_factory=list)
    anchors: list[dict[str, str]] = field(default_factory=list)  # {"href", "text", "context"}


# ----------------------------------------------------------------------------- extraction


def jobs_from_json(company: Company, payload: Any, page_url: str) -> list[Job]:
    """Job-like records in any JSON the page fetched: a list of >= 2 objects with a title and a link or id."""
    found: list[Job] = []
    for rec in _job_records(payload, 0):
        job = _record_to_job(company, rec, page_url)
        if job:
            found.append(job)
    return found


def _job_records(node: Any, depth: int) -> list[dict]:
    if depth > _MAX_DEPTH:
        return []
    out: list[dict] = []
    if isinstance(node, list):
        dicts = [n for n in node if isinstance(n, dict)]
        jobs = [d for d in dicts if _looks_like_job(d)]
        if len(dicts) >= 2 and len(jobs) >= max(2, int(len(dicts) * 0.6)) and len({_job_title(d) for d in jobs}) > 1:
            out += jobs
        else:
            for n in node:
                out += _job_records(n, depth + 1)
    elif isinstance(node, dict):
        for v in node.values():
            if isinstance(v, (list, dict)):
                out += _job_records(v, depth + 1)
    return out


def _pick(rec: dict, keys: tuple[str, ...]) -> Any:
    lowered = {k.lower(): v for k, v in rec.items()}
    for k in keys:
        if k in lowered and lowered[k] not in (None, "", [], {}):
            return lowered[k]
    return None


def _job_title(rec: dict) -> str:
    """The record's title when it is credibly a job: a strong title key, or a weak one beside a job-path link."""
    strong = _pick(rec, _TITLE_KEYS)
    link = _pick(rec, _URL_KEYS)
    if isinstance(strong, str):
        return strong.strip()
    weak = _pick(rec, _WEAK_TITLE_KEYS)
    if isinstance(weak, str) and isinstance(link, str) and _JOB_PATH.search(urlsplit(link).path + "/"):
        return weak.strip()
    return ""


def _posting_link(url: str) -> bool:
    parts = urlsplit(url)
    return bool(_JOB_PATH.search(parts.path + "/") and _HAS_ID.search(parts.path + parts.query))


def _looks_like_job(rec: dict) -> bool:
    """A title, plus evidence this is a posting and not a menu/consent entry: a posting-shaped link, or an
    id together with a location or department."""
    title = _job_title(rec)
    if not (4 <= len(title) <= 200) or _NOT_A_JOB.match(title):
        return False
    link = _pick(rec, _URL_KEYS)
    if isinstance(link, str) and _posting_link(link):
        return True
    ident = _pick(rec, _ID_KEYS)
    has_where = _pick(rec, _LOC_KEYS + ("department", "team", "dept", "category", "employmenttype")) is not None
    return ident is not None and not isinstance(ident, (list, dict)) and has_where


def _record_to_job(company: Company, rec: dict, page_url: str) -> Job | None:
    title = _job_title(rec)
    if not title or _NOT_A_JOB.match(title):
        return None
    raw_url = _pick(rec, _URL_KEYS)
    url = _absolute(as_str(raw_url), page_url) if isinstance(raw_url, str) else ""
    ident = as_str(_pick(rec, _ID_KEYS))[:100] if not isinstance(_pick(rec, _ID_KEYS), (list, dict)) else ""
    location = _flatten_location(_pick(rec, _LOC_KEYS))
    return _make_job(company, title, url or page_url, ident, location,
                     as_str(_pick(rec, ("dateposted", "posteddate", "posted_at", "postedon", "createdat", "created_at"))))


def jobs_from_links(company: Company, anchors: list[dict[str, str]], page_url: str) -> list[Job]:
    """Anchors that look like individual postings (job-like path with an id, a plausible title)."""
    host = (urlsplit(page_url).hostname or "").lower()
    seen: set[str] = set()
    out: list[Job] = []
    for a in anchors:
        url = urldefrag(_absolute(a.get("href", ""), page_url))[0]
        title = " ".join(a.get("text", "").split())
        if not url or url in seen or not (6 <= len(title) <= 140) or _NOT_A_JOB.match(title):
            continue
        path = urlsplit(url).path
        if not (_JOB_PATH.search(path + "/") and _HAS_ID.search(path + urlsplit(url).query)):
            continue
        # postings usually live on the company's host or its ATS host; skip social/share/tracking links
        if (urlsplit(url).hostname or "").lower() != host and any(
                s in url for s in ("linkedin.com", "facebook.com", "twitter.com", "x.com", "instagram.com", "youtube.com")):
            continue
        seen.add(url)
        context = [ln.strip() for ln in a.get("context", "").splitlines() if ln.strip() and ln.strip() != title]
        location = next((ln for ln in context if len(ln) <= 70 and _PLACE_HINT.search(ln)), "")
        job = _make_job(company, title, url, "", location, "")
        if job:
            out.append(job)
    return out


def _make_job(company: Company, title: str, url: str, ident: str, location: str, posted: str) -> Job | None:
    title = " ".join(title.split())[:200]
    if not title:
        return None
    source_id = ident or hashlib.sha1(f"{urldefrag(url)[0]}|{title}".encode()).hexdigest()[:16]
    return Job(
        job_id=Job.make_id(company.company_id, "browser", source_id),
        company_id=company.company_id,
        source="browser",
        source_job_id=source_id,
        title=title,
        location=location[:200],
        remote=infer_remote(location, title) if location else Remote.UNKNOWN,
        url=url,
        apply_url=url,
        posted_at=posted[:40],
    )


def _flatten_location(value: Any) -> str:
    if isinstance(value, str):
        return " ".join(value.split())
    if isinstance(value, list):
        return "; ".join(dict.fromkeys(s for v in value if (s := _flatten_location(v))))
    if isinstance(value, dict):
        parts = [as_str(value.get(k)) for k in ("city", "locality", "region", "state", "country", "name", "text")]
        return ", ".join(dict.fromkeys(p for p in parts if p))
    return ""


def _absolute(url: str, base: str) -> str:
    if not url:
        return ""
    full = urljoin(base, url.strip())
    return full if urlsplit(full).scheme in ("http", "https") else ""


def _main_html(html: str) -> str:
    """The <main>/<article> part of a page when it has one (drops menus and footers), else the whole page."""
    for tag in ("main", "article"):
        m = re.search(rf"<{tag}\b[^>]*>(.*?)</{tag}>", html, re.I | re.S)
        if m and len(m.group(1)) > 400:
            return m.group(1)
    return html


def listing_link(page: Rendered) -> str:
    """The link a landing page offers to its list of openings ("View all jobs", "Search openings"), if any."""
    host = (urlsplit(page.url).hostname or "").lower()
    for a in page.anchors:
        url = urldefrag(_absolute(a.get("href", ""), page.url))[0]
        if not url or url == urldefrag(page.url)[0] or not _LISTING_LINK.match(" ".join(a.get("text", "").split())):
            continue
        h = (urlsplit(url).hostname or "").lower()
        # the same company site, or a sibling subdomain such as jobs.<company>.com
        if h == host or h.split(".")[-2:] == host.split(".")[-2:]:
            return url
    return ""


def extract_jobs(company: Company, page: Rendered) -> list[Job]:
    """Best source first; stops at the first one that yields jobs."""
    jobs: dict[str, Job] = {}
    _collect(company, _scan(page.html), page.url, jobs)  # JSON-LD in the rendered DOM
    if jobs:
        return list(jobs.values())[:MAX_JOBS]
    for payload in page.json_payloads:
        for job in jobs_from_json(company, payload, page.url):
            jobs.setdefault(job.job_id, job)
    if jobs:
        return list(jobs.values())[:MAX_JOBS]
    return jobs_from_links(company, page.anchors, page.url)[:MAX_JOBS]


# ------------------------------------------------------------------------------ rendering

_ANCHOR_JS = r"""() => Array.from(document.querySelectorAll('a[href]')).slice(0, 1500).map(a => {
  const row = a.closest('li, tr, article, [class*="job" i], [class*="card" i], [class*="result" i]');
  return {href: a.href, text: (a.innerText || a.getAttribute('aria-label') || '').trim(),
          context: row ? String(row.innerText || '').slice(0, 400) : ''};
})"""
_MORE_RE = re.compile(r"^\s*(load more|show more|view more|see more|more jobs|next)\s*(jobs|results)?\s*$", re.I)


_BLOCKED_TYPES = {"image", "font", "media"}
_BLOCKED_HOSTS = ("google-analytics.com", "googletagmanager.com", "doubleclick.net", "facebook.net", "hotjar.com",
                  "segment.io", "segment.com", "fullstory.com", "clarity.ms", "optimizely.com", "newrelic.com",
                  "nr-data.net", "adsrvr.org", "linkedin.com/px", "snap.licdn.com", "tiktok.com", "twimg.com")


def _block_noise(route) -> None:
    """Pages only need their scripts and data: skip pictures, fonts, video and tracking."""
    req = route.request
    if req.resource_type in _BLOCKED_TYPES or any(h in req.url for h in _BLOCKED_HOSTS):
        route.abort()
    else:
        route.continue_()


def _render_in_page(page, url: str, payloads: list[Any], *, timeout_ms: int, load_more: int) -> Rendered:
    """Open ``url`` in ``page`` (a fresh tab) and collect what it shows."""
    from playwright.sync_api import Error as PwError

    json_responses: list[Any] = []

    def on_response(resp) -> None:  # bodies are read after the page settles: reading mid-load is racy
        try:
            if "json" in (resp.headers.get("content-type") or "").lower() and len(json_responses) < 200:
                json_responses.append(resp)
        except Exception:
            return

    page.on("response", on_response)
    for attempt in (1, 2):  # one retry: HTTP/2 resets and slow first loads are common and transient
        try:
            page.goto(url, wait_until="domcontentloaded", timeout=timeout_ms)
            break
        except PwError as e:
            if attempt == 2:
                raise FetchError(f"browser could not open {url}: {str(e).splitlines()[0][:120]}") from e
    try:
        page.wait_for_load_state("networkidle", timeout=6000)
    except PwError:
        pass
    for _ in range(load_more):  # lazy lists: scroll, then press a "load more" control if there is one
        try:
            page.mouse.wheel(0, 4000)
            btn = page.get_by_role("button", name=_MORE_RE)
            if btn.count() and btn.first.is_visible():
                btn.first.click(timeout=3000)
            page.wait_for_load_state("networkidle", timeout=3000)
        except PwError:
            break
    for resp in json_responses:
        try:
            body = resp.body()
            if len(body) <= MAX_JSON_BYTES:
                payloads.append(json.loads(body))
        except Exception:  # a response we cannot read is just not a data source
            continue
    return Rendered(url=page.url, html=page.content(), json_payloads=payloads, anchors=page.evaluate(_ANCHOR_JS))


def _import_playwright():
    try:
        from playwright.sync_api import sync_playwright
    except ImportError as e:  # pragma: no cover - environment dependent
        raise FetchError("playwright is not installed (pip install playwright && playwright install chromium)") from e
    return sync_playwright


def render_with_playwright(url: str, *, timeout_ms: int = 30000, load_more: int = 3) -> Rendered:
    """One-off render: launches its own headless Chromium (no profile, no cookies) and closes it again."""
    with _import_playwright()() as pw:
        browser = pw.chromium.launch(headless=True)
        try:
            ctx = browser.new_context()
            ctx.route("**/*", _block_noise)
            return _render_in_page(ctx.new_page(), url, [], timeout_ms=timeout_ms, load_more=load_more)
        finally:
            browser.close()


class RenderService:
    """A few long-lived headless Chromium instances; each render opens a new tab (its own context) in one of them.

    Playwright's sync objects belong to the thread that made them, so each browser lives on its own worker
    thread and takes render requests from a queue. ``render`` can be called from any thread and blocks until
    its tab is done. This replaces launching (and closing) a whole browser for every company."""

    RECYCLE_AFTER = 80  # tabs per browser before it is replaced, to bound memory

    def __init__(self, workers: int = 3) -> None:
        self._queue: queue.Queue = queue.Queue()
        self._threads = [threading.Thread(target=self._worker, name=f"render-{i}", daemon=True)
                         for i in range(max(1, workers))]
        self.renders = 0

    def start(self) -> "RenderService":
        for t in self._threads:
            t.start()
        return self

    def render(self, url: str, *, timeout_ms: int = 30000, load_more: int = 3) -> Rendered:
        fut: Future = Future()
        self._queue.put((url, timeout_ms, load_more, fut))
        return fut.result()

    def close(self) -> None:
        for _ in self._threads:
            self._queue.put(None)
        for t in self._threads:
            t.join(timeout=30)

    def _worker(self) -> None:
        try:
            pw_cm = _import_playwright()()
            pw = pw_cm.__enter__()
        except Exception as e:  # no playwright: answer every request with the reason
            self._drain_with_error(e)
            return
        browser = None
        served = 0
        try:
            while True:
                item = self._queue.get()
                if item is None:
                    return
                url, timeout_ms, load_more, fut = item
                try:
                    if browser is None or not browser.is_connected() or served >= self.RECYCLE_AFTER:
                        if browser is not None:
                            with contextlib.suppress(Exception):
                                browser.close()
                        browser, served = pw.chromium.launch(headless=True), 0
                    ctx = browser.new_context()
                    try:
                        ctx.route("**/*", _block_noise)
                        result = _render_in_page(ctx.new_page(), url, [], timeout_ms=timeout_ms, load_more=load_more)
                    finally:
                        with contextlib.suppress(Exception):
                            ctx.close()
                    served += 1
                    self.renders += 1
                    fut.set_result(result)
                except BaseException as e:  # a failed page must not kill the worker
                    fut.set_exception(e if isinstance(e, FetchError) else FetchError(f"browser error: {e}"))
        finally:
            with contextlib.suppress(Exception):
                if browser is not None:
                    browser.close()
            with contextlib.suppress(Exception):
                pw_cm.__exit__(None, None, None)

    def _drain_with_error(self, err: Exception) -> None:
        while True:
            item = self._queue.get()
            if item is None:
                return
            item[3].set_exception(FetchError(str(err)))


_SHARED: RenderService | None = None


def start_shared_renderer(workers: int = 3) -> RenderService:
    """Make every ``BrowserFallbackFetcher`` render through one shared pool of browsers until stopped."""
    global _SHARED
    _SHARED = RenderService(workers).start()
    return _SHARED


def stop_shared_renderer(service: RenderService) -> None:
    global _SHARED
    service.close()
    if _SHARED is service:
        _SHARED = None


def default_render(url: str) -> Rendered:
    return _SHARED.render(url) if _SHARED is not None else render_with_playwright(url)


class BrowserFallbackFetcher:
    """JSON-LD over HTTP first; a rendered page when that finds nothing."""

    def __init__(self, renderer: Callable[[str], Rendered] | None = None, ats_type: AtsType = AtsType.NONE) -> None:
        self.ats_type = ats_type
        self._render = renderer or default_render
        self._jsonld = JsonLdFetcher()

    def enrich(self, job: Job, company: Company, http: HttpClient) -> Job:
        """Description for a job found without one: the posting page's JSON-LD, else its visible text.

        A page that only draws its text with JavaScript gives nothing here and the job keeps passing the
        filter on its title and location, as it did before."""
        if job.source != "browser" or not job.url.startswith(("http://", "https://")):
            return job
        resp = http.get(job.url, max_bytes=MAX_PAGE_BYTES)
        resp.raise_for_status()
        html = resp.text()
        found: dict[str, Job] = {}
        _collect(company, _scan(html), job.url, found)
        text = next((j.description_text for j in found.values() if j.description_text), "")
        if not text:
            text = html_to_text(_main_html(html))[:MAX_DESCRIPTION_CHARS]
        return dataclasses.replace(job, description_text=text) if text else job

    def fetch(self, company: Company, http: HttpClient, *, search_terms: list[str]) -> list[Job]:
        start = company.resolved_url or company.careers_url
        if not start or urlsplit(start).scheme not in ("http", "https"):
            raise FetchError(f"{company.company_id}: no http(s) careers URL")
        if company.link_status == LinkStatus.STALE:
            raise FetchError(f"{company.company_id}: the careers link is dead; fix Careers URL in the sheet")
        try:
            jobs = self._jsonld.fetch(company, http, search_terms=search_terms)
        except FetchError as e:
            log.info("browser %s: plain fetch failed (%s); rendering", company.company_id, e)
            jobs = []
        if jobs:
            return jobs
        page = self._render(start)
        jobs = extract_jobs(company, page)
        if not jobs:  # a landing page: follow its "view all jobs" link once
            hop = listing_link(page)
            if hop:
                log.info("browser %s: following %s", company.company_id, hop)
                jobs = extract_jobs(company, self._render(hop))
        log.info("browser %s: %d jobs from the rendered page", company.company_id, len(jobs))
        return jobs
