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
import html as htmllib
import json
import logging
import queue
import re
import threading
from html.parser import HTMLParser
from concurrent.futures import Future
from dataclasses import dataclass, field
from typing import Any, Callable
from urllib.parse import parse_qs, urldefrag, urljoin, urlsplit

from ..models import AtsType, Company, Job, LinkStatus, Remote, browser_mode
from ..net import HttpClient, HttpError
from ..textutil import clean_title, html_to_text, infer_remote, is_junk_title, normalize_whitespace
from . import hints as _hints
from ._common import TOKEN_RE, as_str
from .base import FetchError, FetchResult, malformed_partial
from .jsonld import JsonLdFetcher, _collect, _scan, jsonld_description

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
        location = _card_location(context)
        job = _make_job(company, title, url, "", location, "")
        if job:
            out.append(job)
    return out


def _make_job(company: Company, title: str, url: str, ident: str, location: str, posted: str) -> Job | None:
    title = clean_title(title)[:200]
    if not title or is_junk_title(title):  # nav text, "Showing 1 location", "Applied R&D (288)", a bare city: not a job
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


def _capped(jobs: list[Job]) -> FetchResult:
    """Keep at most MAX_JOBS; hitting the cap makes the result partial (nothing is closed from it)."""
    return FetchResult(jobs[:MAX_JOBS], partial=len(jobs) > MAX_JOBS,
                       note=f"capped at {MAX_JOBS}" if len(jobs) > MAX_JOBS else "")


def extract_jobs(company: Company, page: Rendered) -> list[Job]:
    """Best source first; stops at the first one that yields jobs. A FetchResult: partial when the cap was hit."""
    jobs: dict[str, Job] = {}
    skips: list[int] = []
    _collect(company, _scan(page.html), page.url, jobs, skips)  # JSON-LD in the rendered DOM
    if jobs:
        return _flag_skips(_capped(list(jobs.values())), skips)
    for payload in page.json_payloads:
        for job in jobs_from_json(company, payload, page.url):
            jobs.setdefault(job.job_id, job)
    if jobs:
        return _capped(list(jobs.values()))
    return _capped(list(jobs_from_links(company, page.anchors, page.url)))


def _flag_skips(result: FetchResult, skips: list[int]) -> FetchResult:
    if malformed_partial(len(skips)):
        result.partial = True
    return result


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
    """Pages only need their scripts and data: skip pictures, fonts, video and tracking. Also refuses any request
    (including a redirect target) to localhost, an IP address or a private network."""
    req = route.request
    if (req.resource_type in _BLOCKED_TYPES or any(h in req.url for h in _BLOCKED_HOSTS)
            or _non_public(req.url)):
        route.abort()
    else:
        route.continue_()


def _block_noise_only(route) -> None:
    """Like _block_noise without the private-address refusal (tests that serve a page from localhost)."""
    req = route.request
    if req.resource_type in _BLOCKED_TYPES or any(h in req.url for h in _BLOCKED_HOSTS):
        route.abort()
    else:
        route.continue_()


def _non_public(url: str) -> bool:
    from ..checks import url_is_non_public

    return url_is_non_public(url)


def _guard_url(url: str) -> None:
    if _non_public(url):
        raise FetchError(f"browser will not open a non-public address: {url[:80]}")


def _render_in_page(page, url: str, payloads: list[Any], *, timeout_ms: int, load_more: int,
                    settle: bool = False, quick: bool = False) -> Rendered:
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
    for attempt in ((1,) if quick else (1, 2)):  # one retry: HTTP/2 resets and slow first loads are common and transient
        try:
            page.goto(url, wait_until="domcontentloaded", timeout=timeout_ms)
            break
        except PwError as e:
            if attempt == (1 if quick else 2):
                raise FetchError(f"browser could not open {url}: {str(e).splitlines()[0][:120]}") from e
    try:
        page.wait_for_load_state("networkidle", timeout=1500 if quick else 6000)
    except PwError:
        pass
    if settle:  # a posting page: poll until the visible text stops growing (bounded: 8 x 0.5 s)
        last, stable = -1, 0
        for _ in range(8):
            try:
                n = page.evaluate("document.body ? document.body.innerText.length : 0")
                page.wait_for_timeout(500)
            except PwError:
                break
            stable = stable + 1 if n == last else 0
            if stable >= 2 and n > 0:
                break
            last = n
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


