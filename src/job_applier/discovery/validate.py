"""Check each company's careers link and recover it when it is dead.

For every company: GET the sheet's careers URL, classify the ATS behind it, and set
``link_status``. When the link is dead, try (in order, first hit wins) guessing
ATS board slugs from the company name, common ``/careers`` paths on the company's
own host, then an optional web search. ``validate_company`` never mutates its
input and never raises for one bad company; ``validate_all`` saves each company as
it goes so a crash keeps progress.

Slug probes were checked live: Greenhouse, Lever and Ashby all answer HTTP 404 for
a non-existent board and 200 with a JSON body for a real one.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from collections.abc import Callable
from typing import Any
from urllib.parse import urlsplit

from ..db import Database
from ..models import FETCH_MODE_KEY, LEARNED_AT_KEY, AtsType, Company, LinkStatus, browser_mode
from ..net import BlockedUrlError, HttpClient, HttpError, HttpResponse
from ..netcheck import is_outage_error, outage_sql
from ..textutil import slugify
from .detect import detect_from_html, detect_from_url
from .search import SearchProvider

log = logging.getLogger(__name__)

PAGE_MAX_BYTES = 3 * 1024 * 1024
PROBE_MAX_BYTES = 15 * 1024 * 1024  # a full Ashby board is ~3 MB
BOT_STATUSES = {401, 403, 429}
MAX_SLUG_GUESSES = 4
_SEARCH_ACCEPT = {
    AtsType.GREENHOUSE, AtsType.LEVER, AtsType.ASHBY, AtsType.WORKDAY,
    AtsType.SMARTRECRUITERS, AtsType.WORKABLE,
}


# Job aggregators and social sites: a search hit here is never the company's own careers page.
_AGGREGATORS = ("linkedin.", "indeed.", "ziprecruiter.", "glassdoor.", "monster.", "simplyhired.", "jooble.", "talent.com",
                "workopolis.", "jobbank.", "careerbuilder.", "facebook.", "twitter.", "x.com", "instagram.", "youtube.",
                "wikipedia.", "reddit.", "crunchbase.", "zoominfo.", "levels.fyi", "builtin.", "angel.co", "wellfound.",
                "jobillico.", "adzuna.", "learn4good.", "talentegg.", "bing.", "google.")
_NAME_NOISE = {"inc", "ltd", "llc", "corp", "corporation", "co", "limited", "canada", "canadian", "group", "the", "of",
               "and", "company", "technologies", "technology", "systems", "solutions", "services", "international"}


def _name_tokens(name: str) -> list[str]:
    return [t for t in re.findall(r"[a-z0-9]+", name.lower()) if t not in _NAME_NOISE]


def _looks_like_own_careers_page(url: str, company: Company) -> bool:
    """With no known site to compare against: the hit is on a non-aggregator host named after the company,
    and the URL itself says careers/jobs. Short names (<4 letters) are too ambiguous to trust."""
    host, path = _host(url), (urlsplit(url).path or "").lower()
    if not host or any(a in host for a in _AGGREGATORS):
        return False
    tokens = _name_tokens(company.name)
    lead = tokens[0] if tokens else ""
    if len(lead) < 4 or lead not in host.replace("-", ""):
        return False
    return any(w in host or w in path for w in ("career", "job", "join", "work-with", "opportunit"))


@dataclass
class ValidationReport:
    checked: int = 0
    by_status: dict[str, int] = field(default_factory=dict)
    by_ats: dict[str, int] = field(default_factory=dict)
    problems: list[tuple[str, str]] = field(default_factory=list)  # (company name, status)
    offline: int = 0  # not checked: the network was down (their link status is left exactly as it was)
    skipped: int = 0  # manual-only companies


# ------------------------------------------------------------------------ helpers


def _today() -> str:
    return datetime.now(timezone.utc).date().isoformat()


def normalize_url(url: str) -> str:
    """Compare-friendly form: lowercase scheme/host, no trailing slash, no query/fragment."""
    p = urlsplit(url.strip())
    return f"{p.scheme.lower()}://{(p.netloc or '').lower()}{p.path.rstrip('/')}"


def _host(url: str) -> str:
    try:
        return (urlsplit(url).hostname or "").lower()
    except ValueError:
        return ""


def _site_core(host: str) -> str:
    for prefix in ("www.", "careers.", "jobs."):
        if host.startswith(prefix):
            return host[len(prefix):]
    return host


def _same_site(a: str, b: str) -> bool:
    a, b = _site_core(a), _site_core(b)
    return bool(a and b) and (a == b or a.endswith("." + b) or b.endswith("." + a))


# Guesses this generic match unrelated boards (live: "No Such Company" -> board "no").
_GENERIC_SLUGS = {"the", "inc", "co", "ai", "app", "apps", "labs", "group", "corp", "llc", "ltd", "company", "no"}
MIN_SLUG_LEN = 3


def slug_guesses(name: str) -> list[str]:
    """'Ramp Network' -> ['ramp-network', 'rampnetwork', 'ramp'] (max 4, deduplicated).

    Guesses shorter than 3 characters or equal to a generic word are dropped.
    """
    full = slugify(name)
    out = [full, full.replace("-", ""), full.split("-")[0]]
    seen: list[str] = []
    for s in out:
        if len(s) >= MIN_SLUG_LEN and s != "unnamed" and s not in _GENERIC_SLUGS and s not in seen:
            seen.append(s)
    return seen[:MAX_SLUG_GUESSES]


def _get(http: HttpClient, url: str, *, max_bytes: int) -> HttpResponse | None:
    """GET that maps every transport failure to None (the caller treats it as dead)."""
    try:
        return http.get(url, max_bytes=max_bytes)
    except (HttpError, BlockedUrlError) as e:
        log.debug("GET failed for %s: %s", url, e)
        return None


def _classify(url: str, resp: HttpResponse | None) -> tuple[AtsType, dict[str, str]]:
    """ATS for a reachable page: final URL, then the original URL, then the HTML.

    The original URL matters because e.g. boards.greenhouse.io/stripe redirects to
    stripe.com/careers, which no longer names the ATS.
    """
    final = resp.url if resp else url
    for candidate in (final, url):
        ats, cfg = detect_from_url(candidate)
        if ats != AtsType.UNKNOWN:
            return ats, cfg
    if resp is not None and resp.ok:
        return detect_from_html(resp.text(), final)
    return AtsType.UNKNOWN, {}


# ------------------------------------------------------------------------ fallback


@dataclass
class _Probe:
    ats: AtsType
    slug: str
    url: str  # human-facing board URL
    jobs: int


def _probe_slug(http: HttpClient, slug: str, ats: AtsType) -> _Probe | None:
    if ats == AtsType.GREENHOUSE:
        api = f"https://boards-api.greenhouse.io/v1/boards/{slug}/jobs"
        board = f"https://boards.greenhouse.io/{slug}"
    elif ats == AtsType.LEVER:
        api = f"https://api.lever.co/v0/postings/{slug}?mode=json&limit=1"
        board = f"https://jobs.lever.co/{slug}"
    else:
        api = f"https://api.ashbyhq.com/posting-api/job-board/{slug}"
        board = f"https://jobs.ashbyhq.com/{slug}"
    resp = _get(http, api, max_bytes=PROBE_MAX_BYTES)
    if resp is None or resp.status != 200:
        return None
    try:
        data: Any = resp.json()
    except ValueError:
        return None
    if ats == AtsType.LEVER:
        if not isinstance(data, list):
            return None
        return _Probe(ats, slug, board, len(data))
    if not isinstance(data, dict) or not isinstance(data.get("jobs"), list):
        return None
    return _Probe(ats, slug, board, len(data["jobs"]))


def _probe_ats_boards(http: HttpClient, name: str) -> tuple[_Probe | None, _Probe | None]:
    """Returns (strong match with jobs, weak match with zero jobs).

    All three ATSs are probed for a slug and the board with the MOST jobs wins:
    live check showed a namesake Greenhouse board "ramp" (1 job) next to the real
    Ramp on Ashby (182 jobs), so first-hit-wins would pick the wrong company.
    """
    weak: _Probe | None = None
    for slug in slug_guesses(name):
        hits = [p for ats in (AtsType.GREENHOUSE, AtsType.LEVER, AtsType.ASHBY)
                if (p := _probe_slug(http, slug, ats)) is not None]
        strong = [p for p in hits if p.jobs > 0]
        if strong:
            return max(strong, key=lambda p: p.jobs), None
        weak = weak or (hits[0] if hits else None)  # empty board: maybe a namesake, keep looking
    return None, weak


def _candidate_hosts(original_url: str) -> list[str]:
    host = _host(original_url)
    if not host or detect_from_url(original_url)[0] != AtsType.UNKNOWN:
        return []  # no host, or the dead link was an ATS board: /careers on it is meaningless
    hosts = [host]
    core = _site_core(host)
    if core != host:
        hosts.append(core)
    return hosts


def _recovered(company: Company, url: str, resp: HttpResponse | None, status: LinkStatus) -> Company:
    ats, cfg = _classify(url, resp)
    return replace(
        company,
        resolved_url=resp.url if resp else url,
        ats_type=ats,
        ats_config=cfg,
        link_status=status,
    )


def _fallback(company: Company, http: HttpClient, search: SearchProvider) -> Company:
    # (a) guess ATS board slugs from the company name
    strong, weak = _probe_ats_boards(http, company.name)
    if strong:
        return replace(
            company, resolved_url=strong.url, ats_type=strong.ats,
            ats_config={"token": strong.slug}, link_status=LinkStatus.RECOVERED,
        )
    # (b) common careers paths on the company's own site
    for host in _candidate_hosts(company.careers_url):
        for path in ("/careers", "/jobs"):
            url = f"https://{host}{path}"
            resp = _get(http, url, max_bytes=PAGE_MAX_BYTES)
            if resp is not None and resp.ok:
                return _recovered(company, url, resp, LinkStatus.RECOVERED)
    # (c) web search
    found = _search_fallback(company, http, search)
    if found:
        return found
    if weak:
        # Only an empty board matched: plausible but unproven. Flag for review but
        # record nothing from the guess, so fetch never polls a possibly wrong board.
        log.info("%s: weak slug match %s/%s ignored", company.company_id, weak.ats.value, weak.slug)
        return replace(company, link_status=LinkStatus.NEEDS_REVIEW)
    return replace(company, link_status=LinkStatus.STALE)


def _search_fallback(company: Company, http: HttpClient, search: SearchProvider) -> Company | None:
    try:
        urls = search.search(f"{company.name} careers jobs", limit=5)
    except Exception as e:  # a provider must not break validation
        log.warning("search failed for %s: %s", company.company_id, type(e).__name__)
        return None
    orig_host = _host(company.careers_url)
    for url in urls:
        ats, _ = detect_from_url(url)
        known_site = bool(orig_host) and _same_site(_host(url), orig_host)
        if ats not in _SEARCH_ACCEPT and not known_site and not (not orig_host and _looks_like_own_careers_page(url, company)):
            continue
        resp = _get(http, url, max_bytes=PAGE_MAX_BYTES)  # confirm it is alive
        if resp is not None and resp.ok:
            return _recovered(company, url, resp, LinkStatus.RECOVERED)
    return None


# ---------------------------------------------------------------------------- main


class Offline(Exception):
    """The network is down (DNS failure and the like): the link says nothing, so its status must not change."""


def validate_company(company: Company, http: HttpClient, search: SearchProvider, *,
                     is_offline: Callable[[], bool] | None = None) -> Company:
    """Return an updated copy of ``company`` with link status / ATS filled in. A DNS failure on one link normally
    means a dead domain; but when ``is_offline()`` says the whole network is down, the company is returned UNCHANGED
    (same link_status, same last_checked): an outage never makes a link look dead."""
    try:
        result = _validate(company, http, search, is_offline)
    except Offline:
        return company
    except Exception as e:  # one bad company must not stop a batch
        log.warning("validation of %s failed: %s: %s", company.company_id, type(e).__name__, e)
        result = replace(company, link_status=LinkStatus.NEEDS_REVIEW)
    return replace(result, last_checked=_today())


_WALL_RE = re.compile(r"cf-chl|just a moment|attention required.{0,40}cloudflare|checking your browser|"
                      r"_abck|akamai.{0,80}access denied|access denied.{0,80}akamai|pardon our interruption", re.I | re.S)


def _bot_wall(resp: HttpResponse) -> bool:
    """A Cloudflare / Akamai style challenge page answered instead of the careers page."""
    if resp.status not in (200, 202, 403, 429, 503):
        return False
    return bool(_WALL_RE.search((resp.body or b"")[:6000].decode("utf-8", "ignore")))


def _bot_blocked(company: Company, url: str) -> Company:
    """Reachable, but plain HTTP is refused (401/403/429 or a bot wall). That is a learned fact, not an error: remember
    it (fetch_mode browser + learned_at) so later runs go straight to the browser fetcher, and give it its own status."""
    ats, cfg = detect_from_url(url)
    learned = company.ats_config.get(LEARNED_AT_KEY) or _today()
    updated = replace(company, resolved_url=url, link_status=LinkStatus.BOT_BLOCKED,
                      ats_config={**company.ats_config, FETCH_MODE_KEY: "browser", LEARNED_AT_KEY: learned})
    if ats != AtsType.UNKNOWN:
        updated = replace(updated, ats_type=ats, ats_config={**cfg, **{k: v for k, v in updated.ats_config.items()
                                                                        if k in (FETCH_MODE_KEY, LEARNED_AT_KEY)}})
    log.debug("%s: bot blocked, will be fetched with the browser", company.company_id)
    return updated


def _validate(company: Company, http: HttpClient, search: SearchProvider,
              is_offline: Callable[[], bool] | None = None) -> Company:
    if browser_mode(company):  # already learned (or told by the sheet): no plain-HTTP attempt, nothing to report
        return replace(company, link_status=LinkStatus.BOT_BLOCKED)
    url = company.careers_url.strip()
    if not url:
        return _fallback(company, http, search)

    try:
        resp = http.get(url, max_bytes=PAGE_MAX_BYTES)
    except BlockedUrlError:
        return _fallback(company, http, search)
    except HttpError as e:
        if is_offline is not None and is_outage_error(str(e)) and is_offline():
            raise Offline(str(e)) from e
        if "exceeds" in str(e):  # reachable, just a huge page (net.py's size-cap message)
            return _needs_review(company, url)
        return _fallback(company, http, search)

    if resp.ok and _bot_wall(resp):
        return _bot_blocked(company, url)
    if resp.ok:
        same = normalize_url(resp.url) == normalize_url(url)
        ats, cfg = _classify(url, resp)
        return replace(
            company,
            resolved_url=resp.url,
            ats_type=ats,
            ats_config=cfg,
            link_status=LinkStatus.OK if same else LinkStatus.REDIRECTED,
        )
    if resp.status in BOT_STATUSES or _bot_wall(resp):
        return _bot_blocked(company, url)
    return _fallback(company, http, search)


def _needs_review(company: Company, url: str) -> Company:
    """Reachable but not readable (bot protection, oversized page): keep the URL."""
    ats, cfg = detect_from_url(url)
    updated = replace(company, resolved_url=url, link_status=LinkStatus.NEEDS_REVIEW)
    if ats != AtsType.UNKNOWN:
        updated = replace(updated, ats_type=ats, ats_config=cfg)
    return updated


def validate_all(
    db: Database,
    http: HttpClient,
    search: SearchProvider,
    *,
    only_unchecked: bool = False,
    company_ids: list[str] | None = None,
    skip_ids: set[str] | frozenset[str] | None = None,
    is_offline: Callable[[], bool] | None = None,
) -> ValidationReport:
    companies = db.list_companies(active_only=True)
    report = ValidationReport()
    if skip_ids:  # manual-only companies have no careers link to check
        kept = [c for c in companies if c.company_id not in skip_ids]
        report.skipped = len(companies) - len(kept)
        companies = kept
    if company_ids is not None:
        wanted = set(company_ids)
        companies = [c for c in companies if c.company_id in wanted]
    if only_unchecked:
        companies = [c for c in companies if c.link_status == LinkStatus.UNCHECKED]

    total = len(companies)
    offline_run = 0
    for i, company in enumerate(companies, start=1):
        updated = validate_company(company, http, search, is_offline=is_offline)
        if updated is company:  # Offline: nothing learned, nothing saved
            report.offline += 1
            offline_run += 1
            if offline_run >= 5:  # five in a row: the network is down, stop instead of grinding through the list
                log.warning("link check stopped: the network looks down")
                break
            continue
        offline_run = 0
        db.upsert_company(updated)  # save as we go: a crash keeps progress
        report.checked += 1
        status, ats = updated.link_status.value, updated.ats_type.value
        report.by_status[status] = report.by_status.get(status, 0) + 1
        report.by_ats[ats] = report.by_ats.get(ats, 0) + 1
        if updated.link_status in (LinkStatus.STALE, LinkStatus.NEEDS_REVIEW):
            report.problems.append((company.name, status))
        log.info("[%d/%d] %s: %s %s", i, total, company.name, status, ats)
    return report


# ------------------------------------------------------------------ three-outcome link report (stored data only)

WORKS, LOADS_NO_JOBS, DEAD, BLOCKED, UNKNOWN = "works", "loads_no_jobs", "dead", "blocked", "unknown"
WORKS_BROWSER = "works (browser)"  # plain HTTP is refused (bot wall); the browser fetch returned jobs
REPORT_COLUMNS = ["company", "careers_url", "verdict", "last_ok_fetch", "jobs_last_fetch", "link_status", "notes"]
_BLOCK_RE = re.compile(r"\b(401|403|429)\b|forbidden|access denied|rate.?limit|captcha|cloudflare|bot (wall|protection)", re.I)
_DEAD_RE = re.compile(r"\b(404|410|5\d\d)\b|could not open|ssl|certificate|not found|timed out|timeout|refused|"
                      r"unreachable|no careers url|invalid url", re.I)


def link_verdict(db: Database, company: Company, *, url: str = "") -> dict[str, str]:
    """One company's verdict from what is already stored (fetch_runs, jobs, link_status). No network.

    works          the fetcher returned at least one job in its last successful (non-outage) fetch
    loads_no_jobs  the page loads (2xx) but the fetcher reads no jobs from it
    dead           the link is stale or the fetch keeps failing (404/5xx, cannot open)
    blocked        the site answers 401/403/429 or a bot wall: reachable, not readable
    unknown        never fetched and never checked (nothing stored to judge from)

    Fetch runs that failed on a network outage are ignored: they say nothing about the company."""
    clause, params = outage_sql()
    base = f"FROM fetch_runs WHERE company_id = ? AND {clause}"
    last_ok = db.conn.execute(f"SELECT started_at, job_count {base} AND ok = 1 ORDER BY id DESC LIMIT 1",
                              (company.company_id, *params)).fetchone()
    latest = db.conn.execute(f"SELECT ok, error {base} ORDER BY id DESC LIMIT 1",
                             (company.company_id, *params)).fetchone()
    n_out = db.conn.execute("SELECT COUNT(*) FROM fetch_runs WHERE company_id = ? AND ok = 0", (company.company_id,)).fetchone()[0]
    n_out -= db.conn.execute(f"SELECT COUNT(*) {base} AND ok = 0", (company.company_id, *params)).fetchone()[0]
    notes: list[str] = []
    if n_out:
        notes.append(f"{n_out} offline run(s) ignored")
    status = company.link_status
    err = (latest["error"] if latest and not latest["ok"] else "") or ""
    if err.lower().startswith("browser error"):  # the browser itself failed to start: says nothing about the link
        notes.append("latest run: the browser could not start (ignored)")
        err = ""
    suspect = bool(latest and str(latest["error"]).startswith("suspect-zero"))
    jobs = int(last_ok["job_count"]) if last_ok else 0
    last_when = str(last_ok["started_at"]) if last_ok else ""
    via_browser = browser_mode(company) or status == LinkStatus.BOT_BLOCKED
    if last_ok and jobs >= 1:
        verdict = WORKS_BROWSER if via_browser else WORKS
        if err:
            notes.append(f"latest fetch failed: {err[:80]}")
    elif err and _BLOCK_RE.search(err):
        verdict = BLOCKED
        notes.append(err[:100])
    elif status == LinkStatus.STALE or not (url or company.careers_url or company.resolved_url).strip() \
            or (err and not suspect and _DEAD_RE.search(err)) or (err and not suspect and not last_ok):
        verdict = DEAD
        notes.append(err[:100] if err else f"link status {status.value}")
    elif last_ok or suspect or status in (LinkStatus.OK, LinkStatus.REDIRECTED, LinkStatus.RECOVERED):
        verdict = LOADS_NO_JOBS
        if suspect:
            notes.append("latest fetch returned 0 jobs after a non-empty one")
    elif status == LinkStatus.BOT_BLOCKED:
        verdict = UNKNOWN
        notes.append("bot-blocked: read with the browser; not fetched yet")
    elif status == LinkStatus.NEEDS_REVIEW:
        verdict = BLOCKED
        notes.append("reachable but not readable (bot protection or oversized page)")
    else:
        verdict = UNKNOWN
        notes.append("never fetched or checked")
    return {"verdict": verdict, "last_ok_fetch": last_when, "jobs_last_fetch": str(jobs) if last_ok else "",
            "notes": re.sub(r"\s+", " ", "; ".join(notes)).strip()}


def build_link_report(db: Database, *, skip_ids: set[str] | frozenset[str] | None = None) -> list[dict[str, str]]:
    """Rows for every ACTIVE company except manual-only ones (they have no careers link). Uses the effective
    careers URL (a repaired board's override wins)."""
    from ..boards.overrides import apply_overrides

    rows = []
    for c in apply_overrides(db, db.list_companies(active_only=True)):
        if skip_ids and c.company_id in skip_ids:
            continue
        url = (c.resolved_url or c.careers_url).strip()
        v = link_verdict(db, c, url=url)
        rows.append({"company": c.name, "careers_url": url, "link_status": c.link_status.value, **v})
    rows.sort(key=lambda r: (r["verdict"], r["company"].lower()))
    return rows


def write_link_report(rows: list[dict[str, str]], path) -> None:
    """data/link_report.csv: atomic, formula-safe (csvio), mode 0600."""
    import os
    from pathlib import Path

    from ..sheets import csvio

    csvio.write_csv(path, REPORT_COLUMNS, [[r[c] for c in REPORT_COLUMNS] for r in rows])
    try:
        os.chmod(Path(path), 0o600)
    except OSError:
        pass


def verdict_counts(rows: list[dict[str, str]]) -> dict[str, int]:
    out: dict[str, int] = {}
    for r in rows:
        out[r["verdict"]] = out.get(r["verdict"], 0) + 1
    return out
