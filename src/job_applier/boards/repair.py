"""Daily self-healing of job-board sources.

For a company whose fetch fails, stays empty, or has no ATS, find the real board and record a verified OVERRIDE
(see ``overrides``); the companies sheet is never touched.

    A  detect the ATS from the careers page the sheet already has (one GET)
    B  guess board slugs on the API-friendly ATSs (Greenhouse, Lever, Ashby, SmartRecruiters, Workable)
    C  last resort: ask a web-grounded model search for the official careers page (company name only)

Nothing is adopted until the project's own fetcher for that ATS parses at least one job from it.

Safety: every request goes through :class:`Guard` (global 1 req/s throttle, hard request cap, no aggregators, a host
that answers 403/429/Cloudflare is left alone for ``block_hours``). The whole step never raises into the daily run.
"""

from __future__ import annotations

import csv
import logging
import re
import ssl
import time
import urllib.parse
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from .. import net
from ..llm.base import LLMError
from ..netcheck import is_outage_error
from ..models import AtsType, Company, LinkStatus
from . import detect as dt
from .overrides import OverrideStore, apply_override, disagreements, now_iso, store_for_db  # noqa: F401

log = logging.getLogger(__name__)

SearchFn = Callable[[str], list[dict]]  # company name -> [{"url": ..., "title": ...}]
FetchFn = Callable[[Company, Any], list]  # (probe company, http) -> jobs; raises on failure

LABELS = {"greenhouse": "Greenhouse", "lever": "Lever", "ashby": "Ashby", "smartrecruiters": "SmartRecruiters",
          "workable": "Workable", "workday": "Workday", "jsonld": "JSON-LD", "oracle_hcm": "Oracle HCM",
          "icims": "iCIMS", "bamboohr": "BambooHR", "jazzhr": "JazzHR", "hibob": "HiBob", "ukg": "UKG",
          "successfactors": "SuccessFactors", "adp": "ADP", "eightfold": "Eightfold", "phenom": "Phenom",
          "ultipro": "UKG UltiPro", "dayforce": "Dayforce", "collage": "Collage", "amazon": "Amazon Jobs"}
_CANON_URL = {"greenhouse": "https://boards.greenhouse.io/{token}", "lever": "https://jobs.lever.co/{token}",
              "ashby": "https://jobs.ashbyhq.com/{token}", "smartrecruiters": "https://careers.smartrecruiters.com/{token}",
              "workable": "https://apply.workable.com/{token}"}


def label(vendor: str) -> str:
    return LABELS.get(vendor, vendor.replace("_", " ").title())


# ---------------------------------------------------------------------------------- guarded HTTP