def _launch_kwargs() -> dict:
    """Page reads never show a window: hidden (new headless) unless [apply] browser_window says offscreen/visible."""
    from .. import browser_launch
    return browser_launch.launch_kwargs()


def render_with_playwright(url: str, *, timeout_ms: int = 30000, load_more: int = 3, settle: bool = False,
                           allow_private: bool = False, quick: bool = False) -> Rendered:
    """One-off render: launches its own headless Chromium (no profile, no cookies) and closes it again."""
    if not allow_private:
        _guard_url(url)
    with _import_playwright()() as pw:
        browser = pw.chromium.launch(**_launch_kwargs())
        try:
            ctx = browser.new_context()
            ctx.route("**/*", _block_noise if not allow_private else _block_noise_only)
            return _render_in_page(ctx.new_page(), url, [], timeout_ms=timeout_ms, load_more=load_more, settle=settle,
                                   quick=quick)
        finally:
            browser.close()


class RenderService:
    """A few long-lived headless Chromium instances; each render opens a new tab (its own context) in one of them.

    Playwright's sync objects belong to the thread that made them, so each browser lives on its own worker
    thread and takes render requests from a queue. ``render`` can be called from any thread and blocks until
    its tab is done. This replaces launching (and closing) a whole browser for every company."""

    RECYCLE_AFTER = 80  # tabs per browser before it is replaced, to bound memory

    def __init__(self, workers: int = 3, allow_private: bool = False) -> None:
        self.allow_private = allow_private  # tests that serve a page from localhost
        self._queue: queue.Queue = queue.Queue()
        self._threads = [threading.Thread(target=self._worker, name=f"render-{i}", daemon=True)
                         for i in range(max(1, workers))]
        self.renders = 0

    def start(self) -> "RenderService":
        for t in self._threads:
            t.start()
        return self

    def render(self, url: str, *, timeout_ms: int = 30000, load_more: int = 3, settle: bool = False,
               quick: bool = False) -> Rendered:
        if not self.allow_private:
            _guard_url(url)
        fut: Future = Future()
        self._queue.put((url, timeout_ms, load_more, settle, quick, fut))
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
                url, timeout_ms, load_more, settle, quick, fut = item
                try:
                    if browser is None or not browser.is_connected() or served >= self.RECYCLE_AFTER:
                        if browser is not None:
                            with contextlib.suppress(Exception):
                                browser.close()
                        browser, served = pw.chromium.launch(**_launch_kwargs()), 0
                    ctx = browser.new_context()
                    try:
                        ctx.route("**/*", _block_noise_only if self.allow_private else _block_noise)
                        result = _render_in_page(ctx.new_page(), url, [], timeout_ms=timeout_ms, load_more=load_more,
                                                 settle=settle, quick=quick)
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
            item[-1].set_exception(FetchError(str(err)))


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
    """A careers list page. Per-fetch hints (see fetchers.hints) shorten the read of a site that timed out last run or
    has never shown a job: a shorter timeout, no retry, no "load more" clicks. No hints = the normal full render."""
    h = _hints.current()
    kw: dict = {}
    if h.quick or h.browser_timeout_ms:
        kw = {"timeout_ms": h.browser_timeout_ms or 30000, "load_more": 0, "quick": True}
    return _SHARED.render(url, **kw) if _SHARED is not None else render_with_playwright(url, **kw)


def default_render_detail(url: str) -> Rendered:
    """A posting page: no list scrolling, but wait until its text has stopped changing."""
    if _SHARED is not None:
        return _SHARED.render(url, load_more=0, settle=True)
    return render_with_playwright(url, load_more=0, settle=True)


# ------------------------------------------------------------------ posting text (enrich)

MIN_PROSE_CHARS = 300
REASONS = ("no_text", "wall", "listing", "rate_limited")


class EnrichRejected(FetchError):
    """A posting page that gave no description, with the reason: no_text, wall, listing or rate_limited."""

    def __init__(self, reason: str, message: str = "") -> None:
        super().__init__(f"{reason}: {message}" if message else reason)
        self.reason = reason


_JOB_WORDS = re.compile(
    r"responsibilit|requirement|qualification|about the (role|job|position|team|opportunity)|what you('|’)?ll|"
    r"you will|you'll|duties|we are looking|we're looking|skills|experience|job description|about this job|"
    r"who you are|nice to have|key accountabilit", re.I)
_HEADINGS = ("responsibilit", "requirement", "qualification", "about the role", "about the job", "about the position",
             "about this job", "about the team", "what you", "who you", "skills", "experience", "duties", "benefits",
             "nice to have", "job description", "overview")
_STRICT_HEADINGS = ("responsibilit", "requirement", "qualification", "about the role", "about the job",
                    "about the position", "about this job", "what you", "who you", "duties", "nice to have",
                    "job description", "key accountabilit", "what we're looking", "what we are looking")
_WALL_TEXT = re.compile(
    r"verify you are (a )?human|are you a robot|access denied|just a moment|checking your browser|unusual traffic|"
    r"request (blocked|denied)|pardon our interruption|attention required|enable javascript and cookies|"
    r"complete the security check|press (&|and) hold|captcha|you have been blocked|bot detection", re.I)
_SKIP_TAGS = frozenset({"script", "style", "noscript", "template", "svg", "head", "iframe", "select", "button",
                        "option", "canvas", "video", "audio", "link", "meta"})
_CHROME_TAGS = frozenset({"nav", "header", "footer", "aside", "form", "dialog"})
_CHROME_ATTR = re.compile(
    r"cookie|consent|gdpr|onetrust|breadcrumb|navbar|(^|[\s_-])(nav|menu|footer|sidebar|modal|popup|newsletter|"
    r"share|social|skip-link)($|[\s_-])", re.I)
_CHROME_ROLES = frozenset({"navigation", "banner", "contentinfo", "dialog", "alertdialog", "complementary", "search"})
_BLOCK_TAGS = frozenset({"p", "div", "section", "article", "main", "ul", "ol", "li", "br", "tr", "table", "h1", "h2",
                         "h3", "h4", "h5", "h6", "blockquote", "dl", "dt", "dd", "pre", "hr", "td", "th"})
_VOID_TAGS = frozenset({"br", "hr", "img", "input", "meta", "link", "area", "base", "col", "embed", "source",
                        "track", "wbr"})
_DESC_ATTR = re.compile(r"job[-_ ]?description|posting[-_ ]?(body|content|description)|description|job[-_ ]?details?",
                        re.I)
_MAX_TREE_DEPTH = 150
_MAX_NODES = 60_000


class _Node:
    __slots__ = ("tag", "attrs", "kids", "text", "links", "chrome", "parent")

    def __init__(self, tag: str, attrs: dict[str, str], parent: "_Node | None") -> None:
        self.tag, self.attrs, self.parent = tag, attrs, parent
        self.kids: list[Any] = []
        self.text = ""
        self.links = 0
        self.chrome = False