class _NoAggregatorRedirect(net._SafeRedirectHandler):
    """Refuse to follow a redirect to a job aggregator (the request is not even made)."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if dt.is_aggregator(newurl):
            raise net.BlockedUrlError(f"redirect to an aggregator refused: {dt.host_of(newurl)}")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def make_http(settings) -> net.HttpClient:
    """A dedicated client: its own timeout, no retries (the Guard throttles), aggregator redirects refused."""
    b = settings.boards
    http = net.HttpClient(timeout=b.request_timeout, retries=0, min_interval_per_host=0.0)
    http._opener = urllib.request.build_opener(  # same TLS rules as net.HttpClient, one extra redirect check
        _NoAggregatorRedirect(False), urllib.request.HTTPSHandler(context=ssl.create_default_context()))
    return http


class Guard:
    """The only way the repair step reaches the network. Looks like an ``HttpClient`` so the real fetchers can use it."""

    def __init__(self, http, store: OverrideStore, *, max_requests: int = 400, min_interval: float = 1.0,
                 block_hours: float = 24, clock: Callable[[], float] = time.monotonic,
                 sleep: Callable[[float], None] = time.sleep,
                 now: Callable[[], datetime] = lambda: datetime.now(timezone.utc)) -> None:
        self.http, self.store = http, store
        self.max_requests, self.min_interval, self.block_hours = max_requests, min_interval, block_hours
        self._clock, self._sleep, self._now = clock, sleep, now
        self.requests = 0
        self.capped = False
        self.blocked: list[str] = []  # hosts blocked during this run
        self.outage_errors = 0  # requests that failed because the network itself is down (DNS, unreachable)
        self._last = None  # when the previous request started

    # -- HttpClient look-alike -------------------------------------------------
    def get(self, url, *, params=None, headers=None, max_bytes=None):
        return self._send(url, lambda: self.http.get(url, params=params, headers=headers, max_bytes=max_bytes))

    def post_json(self, url, payload, *, headers=None, max_bytes=None):
        return self._send(url, lambda: self.http.post_json(url, payload, headers=headers, max_bytes=max_bytes))

    def without_429_retry(self):
        return self  # this client never retries, so a 429 already comes straight back

    # -- internals -------------------------------------------------------------
    def _send(self, url: str, send):
        host = dt.host_of(url)
        if dt.is_aggregator(host):
            raise net.BlockedUrlError(f"job aggregator refused: {host}")
        if self.store.host_blocked(host, self._now()):
            raise net.HttpError(f"host {host} is being left alone (it refused us earlier)")
        if self.requests >= self.max_requests:
            self.capped = True
            raise net.HttpError(f"request cap of {self.max_requests} reached")
        if self._last is not None:
            wait = self.min_interval - (self._clock() - self._last)
            if wait > 0:
                self._sleep(wait)
        self._last = self._clock()
        self.requests += 1
        try:
            resp = send()
        except net.HttpError as e:
            if is_outage_error(str(e)):
                self.outage_errors += 1
            raise
        if dt.is_aggregator(getattr(resp, "url", "") or ""):
            raise net.BlockedUrlError("answered from a job aggregator; discarded")
        if self._refusing(resp):
            self.store.block_host(host, self.block_hours, self._now())
            self.blocked.append(host)
            log.info("boards: %s answered HTTP %s; leaving it alone for %s hours", host, resp.status, self.block_hours)
        return resp

    @staticmethod
    def _refusing(resp) -> bool:
        if resp.status in (403, 429):
            return True
        headers = getattr(resp, "headers", {}) or {}
        sample = (getattr(resp, "body", b"") or b"")[:4000].lower()
        cloudflare = "cloudflare" in str(headers.get("server", "")).lower() or b"cf-chl" in sample or b"just a moment" in sample
        return bool(cloudflare and (resp.status in (503, 202) or b"cf-chl" in sample or b"just a moment" in sample))

    # -- conveniences ----------------------------------------------------------
    def get_json(self, url: str):
        try:
            resp = self.get(url, headers={"Accept": "application/json"})
            return resp.json() if resp.status == 200 else None
        except (net.HttpError, ValueError):
            return None

    def get_page(self, url: str) -> tuple[str, str] | None:
        """(html, final url) for a 200 page, else None. Challenge pages count as no page."""
        try:
            resp = self.get(url, headers={"Accept": "text/html"}, max_bytes=1_500_000)
        except net.HttpError:
            return None
        if resp.status != 200 or host_blocked_page(resp):
            return None
        return resp.text(), resp.url or url


def host_blocked_page(resp) -> bool:
    sample = (resp.body or b"")[:4000].lower()
    return b"cf-chl" in sample or b"just a moment" in sample


# ---------------------------------------------------------------------------------- candidates


@dataclass
class Candidate:
    company: Company
    reasons: list[str]
    had_jobs: bool = False
    priority: bool = False
    revalidate: bool = False  # was confirmed, now empty for a while: is the same board still serving?


def _last_run(db, company_id: str):
    return db.conn.execute(
        "SELECT ok, job_count, error, started_at FROM fetch_runs WHERE company_id = ? ORDER BY id DESC LIMIT 1",
        (company_id,)).fetchone()


def _had_jobs(db, company_id: str) -> bool:
    return bool(db.conn.execute("SELECT 1 FROM jobs WHERE company_id = ? LIMIT 1", (company_id,)).fetchone())


def _latest_is_outage(last) -> bool:
    """The latest run failed because the network was down: it says nothing about the board."""
    return bool(last and not last["ok"] and is_outage_error(str(last["error"])))


def _is_priority(c: Company, keys: set[str]) -> bool:
    return (c.company_id.lower() in keys or c.name.strip().lower() in keys
            or c.priority.strip().upper() in ("A", "P1", "1"))


def _empty_like(last) -> bool:
    """The latest run reached a board that gave no jobs (an ok-empty run, or a suspect-zero run)."""
    return bool(last and ((last["ok"] and last["job_count"] == 0) or str(last["error"]).startswith("suspect-zero")))


def source_label(c: Company) -> str:
    cfg = c.ats_config
    if c.ats_type == AtsType.WORKDAY:
        return f"{cfg.get('tenant', '')}/{cfg.get('site', '')}"
    if cfg.get("token"):
        return f"{c.ats_type.value}/{cfg['token']}"
    return dt.host_of(c.resolved_url or c.careers_url)


def _reasons(c: Company, last, streak: int) -> list[str]:
    out: list[str] = []
    if last is None:
        out.append("never fetched")
    elif not last["ok"] and not str(last["error"]).startswith("suspect-zero"):
        out.append("fetch error")
    elif streak:
        out.append(f"{streak} empty fetch(es) in a row")
    if c.ats_type in (AtsType.NONE, AtsType.UNKNOWN, AtsType.OTHER_ATS):
        out.append(f"ats_type {c.ats_type.value}")
    if not (c.careers_url or c.resolved_url).strip():
        out.append("no careers URL")
    elif c.link_status == LinkStatus.STALE:
        out.append("careers link is dead")
    return out


def refresh_statuses(db, store: OverrideStore, settings, now: datetime) -> list[Candidate]:
    """Give EVERY active company a board status (confirmed / repaired / no_openings / unresolved) from its latest
    fetch, with no network use, and return the ones that need repair. Changes ``store`` in memory only."""
    streaks = dict(db.empty_fetch_streaks(settings.boards.empty_streak))
    keys = store.priority_keys()
    iso = now.replace(microsecond=0).isoformat()
    out: list[Candidate] = []
    from .. import fetch_health
    from ..manual_only import manual_ids

    recheck_before = (now - timedelta(days=7)).replace(microsecond=0).isoformat()
    quiet = fetch_health.flagged_ids(fetch_health.analyse(db))  # went_quiet / never_read large employers

    skip = manual_ids(settings)
    for c in db.list_companies(active_only=True):
        cid = c.company_id
        if cid in skip:
            continue  # hires by email only: there is no board to repair
        entry = store.get(cid)
        eff = apply_override(c, entry)
        last = _last_run(db, cid)
        if _latest_is_outage(last):
            continue  # an offline run: keep the status it had, never mark it unresolved, never repair it
        rec = dict(store.get_status(cid))
        prev = rec.get("status", "")
        rec.update(ats_type=eff.ats_type.value, source=source_label(eff), last_checked=iso)
        need = ""
        if last is not None and last["ok"] and last["job_count"] > 0:
            rec.update(status="repaired" if entry else "confirmed", last_job_count=last["job_count"],
                       method=(entry or {}).get("method") or "fetch")
        elif prev == "no_openings" and _empty_like(last):
            rec.update(last_job_count=0)  # a valid empty board stays quiet: no searches, no requests
            if cid in quiet and store.last_attempt(cid) < recheck_before:
                need = "revalidate"  # ...unless it should have jobs (had some / large employer): look again weekly
        elif prev in ("confirmed", "repaired") and _empty_like(last):
            rec.update(last_job_count=0)
            if cid in streaks or cid in quiet:  # empty several runs in a row: is it the same board, still serving?
                need = "revalidate"
        else:
            rec.update(status="unresolved", last_job_count=last["job_count"] if last else 0)
            need = "repair"
        store.set_status(cid, rec)
        if need:
            out.append(Candidate(eff, _reasons(eff, last, streaks.get(cid, 0)) or ["not working"],
                                 _had_jobs(db, cid), _is_priority(c, keys), revalidate=need == "revalidate"))
    return out


def find_candidates(db, store: OverrideStore, settings, now: datetime, *, only: str | None = None) -> list[Candidate]:
    """Candidates, oldest-attempted first (never attempted before everyone), then previously had jobs, priority, name.

    That order is what makes a run cut short by the wall clock or request cap resume where it stopped."""
    cands = refresh_statuses(db, store, settings, now)
    if only:
        want = only.strip().lower()
        cands = [x for x in cands if want in (x.company.company_id.lower(), x.company.name.strip().lower())]
        if not cands:
            keys = store.priority_keys()
            cands = [Candidate(apply_override(c, store.get(c.company_id)), ["requested"], _had_jobs(db, c.company_id),
                               _is_priority(c, keys))
                     for c in db.list_companies(active_only=True)
                     if want in (c.company_id.lower(), c.name.strip().lower())]
    cands.sort(key=lambda x: (store.last_attempt(x.company.company_id), not x.had_jobs, not x.priority,
                              x.company.name.lower()))
    return cands


def status_counts(store: OverrideStore, active_ids: set[str], since: str = "") -> dict[str, int]:
    """confirmed / repaired_today / no_openings / unresolved over the active companies."""
    n = {"confirmed": 0, "repaired_today": 0, "no_openings": 0, "unresolved": 0}
    for cid in active_ids:
        st = store.get_status(cid).get("status", "")
        if st == "repaired" and str((store.get(cid) or {}).get("found_at", "")) >= since and since:
            n["repaired_today"] += 1
        elif st in ("confirmed", "repaired"):
            n["confirmed"] += 1
        elif st in ("no_openings", "unresolved"):
            n[st] += 1
    return n


# ---------------------------------------------------------------------------------- the run


@dataclass
class Repaired:
    company_id: str
    name: str
    vendor: str
    jobs: int
    method: str


@dataclass
class RepairReport:
    candidates: int = 0
    attempted: int = 0
    repaired: list[Repaired] = field(default_factory=list)
    failed: list[tuple[str, str]] = field(default_factory=list)  # (company name, reason)
    requests: int = 0
    searches: int = 0
    blocked_hosts: list[str] = field(default_factory=list)
    capped: bool = False
    timed_out: bool = False
    no_openings: list[str] = field(default_factory=list)
    counts: dict = field(default_factory=dict)  # status counts over all active companies after the run
    error: str = ""
    plan: list[str] = field(default_factory=list)  # dry-run output
    outage_hits: int = 0  # companies whose attempt hit a network outage: nothing recorded for them
    outage_stopped: bool = False

    def summary_lines(self) -> list[str]:
        if self.error:
            return [f"Board repair skipped: {self.error}"]
        lines = [f"Board repair: {self.attempted} of {self.candidates} candidate(s) tried, "
                 f"{len(self.repaired)} repaired, {len(self.failed)} unresolved "
                 f"({self.requests} requests, {self.searches} search(es))"]
        lines += [f"  repaired: {r.name}: now {label(r.vendor)}, {r.jobs} jobs ({r.method})" for r in self.repaired]
        if self.no_openings:
            lines.append(f"  no openings (board still serves, nothing posted): {len(self.no_openings)}")
        lines += [f"  not fixed: {n}: {why}" for n, why in self.failed[:15]]
        if len(self.failed) > 15:
            lines.append(f"  ... and {len(self.failed) - 15} more (see ./run boards list)")
        if self.blocked_hosts:
            lines.append(f"  hosts left alone for a while: {', '.join(sorted(set(self.blocked_hosts)))}")
        if self.outage_hits:
            lines.append(f"  network errors while repairing {self.outage_hits} company(ies): nothing recorded for them"
                         + ("; run stopped, the network looks down" if self.outage_stopped else ""))
        if self.capped or self.timed_out:
            lines.append("  stopped early: " + ("request cap reached" if self.capped else "time cap reached")
                         + "; the rest resumes next run, oldest-attempted first")
        if self.counts:
            c = self.counts
            lines.append(f"Boards: {c['confirmed']} confirmed, {c['repaired_today']} repaired today, "
                         f"{c['no_openings']} no openings, {c['unresolved']} unresolved")
        return lines


OUTAGE_STOP_AFTER = 5  # this many companies in a row failing on the network stops the repair run


class Repairer:
    def __init__(self, db, settings, store: OverrideStore, guard: Guard, *, search: SearchFn | None = None,
                 fetch: FetchFn | None = None, now: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
                 search_terms: list[str] | None = None, clock: Callable[[], float] = time.monotonic) -> None:
        self.db, self.settings, self.store, self.guard = db, settings, store, guard
        self._clock = clock
        self.started = now_iso()
        self.deadline = clock() + max(0.0, settings.boards.max_minutes) * 60
        self._wall0, self._wall_limit = time.time(), max(0.0, settings.boards.max_minutes) * 60  # real time, sleep included
        self.search_disabled = False  # set when the LLM budget or rate limit is hit: no more searches this run
        self.search, self._now = search, now
        self.terms = list(search_terms or [])
        self._fetch = fetch or self._real_fetch
        self.browser_verifies = 0
        self._outage_mark = 0
        self.report = RepairReport()

    def stop(self) -> bool:
        """Request cap or wall-clock cap reached: finish nothing new."""
        if self._clock() >= self.deadline or time.time() - self._wall0 >= self._wall_limit:
            self.report.timed_out = True
        return self.guard.capped or self.report.timed_out

    # ------------------------------------------------------------------ verification
    def _real_fetch(self, probe: Company, http) -> list:
        from ..fetchers.registry import get_fetcher

        fetcher = get_fetcher(probe.ats_type)
        if fetcher is None:
            raise RuntimeError(f"no fetcher for {probe.ats_type.value}")
        return fetcher.fetch(probe, http, search_terms=self.terms)

    def verify(self, c: Company, d: dt.Detection) -> tuple[int, str]:
        """(jobs parsed by the project's own fetcher, reason when it is 0)."""
        browser = not d.supported
        if browser:
            if self.browser_verifies >= self.settings.boards.max_browser_verifies:
                return 0, "browser verification limit for this run reached"
            self.browser_verifies += 1
        probe = Company(company_id=c.company_id, name=c.name, careers_url=self._url_for(c, d),
                        ats_type=d.ats_type, ats_config={k: str(v) for k, v in d.config.items()})
        try:
            jobs = self._fetch(probe, self.guard)
        except Exception as e:  # noqa: BLE001 - any fetcher failure just means "not verified"
            return 0, f"fetcher failed: {str(e)[:120]}"
        return (len(jobs), "") if jobs else (0, "the fetcher parsed 0 jobs")

    @staticmethod
    def _url_for(c: Company, d: dt.Detection) -> str:
        if d.careers_url:
            return d.careers_url
        cur = (c.resolved_url or c.careers_url).strip()
        if cur:
            return cur
        tpl = _CANON_URL.get(d.vendor)
        return tpl.format(token=d.config.get("token", "")) if tpl else ""

    # ------------------------------------------------------------------ adopting
    def adopt(self, c: Company, d: dt.Detection, method: str, *, name_guard: bool = False) -> tuple[bool, str]:
        cur_cfg = {k: str(v) for k, v in c.ats_config.items()}
        if d.ats_type == c.ats_type and all(cur_cfg.get(k, "") == str(v) for k, v in d.config.items()) and d.supported:
            return False, f"{label(d.vendor)} is already the configured source"
        if name_guard and d.vendor in dt.PROBEABLE:
            p = dt.probe_board(self.guard.get_json, d.vendor, d.config.get("token", ""), c.name)
            if not p.ok:
                return False, p.reason
        n, why = self.verify(c, d)
        if n < 1:
            return False, f"{label(d.vendor)}: {why}"
        original = self.db.get_company(c.company_id) or c
        entry = {"ats_type": d.ats_type.value, "ats_config": {k: str(v) for k, v in d.config.items()},
                 "careers_url": self._url_for(c, d) if (d.careers_url or not original.careers_url) else "",
                 "vendor": d.vendor, "found_at": now_iso(), "method": method, "verified_jobs": n,
                 "evidence": d.evidence[:100],
                 "previous": {"ats_type": original.ats_type.value, "ats_config": dict(original.ats_config),
                              "careers_url": original.careers_url}}
        self.store.set_override(c.company_id, entry)
        self.store.set_status(c.company_id, {
            **self.store.get_status(c.company_id), "status": "repaired", "ats_type": d.ats_type.value,
            "source": source_label(replace(c, ats_type=d.ats_type, ats_config={k: str(v) for k, v in d.config.items()})),
            "last_checked": now_iso(), "last_job_count": n, "method": method})
        self.report.repaired.append(Repaired(c.company_id, c.name, d.vendor, n, method))
        return True, ""

    # ------------------------------------------------------------------ steps
    def detections_from_url(self, url: str) -> list[dt.Detection]:
        """Step A for one URL: its own text first (no request), then one GET, then at most one iframe/link."""
        if not url.lower().startswith(("http://", "https://")) or dt.is_aggregator(url):
            return []
        direct = dt.detect("", url)
        if any(d.supported for d in direct):
            return direct
        page = self.guard.get_page(url)
        if page is None:
            return direct
        text, final = page
        found = dt.detect(text, final)
        if not found:
            nxt = dt.embedded_board_url(text, final)
            if nxt and dt.host_of(nxt) != dt.host_of(final):
                sub = self.guard.get_page(nxt)
                if sub:
                    found = dt.detect(sub[0], sub[1])
        return found or direct

    def step_detect(self, c: Company, notes: list[str]) -> bool:
        url = (c.resolved_url or c.careers_url).strip()
        if not url:
            return False
        dets = self.detections_from_url(url)
        if not dets:
            notes.append("no ATS found on the careers page")
        for d in dets[:3]:
            if self.stop():
                return False
            ok, why = self.adopt(c, d, "detect")
            if ok:
                return True
            notes.append(why)
        return False

    def step_slugs(self, c: Company, notes: list[str]) -> bool:
        tried = 0
        for vendor, slug in dt.probe_order(dt.slug_candidates(c.name), self.settings.boards.max_slug_probes):
            if self.stop():
                return False
            tried += 1
            p = dt.probe_board(self.guard.get_json, vendor, slug, c.name)
            if not p.ok:
                continue
            d = dt.Detection(vendor, AtsType(vendor), {"token": slug, **({"region": ""} if vendor == "lever" else {})},
                             evidence=f"slug probe {slug}", rank=3)
            ok, why = self.adopt(c, d, "slug")
            if ok:
                return True
            notes.append(why)
        notes.append(f"{tried} slug guess(es) matched no board")
        return False

    def step_search(self, c: Company, notes: list[str]) -> bool:
        b, today = self.settings.boards, self._now().date().isoformat()
        if not b.repair_search or self.search is None or self.search_disabled:
            return False
        if self.store.searched_recently(c.company_id, b.search_retry_days, self._now()):
            return False
        if self.store.searches_today(today) >= b.max_searches_per_day:
            notes.append("daily search limit reached")
            return False
        self.store.count_search(today)  # counted before the call: a failed call still spends the budget
        self.store.set_status(c.company_id, {**self.store.get_status(c.company_id), "last_search": self._now().replace(microsecond=0).isoformat()})
        self.store.save()
        self.report.searches += 1
        try:
            results = self.search(c.name) or []
        except LLMError:  # budget used up, rate limited, no key or provider down: skip silently, stop searching today
            self.search_disabled = True
            return False
        except Exception as e:  # noqa: BLE001
            notes.append(f"search failed ({type(e).__name__})")
            return False
        seen: set[str] = set()
        urls = []
        for r in results:
            u = str((r or {}).get("url", "")).strip()
            h = dt.host_of(u)
            if u.startswith(("http://", "https://")) and h and h not in seen and not dt.is_aggregator(u):
                seen.add(h)
                urls.append(u)
        if not urls:
            notes.append("search found no usable careers page")
        for u in urls[:3]:
            for d in self.detections_from_url(u)[:2]:
                if self.stop():
                    return False
                ok, why = self.adopt(c, d, "search", name_guard=True)
                if ok:
                    return True
                notes.append(why)
        return False

    def same_board_alive(self, c: Company) -> bool:
        """A confirmed board that went empty: is it still the same board, still serving its listing endpoint?"""
        url = (c.resolved_url or c.careers_url).strip()
        cur = {k: str(v) for k, v in c.ats_config.items()}
        for d in (self.detections_from_url(url) if url else []):
            if d.ats_type == c.ats_type and all(cur.get(k, "") == str(v) for k, v in d.config.items()):
                return True
        vendor, token = c.ats_type.value, cur.get("token", "")
        if vendor in dt.PROBEABLE and token:
            return dt.endpoint_valid(vendor, self.guard.get_json(dt.probe_url(vendor, token)))
        return False

    def repair_company(self, cand: Candidate) -> bool:
        c, notes = cand.company, []
        if cand.revalidate:
            if self.same_board_alive(c):
                self.store.set_status(c.company_id, {**self.store.get_status(c.company_id), "status": "no_openings",
                                                     "last_checked": now_iso(), "last_job_count": 0})
                self.store.record_attempt(c.company_id, ok=True, reason="same board still serving, no openings", method="revalidate")
                self.report.no_openings.append(c.name)
                return True
            if self.stop():
                return False
            notes.append("the old board no longer answers")
        for step in (self.step_detect, self.step_slugs, self.step_search):
            if step(c, notes):
                self.store.record_attempt(c.company_id, ok=True, reason="repaired", method=self.report.repaired[-1].method)
                return True
            if self.stop():
                return False  # no attempt recorded: this company is first in line next run
        if self.guard.outage_errors > self._outage_mark:
            self.report.outage_hits += 1  # the network failed during this attempt: not evidence about the company
            return False
        reason = "; ".join(dict.fromkeys(n for n in notes if n))[:200] or "nothing found"
        self.store.record_attempt(c.company_id, ok=False, reason=reason)
        self.store.set_status(c.company_id, {**self.store.get_status(c.company_id), "status": "unresolved"})
        self.report.failed.append((c.name, reason))
        return False

    # ------------------------------------------------------------------ plan (dry run)
    def plan_lines(self, cand: Candidate) -> list[str]:
        c, b = cand.company, self.settings.boards
        url = (c.resolved_url or c.careers_url).strip()
        slugs = dt.probe_order(dt.slug_candidates(c.name), b.max_slug_probes)
        lines = [f"{c.name} [{c.company_id}]  ({'; '.join(cand.reasons)}"
                 f"{'; had jobs' if cand.had_jobs else ''}{'; priority' if cand.priority else ''})"]
        lines.append(f"    A: GET {url}, look for an ATS" if url else "    A: no careers URL, skipped")
        lines.append("    B: probe " + (", ".join(f"{v}/{s}" for v, s in slugs) or "(no slug guesses)"))
        search_on = b.repair_search and self.search is not None
        lines.append("    C: model web search for the official careers page" if search_on else "    C: off")
        return lines

    # ------------------------------------------------------------------ the whole run
    def run(self, cands: list[Candidate], *, dry_run: bool = False) -> RepairReport:
        rep = self.report
        rep.candidates = len(cands)
        streak = 0
        for cand in cands:
            if dry_run:
                rep.plan += self.plan_lines(cand)
                continue
            if self.stop():
                break
            rep.attempted += 1
            self._outage_mark = self.guard.outage_errors
            before_hits = rep.outage_hits
            try:
                self.repair_company(cand)
            except Exception as e:  # noqa: BLE001 - one company must never stop the rest
                log.warning("boards: %s failed: %s", cand.company.company_id, type(e).__name__)
                if self.guard.outage_errors > self._outage_mark:
                    rep.outage_hits += 1
                else:
                    self.store.record_attempt(cand.company.company_id, ok=False, reason=f"{type(e).__name__}")
                    rep.failed.append((cand.company.name, f"internal error {type(e).__name__}"))
            self.store.save()
            streak = streak + 1 if rep.outage_hits > before_hits else 0
            if streak >= OUTAGE_STOP_AFTER:
                rep.outage_stopped = True  # several companies in a row hit a dead network: stop, do not grind on
                break
        rep.capped = self.guard.capped
        if not dry_run:
            active = {c.company_id for c in self.db.list_companies(active_only=True)}
            rep.counts = status_counts(self.store, active, self.started)
        rep.requests = self.guard.requests
        rep.blocked_hosts = list(self.guard.blocked)
        if not dry_run:
            self.store.save()
        return rep


def run(db, settings, *, http=None, search: SearchFn | None = None, fetch: FetchFn | None = None,
        search_terms: list[str] | None = None, dry_run: bool = False, limit: int | None = None,
        only: str | None = None, store: OverrideStore | None = None,
        now: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
        clock: Callable[[], float] = time.monotonic, sleep: Callable[[float], None] = time.sleep) -> RepairReport:
    """Find candidates and repair them. NEVER raises; a dry run makes no network call and writes nothing."""
    try:
        store = store or store_for_db(db)
        if store is None:
            return RepairReport(error="no data folder (in-memory database)")
        b = settings.boards
        cands = find_candidates(db, store, settings, now(), only=only)  # statuses of ALL companies, in memory
        if limit is not None:
            cands = cands[:max(0, limit)]
        if not dry_run:
            store.save()
        if dry_run:
            guard = Guard(None, store, max_requests=0)
            rep = Repairer(db, settings, store, guard, search=search or _marker_search(b), now=now, clock=clock)
            return rep.run(cands, dry_run=True)
        http = http or make_http(settings)
        if search is None and b.repair_search and cands:
            from ..llm.grounded import make_search

            search = make_search(settings)
        guard = Guard(http, store, max_requests=b.max_requests, min_interval=b.min_interval,
                      block_hours=b.block_hours, clock=clock, sleep=sleep, now=now)
        return Repairer(db, settings, store, guard, search=search, fetch=fetch, now=now,
                        search_terms=search_terms, clock=clock).run(cands)
    except Exception as e:  # noqa: BLE001 - the daily run must not fail because of this step
        log.warning("board repair failed: %s", type(e).__name__)
        return RepairReport(error=f"{type(e).__name__}")


def _marker_search(b) -> SearchFn | None:
    """Dry run only: something non-None when the search step is switched on, so the plan can say so. Never called."""
    return (lambda name: []) if b.repair_search else None


# ---------------------------------------------------------------------------------- import


@dataclass
class ImportReport:
    rows: int = 0
    imported: int = 0
    skipped_unverified: int = 0
    no_company: int = 0
    unparsed: int = 0
    name_mismatch: int = 0
    failed_verify: int = 0
    already: int = 0
    notes: list[str] = field(default_factory=list)

    def summary_lines(self) -> list[str]:
        return [f"Import: {self.rows} row(s); {self.imported} imported; {self.skipped_unverified} skipped "
                f"(not verified or low confidence); {self.no_company} company not found; {self.unparsed} board not "
                f"recognised; {self.name_mismatch} name mismatch; {self.failed_verify} failed verification; "
                f"{self.already} already the configured source"] + [f"  {n}" for n in self.notes]


def _norm_name(s: str) -> str:
    return "".join(dt.name_words(s))


def import_csv(db, settings, path: Path, *, trust: bool = False, http=None, fetch: FetchFn | None = None,
               store: OverrideStore | None = None, search_terms: list[str] | None = None,
               now: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
               clock: Callable[[], float] = time.monotonic, sleep: Callable[[float], None] = time.sleep) -> ImportReport:
    """Import research rows: only verified=yes with high/med confidence. Each is still verified through the real
    fetcher (unless ``trust``) and checked against the company name. Never edits the sheet. Never raises."""
    rep = ImportReport()
    try:
        store = store or store_for_db(db)
        if store is None:
            rep.notes.append("no data folder (in-memory database)")
            return rep
        by_name = {}
        for c in db.list_companies(active_only=False):
            by_name.setdefault(_norm_name(c.name), c)
        b = settings.boards
        guard = Guard(http if http is not None else make_http(settings), store, max_requests=b.max_requests,
                      min_interval=b.min_interval, block_hours=b.block_hours, clock=clock, sleep=sleep, now=now)
        rp = Repairer(db, settings, store, guard, fetch=fetch, now=now, search_terms=search_terms)
        with Path(path).open(newline="", encoding="utf-8-sig") as f:
            rows = list(csv.DictReader(f))
        for row in rows:
            rep.rows += 1
            try:
                _import_row(rp, rep, by_name, row, trust, store)
            except Exception as e:  # noqa: BLE001
                rep.notes.append(f"{row.get('company', '?')}: {type(e).__name__}")
            if guard.capped:
                rep.notes.append("request cap reached; rerun to continue")
                break
        store.save()
    except Exception as e:  # noqa: BLE001
        rep.notes.append(f"import stopped: {type(e).__name__}")
    return rep


def _import_row(rp: Repairer, rep: ImportReport, by_name: dict, row: dict, trust: bool, store: OverrideStore) -> None:
    if (row.get("verified") or "").strip().lower() != "yes" or (row.get("confidence") or "").strip().lower() not in ("high", "med", "medium"):
        rep.skipped_unverified += 1
        return
    c = by_name.get(_norm_name(row.get("company", "")))
    if c is None:
        rep.no_company += 1
        return
    vendor = (row.get("detected_ats") or "").strip().lower()
    found: list[dt.Detection] = []
    for src in (row.get("listing_source", ""), row.get("evidence", "")):
        found += dt.detect("", src)
    d = next((x for x in found if x.vendor == vendor and x.supported), None)
    if d is None and not trust and (src := (row.get("listing_source") or "").strip()):
        # A117: a custom-domain board (Eightfold, Phenom, SuccessFactors...) is named by its page, not its URL
        d = next((x for x in rp.detections_from_url(src) if x.vendor == vendor and x.supported), None)
        if d is not None and not d.careers_url:
            d = dt.Detection(d.vendor, d.ats_type, d.config, careers_url=src, evidence=d.evidence, rank=d.rank)
    if d is None:
        rep.unparsed += 1
        return
    store.add_priority([c.name])
    eff = apply_override(c, store.get(c.company_id))
    if trust:
        if d.vendor in dt.PROBEABLE and not dt.probe_board(rp.guard.get_json, d.vendor, d.config["token"], c.name).ok:
            rep.name_mismatch += 1
            return
        n = int(re.sub(r"\D", "", row.get("job_count") or "") or 0)
        entry = {"ats_type": d.ats_type.value, "ats_config": {k: str(v) for k, v in d.config.items()},
                 "careers_url": "" if c.careers_url else rp._url_for(c, d), "vendor": d.vendor, "found_at": now_iso(),
                 "method": "import-trusted", "verified_jobs": n, "evidence": d.evidence[:100],
                 "previous": {"ats_type": c.ats_type.value, "ats_config": dict(c.ats_config), "careers_url": c.careers_url}}
        store.set_override(c.company_id, entry)
        store.set_status(c.company_id, {**store.get_status(c.company_id), "status": "repaired", "ats_type": d.ats_type.value,
                                        "last_checked": now_iso(), "last_job_count": n, "method": "import-trusted"})
        store.record_attempt(c.company_id, ok=True, reason="imported", method="import-trusted")
        rep.imported += 1
        return
    ok, why = rp.adopt(eff, d, "import", name_guard=True)
    if ok:
        store.record_attempt(c.company_id, ok=True, reason="imported", method="import")
        rep.imported += 1
    elif "already the configured" in why:
        rep.already += 1
    elif "name" in why:
        rep.name_mismatch += 1
        rep.notes.append(f"{c.name}: {why}")
    else:
        rep.failed_verify += 1
        rep.notes.append(f"{c.name}: {why}")


# ---------------------------------------------------------------------------------- outage revert


@dataclass
class OutageReset:
    checked: int = 0  # statuses that were 'unresolved'
    reverted: int = 0
    to_confirmed: int = 0
    to_repaired: int = 0
    to_previous: int = 0  # restored from the last good fetch before the outage
    cleared: int = 0  # no earlier evidence: status removed, recomputed by the next real fetch
    attempts_cleared: int = 0
    left_alone: int = 0  # unresolved for a real reason (latest run was not an outage)
    names: list[str] = field(default_factory=list)

    def summary_lines(self) -> list[str]:
        return [f"Outage revert: {self.checked} unresolved status(es) looked at, {self.reverted} reverted "
                f"({self.to_confirmed} confirmed, {self.to_repaired} repaired, {self.cleared} cleared for recompute), "
                f"{self.attempts_cleared} outage-time repair attempt(s) forgotten, {self.left_alone} left alone "
                "(unresolved for a real reason)"]


def reset_outage(db, store: OverrideStore, *, now: datetime | None = None, dry_run: bool = False) -> OutageReset:
    """Undo the damage of runs made while offline: a board whose status is 'unresolved' AND whose latest fetch failed
    with a network error (DNS lookup failed, browser offline ...) was never really checked.

    It gets its previous state back: 'repaired' if it has an override; 'confirmed' if its last good fetch had jobs or
    any job was seen within 7 days; otherwise its status is removed so the next real fetch recomputes it. Repair
    attempts recorded since that offline run are forgotten, so these companies are not pushed to the back of the
    queue. No network use. Writes ``store`` only when not ``dry_run``."""
    now = now or datetime.now(timezone.utc)
    cutoff = (now - timedelta(days=7)).replace(microsecond=0).isoformat()
    res = OutageReset()
    companies = {c.company_id: c for c in db.list_companies(active_only=False)}
    for cid, rec in list(store.statuses.items()):
        if not isinstance(rec, dict) or rec.get("status") != "unresolved":
            continue
        res.checked += 1
        last = _last_run(db, cid)
        if not _latest_is_outage(last):
            res.left_alone += 1
            continue
        good = db.conn.execute(
            "SELECT job_count FROM fetch_runs WHERE company_id = ? AND ok = 1 AND job_count > 0 ORDER BY id DESC LIMIT 1",
            (cid,)).fetchone()
        recent = db.conn.execute("SELECT 1 FROM jobs WHERE company_id = ? AND last_seen >= ? LIMIT 1",
                                 (cid, cutoff)).fetchone()
        new = dict(rec)
        if store.get(cid):
            new.update(status="repaired", last_job_count=int(good["job_count"]) if good else rec.get("last_job_count", 0))
            res.to_repaired += 1
        elif recent or good:
            new.update(status="confirmed", last_job_count=int(good["job_count"]) if good else rec.get("last_job_count", 0))
            res.to_confirmed += 1
            if not recent:
                res.to_previous += 1
        else:
            new.pop("status", None)
            res.cleared += 1
        res.reverted += 1
        c = companies.get(cid)
        res.names.append(c.name if c else cid)
        a = store.data["attempts"].get(cid)
        stale_attempt = isinstance(a, dict) and not a.get("ok") and str(a.get("at", "")) >= str(last["started_at"])
        res.attempts_cleared += bool(stale_attempt)
        if not dry_run:
            store.statuses[cid] = new
            if stale_attempt:
                store.data["attempts"].pop(cid, None)
    if not dry_run and res.reverted:
        store.save()
    return res


# ---------------------------------------------------------------------------------- reporting


def format_list(db, store: OverrideStore) -> list[str]:
    """Human-readable board status for `boards list`: counts, overrides, unresolved companies, blocked hosts."""
    names = {c.company_id: c for c in db.list_companies(active_only=False)}
    lines: list[str] = []
    stat = [(cid, r) for cid, r in store.statuses.items() if cid in names and isinstance(r, dict)]
    if stat:
        by_status: dict[str, int] = {}
        by_ats: dict[str, int] = {}
        for _cid, r in stat:
            by_status[r.get("status", "?")] = by_status.get(r.get("status", "?"), 0) + 1
            by_ats[r.get("ats_type", "?")] = by_ats.get(r.get("ats_type", "?"), 0) + 1
        lines.append(f"Board status of {len(stat)} companies: " + ", ".join(f"{v} {k}" for k, v in sorted(by_status.items())))
        lines.append("By ATS: " + ", ".join(f"{k} {v}" for k, v in sorted(by_ats.items(), key=lambda kv: -kv[1])))
    else:
        lines.append("No board status yet (it is computed by the daily run or `./run boards repair`).")
    if store.overrides:
        lines.append(f"Overrides ({len(store.overrides)}):")
    for cid, e in sorted(store.overrides.items(), key=lambda kv: str(kv[1].get("found_at", ""))):
        c = names.get(cid)
        cfg = ", ".join(f"{k}={v}" for k, v in (e.get("ats_config") or {}).items() if v != "")
        lines.append(f"  {c.name if c else cid} [{cid}]: {label(str(e.get('vendor') or e.get('ats_type')))} ({cfg}) "
                     f"{e.get('verified_jobs', '?')} jobs, {e.get('method', '?')}, {str(e.get('found_at', ''))[:10]}")
        prev = e.get("previous") or {}
        lines.append(f"      was: {prev.get('ats_type', '?')} {prev.get('careers_url', '')}".rstrip())
        if c:
            lines += [f"      NOTE: {n}" for n in disagreements(c, e)]
    unresolved = sorted((names[cid].name, cid) for cid, r in stat if r.get("status") == "unresolved")
    if unresolved:
        lines.append(f"Unresolved ({len(unresolved)}):")
        for name, cid in unresolved:
            a = store.data["attempts"].get(cid) or {}
            why = f"{str(a.get('at', ''))[:10]}: {a.get('reason', '')}" if a else "not attempted yet"
            lines.append(f"  {name} [{cid}] ({store.get_status(cid).get('ats_type', '?')}): {why}")
    quiet = sorted(names[cid].name for cid, r in stat if r.get("status") == "no_openings")
    if quiet:
        lines.append(f"No openings (board still serving): {', '.join(quiet)}")
    blocked = store.data["blocked_hosts"]
    if blocked:
        lines.append("Hosts being left alone: " + ", ".join(f"{h} until {str(u)[:16]}" for h, u in sorted(blocked.items())))
    return lines


def report_sections(db, since: str) -> list[tuple[str, list[str]]]:
    """Digest/dashboard section: 'N confirmed, M repaired today, K no openings, U unresolved' plus the repaired
    companies' names. Counts and names only. [] when no status exists yet."""
    try:
        store = store_for_db(db)
        if store is None or not store.statuses:
            return []
        active = {c.company_id: c.name for c in db.list_companies(active_only=True)}
        if not any(cid in store.statuses for cid in active):
            return []
        n = status_counts(store, set(active), since)
        lines = [f"{n['confirmed']} confirmed, {n['repaired_today']} repaired today, {n['no_openings']} no openings, "
                 f"{n['unresolved']} unresolved"]
        lines += [f"{active[cid]}: now {label(str(e.get('vendor') or e.get('ats_type')))}, {e.get('verified_jobs', 0)} jobs"
                  for cid, e in sorted(store.overrides.items())
                  if cid in active and str(e.get("found_at", "")) >= since and store.get_status(cid).get("status") == "repaired"]
        return [("Boards", lines)]
    except Exception:  # noqa: BLE001 - reporting must never break the digest or the dashboard
        return []