class _TreeBuilder(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.root = _Node("root", {}, None)
        self._cur = self.root
        self._depth = 0
        self.count = 0

    def handle_starttag(self, tag, attrs):
        if self.count >= _MAX_NODES:
            return
        node = _Node(tag, {k: (v or "") for k, v in attrs}, self._cur)
        self._cur.kids.append(node)
        self.count += 1
        if tag not in _VOID_TAGS and self._depth < _MAX_TREE_DEPTH:
            self._cur, self._depth = node, self._depth + 1

    def handle_startendtag(self, tag, attrs):
        if self.count < _MAX_NODES:
            self._cur.kids.append(_Node(tag, {k: (v or "") for k, v in attrs}, self._cur))
            self.count += 1

    def handle_endtag(self, tag):
        n = self._cur
        while n is not self.root and n.tag != tag:
            n = n.parent
        if n is not self.root and n.parent is not None:
            self._depth -= _depth_between(self._cur, n.parent)
            self._cur = n.parent

    def handle_data(self, data):
        if data:
            self._cur.kids.append(data)


def _depth_between(node: _Node, ancestor: _Node) -> int:
    d = 0
    while node is not ancestor and node.parent is not None:
        node, d = node.parent, d + 1
    return d


def _is_chrome(node: _Node) -> bool:
    if node.tag in _SKIP_TAGS or node.tag in _CHROME_TAGS:
        return True
    a = node.attrs
    if a.get("role", "").lower() in _CHROME_ROLES or a.get("aria-modal") == "true" or "hidden" in a:
        return True
    return bool(_CHROME_ATTR.search(f"{a.get('id', '')} {a.get('class', '')}"))


def _finish(node: _Node) -> None:
    """Fill ``text`` / ``links`` bottom-up; chrome (menus, banners, forms, scripts) contributes nothing."""
    if _is_chrome(node):
        node.chrome = True
        return
    parts: list[str] = []
    links = 0
    for kid in node.kids:
        if isinstance(kid, str):
            parts.append(kid)
        else:
            _finish(kid)
            if kid.tag in _BLOCK_TAGS:
                parts += ["\n", kid.text, "\n"]
            else:
                parts.append(kid.text)
            links += kid.links
    node.text = "".join(parts)
    if node.tag == "a":
        links += len(node.text)
    node.links = links


def _parse_tree(html_text: str) -> _Node:
    b = _TreeBuilder()
    b.feed(html_text)
    b.close()
    _finish(b.root)
    return b.root


def _walk(node: _Node):
    stack = [node]
    while stack:
        n = stack.pop()
        yield n
        stack.extend(k for k in reversed(n.kids) if isinstance(k, _Node))


def _prose_chars(text: str) -> int:
    return sum(len(ln) for ln in text.splitlines() if len(ln.split()) >= 8)


def _heading_hits(text: str, strict: bool = False) -> int:
    low = text.lower()
    return sum(1 for h in (_STRICT_HEADINGS if strict else _HEADINGS) if h in low)


def prose_ok(text: str) -> bool:
    """Enough running text and at least one job-like word: not a menu, a consent banner or a stub."""
    if len(text) < MIN_PROSE_CHARS or _prose_chars(text) < MIN_PROSE_CHARS or not _JOB_WORDS.search(text):
        return False
    head = text[:300].lower()
    if ("cookie" in head or "consent" in head) and _heading_hits(text) < 2:
        return False
    return True


def _candidate_ok(node: _Node, text: str) -> bool:
    return (not node.chrome and prose_ok(text) and node.links <= 0.3 * max(len(node.text), 1))


def _text_from_dom(html_text: str) -> tuple[str, str, int]:
    """(text, route, headings) from structured containers, else the best prose block; ("", "", 0) if none."""
    root = _parse_tree(html_text)
    nodes = [n for n in _walk(root) if not n.chrome and n.tag != "root"]
    groups = (
        ("description", [n for n in nodes if _DESC_ATTR.search(f"{n.attrs.get('id', '')} {n.attrs.get('class', '')} "
                                                             f"{n.attrs.get('data-testid', '')} {n.attrs.get('itemprop', '')}")]),
        ("main", [n for n in nodes if n.tag in ("main", "article") or n.attrs.get("role", "").lower() == "main"]),
    )
    for route, cands in groups:
        ok = []
        for n in cands:
            t = normalize_whitespace(n.text)
            if _candidate_ok(n, t):
                ok.append((len(t), t))
        if ok:
            t = max(ok)[1]
            return t, route, _heading_hits(t)
    best: tuple[int, int, str] | None = None  # (headings, -length, text): most headings, then the tightest block
    for n in nodes:
        if n.tag not in ("div", "section", "td", "body", "ul", "ol", "dl"):
            continue
        t = normalize_whitespace(n.text)
        if len(t) < MIN_PROSE_CHARS or not _candidate_ok(n, t):
            continue
        h = _heading_hits(t, strict=True)  # menus say "skills" and "experience" too: only posting headings count
        if h >= 2 and (best is None or (h, -len(t)) > best[:2]):
            best = (h, -len(t), t)
    return (best[2], "block", best[0]) if best else ("", "", 0)


def _posting_link_count(html_text: str, page_url: str) -> int:
    urls = {urldefrag(_absolute(h, page_url))[0] for h in _scan(html_text).links}
    return sum(1 for u in urls if u and _posting_link(u))


@dataclass
class PageText:
    text: str = ""
    route: str = ""  # jsonld | description | main | block
    reason: str = ""  # when text is empty: no_text | wall | listing


def page_text(html_text: str, page_url: str, title: str = "") -> PageText:
    """Description text of a posting page, or why there is none. JSON-LD first, then page structure."""
    ld = jsonld_description(html_text, title)
    if prose_ok(ld) or (len(ld) >= MIN_PROSE_CHARS and _prose_chars(ld) >= MIN_PROSE_CHARS):
        return PageText(ld[:MAX_DESCRIPTION_CHARS], "jsonld")
    text, route, heads = _text_from_dom(html_text)
    if text and not (heads < 2 and _posting_link_count(html_text, page_url) >= 8):
        return PageText(text[:MAX_DESCRIPTION_CHARS], route)
    visible = normalize_whitespace(html_to_text(html_text))
    title_tag = re.search(r"<title[^>]*>(.*?)</title>", html_text, re.I | re.S)
    if len(visible) < 1500 and _WALL_TEXT.search(f"{title_tag.group(1) if title_tag else ''} {visible}"):
        return PageText(reason="wall")
    if _posting_link_count(html_text, page_url) >= 8:
        return PageText(reason="listing")
    return PageText(reason="no_text")


# ---- postings that live on a known ATS (the company page only frames them)

@dataclass(frozen=True)
class AtsRef:
    kind: str  # greenhouse | lever | ashby
    board: str
    ident: str


_GH_PATH = re.compile(r"(?:job-)?boards(?:\.eu)?\.greenhouse\.io/(?:embed/job_app\?for=)?([\w-]+)/jobs/(\d+)", re.I)
_GH_EMBED = re.compile(r"greenhouse\.io/embed/job_app\?([^\"'\s<>]+)", re.I)
_GH_BOARD = re.compile(r"greenhouse\.io/embed/job_board(?:/js)?\?[^\"'\s<>]*?for=([\w-]+)", re.I)
_LEVER = re.compile(r"jobs(?:\.eu)?\.lever\.co/([\w-]+)/([0-9a-f]{8}-[0-9a-f-]{27})", re.I)
_ASHBY = re.compile(r"jobs\.ashbyhq\.com/([\w.-]+)/([0-9a-f]{8}-[0-9a-f-]{27})", re.I)


def ats_refs(text: str, page_url: str = "") -> set[AtsRef]:
    """Greenhouse / Lever / Ashby postings named by links, iframes or scripts in ``text`` (a page or a URL)."""
    text = htmllib.unescape(text)
    out = {AtsRef("greenhouse", m[0].lower(), m[1]) for m in _GH_PATH.findall(text)}
    for q in _GH_EMBED.findall(text):
        qs = parse_qs(q)
        board, tok = (qs.get("for") or [""])[0], (qs.get("token") or [""])[0]
        if board and tok.isdigit():
            out.add(AtsRef("greenhouse", board.lower(), tok))
    boards = {b.lower() for b in _GH_BOARD.findall(text)}
    gh_jid = (parse_qs(urlsplit(page_url).query).get("gh_jid") or [""])[0]
    if gh_jid.isdigit() and len(boards) == 1:  # company-hosted page that embeds one Greenhouse board
        out.add(AtsRef("greenhouse", next(iter(boards)), gh_jid))
    out |= {AtsRef("lever", m[0], m[1].lower()) for m in _LEVER.findall(text)}
    out |= {AtsRef("ashby", m[0], m[1].lower()) for m in _ASHBY.findall(text)}
    return {r for r in out if TOKEN_RE.fullmatch(r.board) and r.ident.replace("-", "").isalnum()}


def ats_text(ref: AtsRef, http: HttpClient) -> str:
    """Description from the ATS's public posting API ("" when it has none)."""
    if ref.kind == "greenhouse":
        data = _get_json(http, f"https://boards-api.greenhouse.io/v1/boards/{ref.board}/jobs/{ref.ident}")
        return _desc_text(as_str(data.get("content"))) if isinstance(data, dict) else ""
    if ref.kind == "lever":
        data = _get_json(http, f"https://api.lever.co/v0/postings/{ref.board}/{ref.ident}")
        if not isinstance(data, dict):
            return ""
        parts = [as_str(data.get("descriptionPlain")) or html_to_text(as_str(data.get("description")))]
        for item in data.get("lists") or []:
            if isinstance(item, dict):
                parts.append(f"{as_str(item.get('text'))}:\n{html_to_text(as_str(item.get('content')))}")
        parts.append(as_str(data.get("additionalPlain")))
        return normalize_whitespace("\n\n".join(p for p in parts if p))
    if ref.kind == "ashby":
        data = _get_json(http, f"https://api.ashbyhq.com/posting-api/job-board/{ref.board}")
        for r in (data.get("jobs") or []) if isinstance(data, dict) else []:
            if isinstance(r, dict) and as_str(r.get("id")).lower() == ref.ident:
                return as_str(r.get("descriptionPlain")) or html_to_text(as_str(r.get("descriptionHtml")))
    return ""


def _desc_text(raw: str) -> str:
    for _ in range(2):
        if "&lt;" in raw:
            raw = htmllib.unescape(raw)
    return html_to_text(raw)


def _get_json(http: HttpClient, url: str) -> Any:
    try:
        resp = http.get(url, max_bytes=MAX_PAGE_BYTES)
        resp.raise_for_status()
        return resp.json()
    except HttpError as e:
        raise _http_rejection(e) from e
    except ValueError as e:
        raise EnrichRejected("no_text", "bad JSON from ATS api") from e


def _http_rejection(e: Exception) -> EnrichRejected:
    msg = str(e)
    if "429" in msg:
        return EnrichRejected("rate_limited", msg)
    if re.search(r"HTTP (401|403|406|503)\b", msg):
        return EnrichRejected("wall", msg)
    return EnrichRejected("no_text", msg)


_UUID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.I)


def posting_url(job: Job, company: Company) -> str:
    """The page that actually holds the posting. Some boards list every job under one board URL or point at
    an /apply form; the job id then builds the real address. Raises EnrichRejected('listing') when the URL
    is only a list of openings."""
    url = urldefrag(job.url)[0]
    parts = urlsplit(url)
    host, path, sid = (parts.hostname or "").lower(), parts.path, job.source_job_id
    if host.endswith(".careers.hibob.com") and path in ("", "/") and _UUID.match(sid):
        return f"{parts.scheme}://{parts.netloc}/jobs/{sid}"
    m = re.match(r"^(.*/JobBoard/[0-9a-f-]{36})/?$", path, re.I)
    if host.startswith("recruiting.ultipro.") and m and _UUID.match(sid):
        return f"{parts.scheme}://{parts.netloc}{m.group(1)}/OpportunityDetail?opportunityId={sid}"
    if host == "secure.collage.co" and path.endswith("/apply"):
        return f"{parts.scheme}://{parts.netloc}{path[:-len('/apply')]}"
    listing_urls = {urldefrag(u)[0].rstrip("/") for u in (company.careers_url, company.resolved_url) if u}
    if path in ("", "/") or url.rstrip("/") in listing_urls:
        raise EnrichRejected("listing", "the job URL is the careers list, not a posting")
    return url


# ------------------------------------------------------------------ posting location (detail page / cards)

_LOC_ATTR = re.compile(
    r"(^|[\s_-])(job[-_ ]?)?locations?($|[\s_-])|jobgeolocation|job[-_ ]?location|requisition[-_ ]?location|"
    r"posting[-_ ]?location|location[-_ ]?name|iCIMS_JobHeaderField", re.I)
_LOC_NOISE_ATTR = re.compile(r"filter|facet|search|dropdown|select|picker|menu|nav|footer|map|button|input", re.I)
_LOC_LABEL = re.compile(r"^(?:job\s+)?locations?\s*(?:[:\-\u2013\u2014]|\bis\b)?\s*", re.I)
_LABELLED_LINE = re.compile(r"^\s*(?:job\s+)?locations?\s*[:\-\u2013\u2014]\s*(\S.{1,150}?)\s*$", re.I)
_LABEL_ONLY = re.compile(r"^\s*(?:job\s+)?locations?\s*:?\s*$", re.I)
_LOC_JUNK = re.compile(r"https?:|@|\b(apply|search|select|filter|sign in|log in|cookie|view (all|more)|"
                       r"all locations|any location|choose|loading)\b", re.I)
_RAW_SKIP = frozenset({"script", "style", "noscript", "template", "svg", "select", "option", "button"})


def _clean_location(text: str) -> str:
    """A candidate location string, or '' when it does not look like one (never a guess)."""
    t = " ".join(htmllib.unescape(text or "").split())
    t = _LOC_LABEL.sub("", t, count=1).strip(" :;|-\u2013\u2014,")
    if not (2 <= len(t) <= 150) or _LOC_JUNK.search(t) or t.count("\n"):
        return ""
    from ..pipeline.filter import is_placeholder_location  # lazy: the pipeline imports the fetchers

    return "" if is_placeholder_location(t) else t


def _raw_text(node: _Node, depth: int = 0) -> str:
    if node.tag in _RAW_SKIP or depth > 12:
        return ""
    parts = []
    for kid in node.kids:
        if isinstance(kid, str):
            parts.append(kid)
        else:
            parts.append(_raw_text(kid, depth + 1))
            if kid.tag in _BLOCK_TAGS:
                parts.append(" ")
    return "".join(parts)


def _marked_location(root: _Node) -> str:
    """First element that names itself a location (itemprop, id/class, data-automation-id ...)."""
    for node in _walk(root):
        if node.tag in _RAW_SKIP:
            continue
        a = node.attrs
        if "hidden" in a or a.get("aria-hidden") == "true" or node.tag in ("label", "input", "form", "nav", "footer"):
            continue
        marks = " ".join(a.get(k, "") for k in ("itemprop", "id", "class", "data-automation-id",
                                                 "data-careersite-propertyid", "data-testid", "data-field"))
        if not marks.strip():
            continue
        if re.search(r"joblocation|addresslocality", marks, re.I) or _LOC_ATTR.search(marks):
            if _LOC_NOISE_ATTR.search(marks) and not re.search(r"joblocation", marks, re.I):
                continue
            loc = _clean_location(_raw_text(node))
            if loc:
                return loc
    return ""


def _labelled_location(html: str) -> str:
    """'Location: Toronto, ON' on one line, or a 'Location' line followed by its value."""
    lines = [ln.strip() for ln in html_to_text(_main_html(html)).splitlines() if ln.strip()]
    for i, ln in enumerate(lines):
        m = _LABELLED_LINE.match(ln)
        if m and (loc := _clean_location(m.group(1))):
            return loc
        if _LABEL_ONLY.match(ln) and i + 1 < len(lines) and not lines[i + 1].endswith(":"):
            if loc := _clean_location(lines[i + 1]):
                return loc
    return ""


def location_from_page(html: str, title: str = "") -> str:
    """The location a posting page states, or '' (nothing is guessed). In order of trust: JobPosting JSON-LD
    (jobLocation / applicantLocationRequirements), location-marked markup (schema.org microdata, Workday
    ``data-automation-id=locations``, iCIMS, SuccessFactors, Taleo/Oracle class names), a 'Location:' line."""
    if not html:
        return ""
    from .jsonld import _find_postings, posting_location

    postings: list[dict] = []
    for raw in _scan(html).blocks:
        try:
            postings += _find_postings(json.loads(raw), 0)
        except ValueError:
            continue
    if len(postings) > 1:
        want = " ".join(title.lower().split())
        postings = [p for p in postings if want and " ".join(as_str(p.get("title") or p.get("name")).lower().split()) == want]
    if len(postings) == 1 and (loc := posting_location(postings[0])):
        return loc[:200]
    root = _parse_tree(html[:MAX_PAGE_BYTES])
    return (_marked_location(root) or _labelled_location(html))[:200]


def _card_location(context: list[str]) -> str:
    """Location from the text around a listing link: a 'Location: X' line, else a short place-looking line."""
    for ln in context:
        m = _LABELLED_LINE.match(ln)
        if m and (loc := _clean_location(m.group(1))):
            return loc
    return next((ln for ln in context if len(ln) <= 70 and _PLACE_HINT.search(ln)), "")


class BrowserFallbackFetcher:
    """JSON-LD over HTTP first; a rendered page when that finds nothing."""

    def __init__(self, renderer: Callable[[str], Rendered] | None = None, ats_type: AtsType = AtsType.NONE,
                 detail_renderer: Callable[[str], Rendered] | None = None) -> None:
        self.ats_type = ats_type
        self._render = renderer or default_render
        self._render_detail = detail_renderer or renderer or default_render_detail
        self._jsonld = JsonLdFetcher()

    def enrich(self, job: Job, company: Company, http: HttpClient) -> Job:
        """Description for a job found without one. Raises EnrichRejected(reason) when there is none to be had.

        Order, cheapest first: the ATS API when the URL (or a single link/iframe on the page) names a
        Greenhouse/Lever/Ashby posting; the page over plain HTTP (JSON-LD, then page structure); the page
        rendered in headless Chromium. Bot walls are reported, never worked around."""
        if job.source != "browser" or not job.url.startswith(("http://", "https://")):
            return job
        direct = ats_refs(job.url, job.url) | ats_refs(job.apply_url or "", job.apply_url or "")
        if len(direct) == 1:
            text = ats_text(next(iter(direct)), http)
            if prose_ok(text):
                return self._with_text(job, text)
        url = posting_url(job, company)
        reason = ""
        try:
            resp = http.get(url, max_bytes=MAX_PAGE_BYTES)
            resp.raise_for_status()
            page = resp.text()
        except HttpError as e:
            rej = _http_rejection(e)
            if rej.reason in ("rate_limited", "wall"):
                raise rej from e
            page = ""
        if page:
            found = page_text(page, url, job.title)
            if found.text:
                return self._with_text(job, found.text, page)
            if found.reason in ("wall", "listing"):
                raise EnrichRejected(found.reason, url)
            via = self._via_ats(page, url, job, http)
            if via:
                return self._with_text(job, via)
        rendered = self._render_detail(url)  # the body is drawn by JavaScript
        found = page_text(rendered.html, rendered.url or url, job.title)
        if found.text:
            return self._with_text(job, found.text, rendered.html)
        via = self._via_ats(rendered.html, rendered.url or url, job, http)
        if via:
            return self._with_text(job, via)
        raise EnrichRejected(found.reason or "no_text", url)

    @staticmethod
    def _via_ats(page: str, url: str, job: Job, http: HttpClient) -> str:
        """Follow the one obvious ATS posting the page links to or embeds."""
        refs = ats_refs(page, url)
        if len(refs) != 1:
            return ""
        text = ats_text(next(iter(refs)), http)
        return text if prose_ok(text) else ""

    @staticmethod
    def _with_text(job: Job, text: str, html: str = "") -> Job:
        new = dataclasses.replace(job, description_text=text[:MAX_DESCRIPTION_CHARS])
        if html and not job.location.strip():  # a missing location may be on the page; a stored one is never replaced
            loc = location_from_page(html, job.title)
            if loc:
                new = dataclasses.replace(new, location=loc, remote=infer_remote(loc, job.title))
        return new

    def detail_location(self, job: Job, company: Company, http: HttpClient) -> str:
        """The location stated on the posting page ('' when none): plain HTTP first, then one rendered load.
        Raises EnrichRejected for bot walls / rate limits / list pages (never worked around)."""
        url = posting_url(job, company)
        try:
            resp = http.get(url, max_bytes=MAX_PAGE_BYTES)
            resp.raise_for_status()
            page = resp.text()
        except HttpError as e:
            rej = _http_rejection(e)
            if rej.reason in ("rate_limited", "wall"):
                raise rej from e
            page = ""
        if page:
            if _WALL_TEXT.search(page[:5000]) and not location_from_page(page, job.title):
                raise EnrichRejected("wall", url)
            if loc := location_from_page(page, job.title):
                return loc
        rendered = self._render_detail(url)
        return location_from_page(rendered.html, job.title)

    def fetch(self, company: Company, http: HttpClient, *, search_terms: list[str]) -> list[Job]:
        start = company.resolved_url or company.careers_url
        if not start or urlsplit(start).scheme not in ("http", "https"):
            raise FetchError(f"{company.company_id}: no http(s) careers URL")
        if company.link_status == LinkStatus.STALE:
            raise FetchError(f"{company.company_id}: the careers link is dead; fix Careers URL in the sheet")
        bot = False
        if browser_mode(company):
            jobs = []  # learned (or told) that plain HTTP is refused: go straight to the browser
            log.debug("browser %s: fetch_mode browser, skipping the plain request", company.company_id)
        else:
            try:
                jobs = self._jsonld.fetch(company, http, search_terms=search_terms)
            except FetchError as e:
                bot = bool(re.search(r"HTTP (401|403|429)\b", str(e)))
                log.info("browser %s: plain fetch failed (%s); rendering", company.company_id, e)
                jobs = []
            if jobs:
                return jobs
        page = self._render(start)
        jobs = extract_jobs(company, page)
        if not jobs:  # a landing page: follow its "view all jobs" link once
            hop = listing_link(page)
            if hop:
                log.debug("browser %s: following %s", company.company_id, hop)
                jobs = extract_jobs(company, self._render(hop))
        log.info("browser %s: %d jobs from the rendered page", company.company_id, len(jobs))
        if bot and jobs:
            jobs = FetchResult(jobs, partial=bool(getattr(jobs, "partial", False)))
            jobs.bot_blocked = True
        return jobs
