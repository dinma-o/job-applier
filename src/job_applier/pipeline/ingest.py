"""Fetch every active company, store the jobs, and run the rule filter.

Safety properties (see ``fetchers.base``):

* A failed fetch never closes jobs: ``mark_missing`` runs only after success.
* A board that suddenly returns zero jobs (while it had some) is treated as a
  probable broken fetcher: nothing is closed and a warning is raised.
* One company failing never stops the run.
"""

from __future__ import annotations

import contextlib
import dataclasses
from collections import deque
import logging
import re
import sqlite3
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from urllib.parse import urlsplit

from ..boards.overrides import apply_override_for, apply_overrides
from ..config import IngestSettings
from ..db import EMPTY_FETCH, EMPTY_STREAK_WARN, SUSPECT_ZERO, Database
from ..fetchers import hints as fhints
from ..fetchers._common import RateLimitedError
from ..fetchers.base import Fetcher
from ..fetchers.browser import (BrowserFallbackFetcher, default_render, start_shared_renderer,
                                stop_shared_renderer)
from ..fetchers.registry import get_fetcher
from ..models import AtsType, Company, Criteria, Job, JobState, LinkStatus, QueueStatus, Stage
from ..net import HttpClient
from ..textutil import clean_title, is_junk_title
from .. import netcheck
from ..netcheck import SleepMeter, DEAD_DOMAIN_NOTE, is_connection_error, is_dns_only_error, is_hard_connection_error, is_outage_error
from .filter import (LEVEL_PENDING_PREFIX, LOCATION_UNCONFIRMED, TECH_PENDING_PREFIX, check_description, evaluate,
                     is_placeholder_location, listing_stage, location_status, reason_code, rule_block, workday_path_location)

log = logging.getLogger(__name__)


@dataclass
class IngestReport:
    companies_ok: int = 0
    companies_failed: list[tuple[str, str]] = field(default_factory=list)  # (company_id, error)
    skipped_unsupported: list[str] = field(default_factory=list)
    new_jobs: int = 0
    closed_jobs: int = 0
    passed_filter: int = 0
    filtered_out: int = 0
    provisional: int = 0  # location missing or a placeholder: stored, not counted
    refiltered: int = 0  # re-seen jobs whose title/location/description changed and were re-judged
    enriched: int = 0
    enrich_rate_limited: int = 0  # descriptions skipped on HTTP 429; retried on the next run
    dropped_location: int = 0
    canary_warnings: list[str] = field(default_factory=list)
    empty_fetches: list[tuple[str, int]] = field(default_factory=list)  # (company_id, consecutive empty fetches)
    skipped_schedule: list[tuple[str, str]] = field(default_factory=list)  # (company_id, why)
    skipped_no_url: list[tuple[str, str]] = field(default_factory=list)  # (company_id, why): nothing to fetch
    partial_companies: list[str] = field(default_factory=list)  # fetched incompletely: nothing closed
    partial_info: dict = field(default_factory=dict)  # company_id -> (jobs read, the fetcher's note) for those
    timings: list[tuple[str, float]] = field(default_factory=list)  # (company_id, seconds)
    attempted: int = 0  # companies a fetch was started for this run
    empty_ok: list[str] = field(default_factory=list)  # fetched fine, zero jobs
    deferred: list[str] = field(default_factory=list)  # not attempted: the wall-clock cap was hit first
    suppressed_closures: list[str] = field(default_factory=list)  # canary drop / partial list: nothing closed
    unverified: int = 0  # jobs whose description could not be downloaded (left NEW, retried next run)
    scope: str = "all"  # all | scheduled | subset
    summary_id: int = 0  # row in fetch_run_summaries (0 = not recorded)
    outage_companies: list[str] = field(default_factory=list)  # failed on DNS/connection errors: NOT recorded, NOT failures
    outage_aborted: bool = False  # most of the first attempts failed on the network: the run was stopped
    outage_skipped: list[str] = field(default_factory=list)  # never attempted because the run was aborted
    outage_resumed: int = 0  # times a confirmed outage ended and the unattempted companies were read in the same run
    outage_gave_up: bool = False  # the network did not return within the wait: those companies are listed as not checked
    excluded: int = 0  # inactive or manual-only companies left alone
    ok_ids: list[str] = field(default_factory=list)  # fetched fine (see ``empty_ok`` for the ones with zero jobs)
    stopped: bool = False  # the owner (or a SIGTERM) asked the run to stop
    stopped_ids: list[str] = field(default_factory=list)  # not attempted because the run was stopped
    wall_capped: bool = False  # the real-time cap (sleep included) was hit: the rest is deferred, not failed
    slept_seconds: int = 0  # time the Mac slept during the run
    phase1_new: int = 0  # new roles found by the fast API phase
    phase1_companies: int = 0

    def summary_lines(self) -> list[str]:
        lines = [
            f"Companies attempted: {self.attempted}, ok: {self.companies_ok} ({len(self.empty_ok)} with zero jobs), "
            f"failed: {len(self.companies_failed)}, no source: {len(self.skipped_no_url) + len(self.skipped_unsupported)}"
            + (f", deferred (time cap): {len(self.deferred)}" if self.deferred else ""),
            f"Companies fetched OK: {self.companies_ok}",
            f"New jobs: {self.new_jobs}, closed jobs: {self.closed_jobs}",
            f"Filter: {self.passed_filter} passed, {self.filtered_out} filtered out, "
            f"{self.provisional} location unconfirmed ({self.enriched} descriptions fetched)",
        ]
        if self.refiltered:
            lines.append(f"Re-judged after a content change: {self.refiltered}")
        if self.enrich_rate_limited:
            lines.append(f"Descriptions rate limited (HTTP 429), left for the next run: {self.enrich_rate_limited}")
        if self.dropped_location:
            lines.append(f"Not stored (location outside criteria): {self.dropped_location}")
        if self.skipped_no_url:
            lines.append(f"Cannot fetch ({len(self.skipped_no_url)}): no working careers URL; add one to the sheet "
                         f"(first: {', '.join(c for c, _ in self.skipped_no_url[:6])})")
        if self.skipped_schedule:
            lines.append(f"Not due this run (schedule): {len(self.skipped_schedule)} companies")
        if self.empty_fetches:
            lines.append("Empty fetches (ok, 0 jobs): " + ", ".join(f"{c} x{n}" for c, n in self.empty_fetches))
        if self.deferred:
            lines.append(f"NOT attempted (wall-clock cap hit): {', '.join(self.deferred)}")
        if self.unverified:
            lines.append(f"Descriptions not downloaded, jobs left unverified until the next run: {self.unverified}")
        if self.partial_companies:
            lines.append(f"Incomplete lists (kept, nothing closed): {', '.join(self.partial_companies)}")
        if self.timings:
            slow = sorted(self.timings, key=lambda t: -t[1])[:5]
            lines.append("Slowest: " + ", ".join(f"{c} {sec}s" for c, sec in slow))
        if self.skipped_unsupported:
            lines.append(f"Skipped (no fetcher for their ATS): {', '.join(self.skipped_unsupported)}")
        if self.outage_aborted:
            lines.append(f"NETWORK OUTAGE: the run was stopped early; {len(self.outage_companies) + len(self.outage_skipped)} "
                         "companies were not checked. None of this counts as a company failure.")
        elif self.outage_companies:
            lines.append(f"Network errors (not counted as failures, nothing recorded): {len(self.outage_companies)}")
        lines += [f"FAILED {cid}: {err}" for cid, err in self.companies_failed]
        lines += [f"WARNING {w}" for w in self.canary_warnings]
        return lines


_API_TYPES = frozenset({AtsType.GREENHOUSE, AtsType.LEVER, AtsType.ASHBY, AtsType.WORKDAY})
RETRY_COOLDOWN_SECONDS = 20.0  # let a rate limit (HTTP 429) cool down before the second try
RETRY_SPACING_SECONDS = 3.0
RETRY_COOLDOWN_WORKDAY_SECONDS = 90.0  # Workday limits per host for minutes: wait longer before its second try
RETRY_SPACING_WORKDAY_SECONDS = 8.0
_sleep = time.sleep  # indirection so tests can run the retry pass without waiting
SUSPECT_ZERO_LIMIT = 3  # this many 'suddenly empty' runs in a row and the empty board is believed
CANARY_DROP = "canary-drop"  # fetch_runs.error prefix of a run whose job count fell past the canary ratio
CANARY_LIMIT = 3  # this many such runs in a row and the smaller board is believed


def _is_browser(company: Company) -> bool:
    return isinstance(_safe_fetcher(company), BrowserFallbackFetcher)


def _utc_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def _priority_rank(company: Company) -> int:
    return {"A": 0, "B": 1, "C": 2, "P1": 0, "P2": 1, "P3": 2}.get(company.priority.strip().upper(), 3)


VALUE_DAYS = 60
RECENT_RUNS = 5
_PASSING = ("passed_filter", "scored", "shortlisted", "applied")


def value_ranks(db: Database, now: datetime | None = None) -> dict[str, tuple[int, int]]:
    """company_id -> (tier, recent failures). Tier 0: never fetched (new companies are read first); 1: produced a
    passing role in the last 60 days; 2: has any jobs; 3: the rest. Failures = failed fetches among the company's
    last 5 runs. Lower sorts first. A company missing from the result has no history at all: tier 0."""
    now = now or datetime.now(timezone.utc)
    since = (now - timedelta(days=VALUE_DAYS)).replace(microsecond=0).isoformat()
    marks = ",".join("?" for _ in _PASSING)
    good = {r[0] for r in db.conn.execute(
        f"SELECT DISTINCT company_id FROM jobs WHERE stage IN ({marks}) AND first_seen >= ?", (*_PASSING, since))}
    anyjobs = {r[0] for r in db.conn.execute("SELECT DISTINCT company_id FROM jobs")}
    fails: dict[str, int] = {}
    for r in db.conn.execute(
            "SELECT company_id, SUM(CASE WHEN ok = 0 THEN 1 ELSE 0 END) AS f FROM (SELECT company_id, ok, ROW_NUMBER() OVER "
            "(PARTITION BY company_id ORDER BY id DESC) AS n FROM fetch_runs) WHERE n <= ? GROUP BY company_id", (RECENT_RUNS,)):
        fails[r[0]] = int(r[1] or 0)
    fetched = {r[0] for r in db.conn.execute("SELECT DISTINCT company_id FROM fetch_runs")}
    return {cid: (0 if cid not in fetched else 1 if cid in good else 2 if cid in anyjobs else 3, fails.get(cid, 0))
            for cid in anyjobs | set(fails) | good | fetched}


def order_by_value(db: Database, companies: list[Company], now: datetime | None = None) -> list[Company]:
    """Most useful first, so a run cut short has already read the best companies: value tier, then fewest recent
    failures, then API boards before browser-rendered sites, then the priority letter and name."""
    ranks = value_ranks(db, now)
    return sorted(companies, key=lambda c: (*ranks.get(c.company_id, (0, 0)), _is_browser(c), _priority_rank(c), c.name))


def due_companies(
    db: Database, companies: list[Company], settings: IngestSettings, now: datetime
) -> tuple[list[Company], list[tuple[str, str]]]:
    """Split into (due now, [(company_id, why skipped)]).

    API boards (Greenhouse, Lever, Ashby, Workday) are cheap and are always due. Careers sites that need a
    browser are re-checked every few days by priority, and a site that keeps returning nothing (or failing)
    is checked ever less often. A company whose careers link is dead is skipped until the link is fixed.
    Skipping never closes a job: jobs close by counting successful *fetches*, not days."""
    due: list[Company] = []
    skipped: list[tuple[str, str]] = []
    for c in companies:
        if c.ats_type in _API_TYPES:
            due.append(c)
            continue
        if c.link_status == LinkStatus.STALE:
            skipped.append((c.company_id, "careers link is dead; add a working Careers URL"))
            continue
        days = (settings.browser_days_p1, settings.browser_days_p2, settings.browser_days_p3,
                settings.browser_days_p3)[_priority_rank(c)]
        outcomes = db.recent_fetch_outcomes(c.company_id, 3)
        if len(outcomes) == 3 and all((not ok) or count == 0 for ok, count in outcomes):
            days = min(days * 2, settings.backoff_max_days)
        last = db.last_fetch_started(c.company_id)
        if last:
            try:
                age = now - datetime.fromisoformat(last)
            except ValueError:
                age = None
            if age is not None and age < timedelta(days=days):
                skipped.append((c.company_id, f"checked {last[:10]}; next in {days}d schedule"))
                continue
        due.append(c)
    return due, skipped


def lane_of(company: Company) -> int:
    """0 fast API boards, 1 Workday, 2 browser-rendered sites."""
    f = _safe_fetcher(company)
    if isinstance(f, BrowserFallbackFetcher):
        return 2
    return 1 if company.ats_type == AtsType.WORKDAY else 0


def workday_cluster(company: Company) -> str:
    """The Workday host cluster ('wd5' of acme.wd5.myworkdayjobs.com); the whole host when it has no such label."""
    host = str((company.ats_config or {}).get("host", "")).lower()
    parts = host.split(".")
    return parts[1] if len(parts) > 2 else host or "unknown"


_TIMEOUT_RE = re.compile(r"timed out|timeout", re.I)


def last_timeouts(db: Database) -> set[str]:
    """Companies whose newest fetch failed with a timeout: they get a short budget this run (still tried today)."""
    out: set[str] = set()
    for r in db.conn.execute(
            "SELECT company_id, ok, error FROM (SELECT company_id, ok, error, ROW_NUMBER() OVER "
            "(PARTITION BY company_id ORDER BY id DESC) AS n FROM fetch_runs) WHERE n = 1 AND ok = 0"):
        if _TIMEOUT_RE.search(r["error"] or "") and not is_outage_error(r["error"]):
            out.add(r["company_id"])
    return out


def _full_render_key(company_id: str) -> str:
    return f"full_render:{company_id}"


def fast_empty_ids(db: Database, companies: list[Company], settings: IngestSettings, now: datetime) -> set[str]:
    """Browser sites that have never produced a job and read empty many times in a row: read them in quick mode,
    except that each gets a full render every ``fast_full_render_days`` so one that starts listing jobs is found."""
    if not getattr(settings, "fast_empty_sites", False):
        return set()
    ever = {r[0] for r in db.conn.execute("SELECT DISTINCT company_id FROM jobs")}
    out: set[str] = set()
    days = max(1, int(settings.fast_full_render_days))
    for c in companies:
        if lane_of(c) != 2 or c.company_id in ever:
            continue
        if db.empty_fetch_streak(c.company_id) < settings.fast_empty_min_streak:
            continue
        last = db.get_meta(_full_render_key(c.company_id))
        try:
            fresh = bool(last) and now.date() - datetime.fromisoformat(last).date() < timedelta(days=days)
        except ValueError:
            fresh = False
        if fresh:
            out.add(c.company_id)
    return out


def build_hints(db: Database, companies: list[Company], settings: IngestSettings, now: datetime) -> dict[str, fhints.Hints]:
    """company_id -> hints for the companies that need a non-default read (all read from the database up front,
    because the fetch itself runs on worker threads that never touch it)."""
    out: dict[str, fhints.Hints] = {}
    slow = last_timeouts(db)
    fast = fast_empty_ids(db, companies, settings, now)
    for c in companies:
        lane = lane_of(c)
        h = fhints.Hints()
        used = False
        if lane == 1:
            if c.company_id in slow:
                h.first_budget, h.first_retries, used = float(settings.slow_first_budget_seconds), 1, True
            if getattr(settings, "workday_stop_at_known", False):
                h.stop_at_known, used = True, True
                h.known_ids = frozenset(r[0] for r in db.conn.execute(
                    "SELECT source_job_id FROM jobs WHERE company_id = ? AND is_open = 1", (c.company_id,)))
        elif lane == 2:
            if c.company_id in slow:
                h.browser_timeout_ms, h.quick, used = int(settings.browser_slow_timeout_ms), True, True
            elif c.company_id in fast:
                h.quick, used = True, True
        if used:
            out[c.company_id] = h
    return out


class _ClusterGates:
    """Workday concurrency per host cluster (429s are per host), with a total ceiling across clusters."""

    def __init__(self, per_cluster: int, total: int) -> None:
        self.per = max(1, per_cluster)
        self.total = threading.Semaphore(max(1, total))
        self._by: dict[str, threading.Semaphore] = {}
        self._lock = threading.Lock()

    @contextlib.contextmanager
    def enter(self, company: Company):
        cl = workday_cluster(company)
        with self._lock:
            sem = self._by.setdefault(cl, threading.Semaphore(self.per))
        with sem, self.total:
            yield


@dataclass
class _Fetched:
    company: Company
    fetcher: Fetcher | None
    started: str = ""
    jobs: list[Job] | None = None
    error: str = ""
    seconds: float = 0.0
    quick: bool = False  # read in quick mode (no full render): does not count as a full render


def _gate_for(fetcher: Fetcher | None, gates: dict, company: Company | None = None):
    if isinstance(fetcher, BrowserFallbackFetcher):
        return gates.get("browser") or contextlib.nullcontext()
    if fetcher is not None and getattr(fetcher, "ats_type", None) == AtsType.WORKDAY:
        clusters = gates.get("workday_clusters")
        if clusters is not None and company is not None:
            return clusters.enter(company)
        return gates.get("workday") or contextlib.nullcontext()
    return contextlib.nullcontext()


_DEFERRED = "__deferred__"
_OUTAGE_STOP = "__outage_stop__"
_STOPPED = "__stopped__"


def _call_with_timeout(fn, timeout: float):
    """Run ``fn`` on a daemon thread and give up after ``timeout`` seconds (<= 0: wait for it). The abandoned thread
    cannot be killed, but it no longer holds up the run."""
    if timeout <= 0:
        return fn()
    box: dict = {}

    def run() -> None:
        try:
            box["value"] = fn()
        except BaseException as e:  # noqa: BLE001 - re-raised on the caller's thread
            box["error"] = e

    t = threading.Thread(target=run, daemon=True)
    t.start()
    t.join(timeout)
    if t.is_alive():
        raise TimeoutError(f"timed out after {int(timeout)}s")
    if "error" in box:
        raise box["error"]
    return box["value"]


def _fetch_one(company: Company, http: HttpClient, criteria: Criteria, gates: dict,
               timeout: float = 0.0, hints: fhints.Hints | None = None) -> _Fetched:
    """Network only: safe to run on a worker thread. Never touches the database. ``timeout`` bounds the fetch
    itself (waiting for a Workday/browser slot is not counted)."""
    try:
        fetcher = get_fetcher(company.ats_type)
    except Exception as e:
        return _Fetched(company, None, error=f"{type(e).__name__}: {e}")
    out = _Fetched(company, fetcher, quick=bool(hints and (hints.quick or hints.browser_timeout_ms)))
    if fetcher is None:
        return out
    def run():
        with fhints.use(hints):  # the fetch runs on its own thread, so the hints are set there
            return fetcher.fetch(company, http, search_terms=criteria.workday_search_terms)

    out.started = _utc_iso()
    t0 = time.monotonic()
    try:
        with _gate_for(fetcher, gates, company):
            t0 = time.monotonic()
            out.jobs = _call_with_timeout(run, timeout)
    except Exception as e:  # FetchError, HttpError, timeout or an adapter bug: all mean "do not close jobs"
        out.error = str(e) or type(e).__name__
    out.seconds = time.monotonic() - t0
    return out


def ingest_all(
    db: Database,
    http: HttpClient,
    criteria: Criteria,
    ingest_settings: IngestSettings,
    *,
    company_ids: list[str] | None = None,
    now: datetime | None = None,
    force: bool = False,
    skip_ids: set[str] | frozenset[str] | None = None,
    stop=None,
    progress=None,
    trigger: str = "",
    phased: bool = False,
    on_phase1=None,
    on_phase=None,
    on_wake=None,
    sleep_meter: SleepMeter | None = None,
    net_probe=None,
    net_sleep=None,
    clock=None,
    wall_clock=None,
) -> IngestReport:
    """Fetch every active company that has a fetchable source (``force`` ignores the schedule; so does a run
    with explicit ``company_ids``, which is a subset by request). Each fetch is bounded by
    ``company_timeout_seconds``; ``max_run_seconds`` caps awake time and ``max_wall_seconds`` caps real time
    (sleep included). Companies a cap cuts off are listed in ``report.deferred`` (never silently dropped). API
    boards go first, Workday and browser-rendered sites after them. The run's ``fetch_run_summaries`` row is
    written at the START as 'running' and finished at the end (a killed run leaves a 'running' row that the next
    start closes as 'abandoned'); one row per company goes to ``fetch_company_results``.

    ``phased``: phase 1 reads the fast API boards, then records its own summary row (scope 'phase1') and calls
    ``on_phase1(report)`` so the Board can be refreshed at once; phase 2 (Workday and browser sites) then runs.
    ``on_phase(n)`` is told which phase is running. ``on_wake(seconds)`` is called once when the Mac is found to
    have slept (the caller waits for the network there). ``stop()`` (true = stop now) leaves the companies not yet
    started as ``report.stopped_ids``; ``progress(done, total, new_jobs)`` is called after every company."""
    now = now or datetime.now(timezone.utc)
    run_started = _utc_iso()
    report = IngestReport()
    companies = apply_overrides(db, db.list_companies(active_only=True))  # repaired boards (data/board_overrides.json) win
    if skip_ids:  # manual-only companies (data/manual_only.csv) are never fetched, whatever the sheet says
        kept = [c for c in companies if c.company_id not in skip_ids]
        report.excluded = len(companies) - len(kept)
        companies = kept
    n_active = len(companies)
    if company_ids is not None:
        report.scope = "subset"
        wanted = set(company_ids)
        known = {c.company_id for c in companies}
        report.companies_failed += [(i, "unknown or inactive company") for i in company_ids if i not in known]
        companies = [c for c in companies if c.company_id in wanted]
    elif ingest_settings.scheduled and not force:
        report.scope = "scheduled"
        companies, report.skipped_schedule = due_companies(db, companies, ingest_settings, datetime.now(timezone.utc))
    companies, unfetchable = _split_unfetchable(companies)
    report.skipped_no_url = unfetchable
    # Most valuable companies first (passing roles in the last 60 days, then any jobs, then the rest; fewest recent
    # failures breaks ties), so a run cut short has read the best ones. Per-host limits are kept by the fetch gates.
    companies = order_by_value(db, companies, now)
    lanes_on = bool(getattr(ingest_settings, "lanes", True))
    if lanes_on:  # fast API boards first, whatever their value rank (the sort is stable)
        companies = sorted(companies, key=lambda c: lane_of(c) > 0)
    hint_map = build_hints(db, companies, ingest_settings, now)
    timeout = float(ingest_settings.company_timeout_seconds or 0)
    slow_timeout = float(getattr(ingest_settings, "slow_company_timeout_seconds", 0) or 0)
    cap = float(ingest_settings.max_run_seconds or 0)
    wall_cap = float(getattr(ingest_settings, "max_wall_seconds", 0) or 0)
    injected = clock is not None and wall_clock is not None
    clock = clock or (lambda: time.monotonic())  # looked up at call time
    wall_clock = wall_clock or (lambda: time.time())
    t_start = clock()
    w_start = wall_clock()
    meter = sleep_meter or (SleepMeter(wall=wall_clock, mono=clock) if injected else SleepMeter())
    wake_lock = threading.Lock()

    run_id = 0
    try:  # the row exists from the start, so a run that dies leaves a trace
        run_id = db.start_fetch_summary(started_at=run_started, scope=report.scope, trigger=trigger,
                                        phase=1 if phased else 0, active=n_active)
        report.summary_id = run_id
    except Exception as e:  # noqa: BLE001 - recording must never stop a fetch
        log.warning("could not write the starting summary row: %s", type(e).__name__)

    def check_sleep() -> None:
        gap = meter.poll()
        if gap > 0:
            with wake_lock:
                log.warning("the Mac slept for about %d min during the run", int(gap // 60))
                if on_wake is not None:
                    try:
                        on_wake(gap)
                    except Exception:  # noqa: BLE001
                        pass
        elif wake_lock.locked():
            with wake_lock:  # another thread is waiting for the network after a sleep: wait with it
                pass

    def over_cap() -> bool:
        check_sleep()
        if wall_cap > 0 and wall_clock() - w_start > wall_cap:
            report.wall_capped = True
            return True
        return cap > 0 and clock() - t_start > cap

    outage = threading.Event()  # set once the recent attempts show the network itself is down
    sample = max(1, int(getattr(ingest_settings, "outage_sample", 40)))
    ratio = float(getattr(ingest_settings, "outage_ratio", 0.5))
    window: deque[bool] = deque(maxlen=sample)  # the latest outcomes: True = failed on DNS/connection
    totals = {"n": 0, "net": 0}
    pending_dns: list[_Fetched] = []  # lone DNS failures: decided at the end (dead domain vs outage)

    done = {"n": 0, "slept": 0}
    total_n = len(companies)

    def company_timeout(c: Company) -> float:
        h = hint_map.get(c.company_id)
        t, st = timeout, slow_timeout
        if c.ats_type == AtsType.WORKDAY and timeout > 0:  # paged list: the limit scales with its pages
            t = max(timeout, float(getattr(ingest_settings, "workday_company_timeout_seconds", 0) or 0))
            st = max(slow_timeout, float(getattr(ingest_settings, "workday_slow_company_timeout_seconds", 0) or 0))
        if h is not None and h.first_budget > 0 and st > 0:
            return min(t, st) if t > 0 else st
        return t

    def fetch(c: Company) -> _Fetched:
        if stop is not None and stop():
            return _Fetched(c, _safe_fetcher(c), error=_STOPPED)
        if outage.is_set():
            return _Fetched(c, _safe_fetcher(c), error=_OUTAGE_STOP)
        if over_cap():
            return _Fetched(c, _safe_fetcher(c), error=_DEFERRED)
        return _fetch_one(c, http, criteria, gates, company_timeout(c), hint_map.get(c.company_id))

    def confirmed_down() -> bool:
        """A burst of hard connection failures only counts once an independent reachability probe agrees. With no
        probe given (tests, library use) the burst alone decides."""
        if net_probe is None:
            return True
        return not netcheck.check_connectivity(net_probe)

    def note_outcome(fetched: _Fetched) -> bool:
        """Count this attempt towards the outage test. True = nothing is recorded for it (yet)."""
        if fetched.error == _OUTAGE_STOP:
            report.outage_skipped.append(fetched.company.company_id)
            return True
        if fetched.fetcher is None and not fetched.error:
            return False
        failed_net = fetched.jobs is None and is_hard_connection_error(fetched.error)
        totals["n"] += 1
        totals["net"] += failed_net
        window.append(failed_net)
        if len(window) == sample and sum(window) / sample > ratio and not outage.is_set():
            if confirmed_down():
                outage.set()
                report.outage_aborted = True
            else:
                window.clear()  # the internet answers: these were sites, not the network
        if fetched.jobs is not None or not fetched.error:
            return False
        if not is_outage_error(fetched.error):
            if failed_net and outage.is_set():  # e.g. connection refused once the run is known to be an outage
                report.outage_companies.append(fetched.company.company_id)
                return True
            return False
        if outage.is_set() or (not is_dns_only_error(fetched.error) and net_probe is None):
            report.outage_companies.append(fetched.company.company_id)  # offline: says nothing about the company
        else:
            pending_dns.append(fetched)  # maybe just a dead domain: decided once the whole picture is known
        return True

    def write_slept() -> None:
        delta = int(meter.total) - done["slept"]
        if delta > 0 and run_id:
            done["slept"] += delta
            report.slept_seconds = done["slept"]
            try:
                db.add_slept_seconds(run_id, delta)
            except Exception:  # noqa: BLE001
                pass

    def apply(fetched: _Fetched, pool) -> None:
        try:
            apply_one(fetched, pool)
        finally:
            done["n"] += 1
            write_slept()
            if progress is not None:
                try:
                    progress(done["n"], total_n, report.new_jobs)
                except Exception:  # noqa: BLE001 - progress is only for show
                    pass

    def apply_one(fetched: _Fetched, pool) -> None:
        if fetched.error == _STOPPED:
            report.stopped = True
            report.stopped_ids.append(fetched.company.company_id)
            return
        if fetched.error == _DEFERRED:
            report.deferred.append(fetched.company.company_id)
            return
        if note_outcome(fetched):
            return
        if fetched.fetcher is not None or fetched.error:
            report.attempted += 1
        _safe_apply(db, http, criteria, ingest_settings, fetched, now, report, pool)

    workers = max(1, ingest_settings.workers)
    gates: dict = {"workday": threading.Semaphore(max(1, ingest_settings.workday_concurrency)),
                   "browser": threading.Semaphore(max(1, ingest_settings.browser_workers))}
    per_cluster = int(getattr(ingest_settings, "workday_cluster_concurrency", 0) or 0)
    if per_cluster > 0:  # off by default: the global Workday limit above stays in force
        gates["workday_clusters"] = _ClusterGates(per_cluster, int(getattr(ingest_settings, "workday_total_concurrency", 4)))
    enrich_pool = ThreadPoolExecutor(max(1, ingest_settings.enrich_workers)) if workers > 1 else None

    def run_batch(batch: list[Company]) -> None:
        if workers == 1:
            for company in batch:
                apply(fetch(company), None)
            return
        retry: list[Company] = []
        with ThreadPoolExecutor(workers) as pool:
            futures = [pool.submit(fetch, c) for c in batch]
            for fut in as_completed(futures):  # database work happens here, on this one thread
                fetched = fut.result()
                if fetched.jobs is None and "429" in fetched.error:
                    retry.append(fetched.company)  # rate limited: try again below, after things calm down
                    continue
                apply(fetched, enrich_pool)
        if retry and not over_cap():
            log.info("retrying %d rate-limited companies one at a time", len(retry))
            _sleep(RETRY_COOLDOWN_WORKDAY_SECONDS if any(c.ats_type == AtsType.WORKDAY for c in retry)
                   else RETRY_COOLDOWN_SECONDS)
            for company in retry:
                apply(fetch(company), enrich_pool)
                _sleep(RETRY_SPACING_WORKDAY_SECONDS if company.ats_type == AtsType.WORKDAY
                       else RETRY_SPACING_SECONDS)
        else:
            for company in retry:  # cap hit before the retry: say so, do not lose them
                report.attempted += 1
                report.companies_failed.append((company.company_id, "rate limited (HTTP 429); time cap hit before the retry"))

    phases = [companies]
    if phased and lanes_on and company_ids is None:
        fast = [c for c in companies if lane_of(c) == 0]
        slow = [c for c in companies if lane_of(c) > 0]
        if fast and slow:
            phases = [fast, slow]
    service = None
    try:
        for i, batch in enumerate(phases):
            number = i + 1 if len(phases) > 1 else 0
            if on_phase is not None and number:
                try:
                    on_phase(number)
                except Exception:  # noqa: BLE001
                    pass
            if service is None and workers > 1 and any(_is_browser(c) for c in batch):
                service = start_shared_renderer(ingest_settings.browser_workers)
            run_batch(batch)
            if number == 1:  # the fast lane is done: its roles are on the Board now
                _finish_phase1(db, report, run_started, trigger, on_phase1, run_id)
        by_id = {c.company_id: c for c in companies}
        wait_min = float(getattr(ingest_settings, "wait_for_network_minutes", 0) or 0)
        while True:
            if not report.outage_aborted and totals["n"] >= 3 and totals["net"] / totals["n"] > ratio and confirmed_down():
                report.outage_aborted = True  # a short run where nearly everything failed on the network
            for f in pending_dns:
                if report.outage_aborted:
                    report.outage_companies.append(f.company.company_id)  # the network was down: not this company's fault
                else:  # the network was fine for everyone else: this one site really does not resolve
                    f.error = DEAD_DOMAIN_NOTE if is_dns_only_error(f.error) else "its site could not be reached while other sites were reachable"
                    report.attempted += 1
                    _safe_apply(db, http, criteria, ingest_settings, f, now, report, None)
            pending_dns.clear()
            if not (report.outage_aborted and net_probe is not None and wait_min > 0) or (stop is not None and stop()):
                break
            left = [i for i in dict.fromkeys(report.outage_skipped + report.outage_companies) if i in by_id]
            if not left:
                break
            say = lambda m: print(m)  # noqa: E731 - goes to the run log
            back = report.outage_resumed < 3 and netcheck.wait_for_network(
                wait_min, probe=net_probe, sleep=net_sleep or time.sleep, interval=float(getattr(ingest_settings, "outage_probe_seconds", 45.0) or 45.0), say=say)
            check_sleep()
            if not back:
                report.outage_gave_up = True
                break
            say(f"Resuming the check with the {len(left)} companies the outage left unchecked.")
            report.outage_resumed += 1
            report.outage_aborted = False
            report.outage_skipped, report.outage_companies = [], []
            outage.clear(); window.clear(); totals["n"] = totals["net"] = 0
            done["n"] = max(0, done["n"] - len(left))  # they were counted when skipped; they count once when read
            run_batch([by_id[i] for i in left])
    finally:
        if service is not None:
            stop_shared_renderer(service)
        if enrich_pool is not None:
            enrich_pool.shutdown(wait=True)
    if report.outage_aborted and not report.attempted and report.scope != "subset":
        report.scope = "aborted"  # nothing real happened: kept apart so it never passes for a "last full check"
    write_slept()
    _record_summary(db, report, started_at=run_started, active=n_active, run_id=run_id)
    return report


def _finish_phase1(db: Database, report: IngestReport, started_at: str, trigger: str, on_phase1, run_id: int) -> None:
    """Phase 1 (fast API boards) is done: write its own finished row, mark the run as in phase 2, tell the caller."""
    report.phase1_new, report.phase1_companies = report.new_jobs, report.attempted
    try:
        pid = db.start_fetch_summary(started_at=started_at, scope="phase1", trigger=trigger, phase=1,
                                     active=report.attempted)
        db.finish_fetch_summary(pid, state="done", attempted=report.attempted, ok=report.companies_ok,
                                empty=len(report.empty_ok), failed=len(report.companies_failed),
                                detail={"new": report.new_jobs, "passed": report.passed_filter})
        if run_id:
            with db.transaction() as tx:
                tx.execute("UPDATE fetch_run_summaries SET phase = 2 WHERE id = ?", (run_id,))
            from .. import checks  # per-company results now, so a run that dies in phase 2 still shows what it read
            db.record_company_results(run_id, checks.rows_from_report(db, report, run_id))
    except Exception as e:  # noqa: BLE001
        log.warning("could not record the phase 1 row: %s", type(e).__name__)
    if on_phase1 is not None:
        try:
            on_phase1(report)
        except Exception as e:  # noqa: BLE001 - a Board refresh must never stop the slow lanes
            log.warning("phase 1 hook failed: %s", type(e).__name__)


def _record_summary(db: Database, report: IngestReport, *, started_at: str, active: int, run_id: int = 0) -> None:
    """Finish (or, with no starting row, write) the run's ``fetch_run_summaries`` row, with the id lists. Never
    raises: it must not break a fetch."""
    try:
        detail = {
            "failed": [[c, e] for c, e in report.companies_failed],
            "empty": list(report.empty_ok),
            "no_source": [[c, w] for c, w in report.skipped_no_url] + [[c, "no fetcher for its ATS"]
                                                                       for c in report.skipped_unsupported],
            "deferred": list(report.deferred),
            "partial": list(report.partial_companies),
            "suppressed_closures": list(report.suppressed_closures),
            "canary": list(report.canary_warnings),
            "not_due": [[c, w] for c, w in report.skipped_schedule],
            "unverified": report.unverified,
            "outage": {"failed": len(report.outage_companies), "not_attempted": len(report.outage_skipped),
                       "aborted": report.outage_aborted, "resumed": report.outage_resumed,
                       "gave_up": report.outage_gave_up},
            "stopped": report.stopped or (report.wall_capped and report.slept_seconds > 0),
            "wall_capped": report.wall_capped,
            "slept_seconds": report.slept_seconds,
        }
        from .. import fetch_health  # maintenance info only: nothing owner-facing reads detail["health"]
        health = fetch_health.health_for_db(db)
        if health:
            detail["health"] = health
            log.info("fetch health: %s; expected-but-empty: %s", health["counts"], health["expected_empty"])
        counts = dict(attempted=report.attempted, ok=report.companies_ok, empty=len(report.empty_ok),
                      failed=len(report.companies_failed), skipped_no_source=len(detail["no_source"]),
                      deferred=len(report.deferred))
        if run_id:
            state = "stopped" if (report.stopped or report.wall_capped or report.outage_aborted) else "done"
            db.finish_fetch_summary(run_id, state=state, slept_seconds=report.slept_seconds, detail=detail, **counts)
            with db.transaction() as tx:  # the scope can change at the end ('aborted' for an outage)
                tx.execute("UPDATE fetch_run_summaries SET scope = ?, active = ? WHERE id = ?",
                           (report.scope, active, run_id))
            report.summary_id = run_id
        else:
            report.summary_id = db.record_fetch_summary(started_at=started_at, scope=report.scope, active=active,
                                                        detail=detail, **counts)
        from .. import checks
        db.record_company_results(report.summary_id, checks.rows_from_report(db, report, report.summary_id))
    except Exception as e:  # noqa: BLE001
        log.warning("could not record the fetch run summary: %s", type(e).__name__)


def _split_unfetchable(companies: list[Company]) -> tuple[list[Company], list[tuple[str, str]]]:
    """Careers sites with no usable link cannot be fetched: say so once, instead of failing every day."""
    ok: list[Company] = []
    skipped: list[tuple[str, str]] = []
    for c in companies:
        fetcher = _safe_fetcher(c)
        if isinstance(fetcher, BrowserFallbackFetcher):
            url = (c.resolved_url or c.careers_url).strip()
            if not url.lower().startswith(("http://", "https://")):
                skipped.append((c.company_id, "no careers URL"))
                continue
            if c.link_status == LinkStatus.STALE:
                skipped.append((c.company_id, "careers link is dead"))
                continue
        ok.append(c)
    return ok, skipped


def _safe_fetcher(company: Company):
    try:
        return get_fetcher(company.ats_type)
    except Exception:
        return None


LOCKED_RETRIES = 3  # SQLite already waits 30 s for the web app's writes; this many more tries if it is still locked
LOCKED_PAUSE_SECONDS = 10.0


def _safe_apply(db, http, criteria, settings, fetched: _Fetched, now, report, enrich_pool) -> None:
    try:
        for attempt in range(LOCKED_RETRIES + 1):
            try:
                _apply_fetched(db, http, criteria, settings, fetched, now, report, enrich_pool)
                break
            except sqlite3.OperationalError as e:  # the web app held the write lock too long: wait, do not fail the company
                if "locked" not in str(e).lower() or attempt == LOCKED_RETRIES:
                    raise
                log.warning("database busy while storing %s; trying again", fetched.company.company_id)
                _sleep(LOCKED_PAUSE_SECONDS)
    except Exception as e:  # one company must never stop the run
        log.exception("ingest failed for %s", fetched.company.company_id)
        report.companies_failed.append((fetched.company.company_id, f"{type(e).__name__}: {e}"))


def _apply_fetched(
    db: Database,
    http: HttpClient,
    criteria: Criteria,
    settings: IngestSettings,
    fetched: _Fetched,
    now: datetime,
    report: IngestReport,
    enrich_pool,
) -> None:
    """Everything that touches the database for one fetched company (single-threaded)."""
    company, fetcher = fetched.company, fetched.fetcher
    if fetcher is None:
        if fetched.error:
            report.companies_failed.append((company.company_id, fetched.error))
        else:
            report.skipped_unsupported.append(company.company_id)
        return
    started = fetched.started or _utc_iso()
    if fetched.jobs is None:
        log.warning("fetch failed for %s: %s", company.company_id, fetched.error)
        db.record_fetch_run(company.company_id, started_at=started, ok=False, error=fetched.error)
        report.companies_failed.append((company.company_id, fetched.error))
        return
    jobs = fetched.jobs
    partial = bool(getattr(jobs, "partial", False))
    report.timings.append((company.company_id, round(fetched.seconds, 1)))
    if partial:
        report.partial_companies.append(company.company_id)
        report.partial_info[company.company_id] = (len(jobs), str(getattr(jobs, "note", "") or ""))

    if getattr(jobs, "bot_blocked", False) and db.learn_bot_blocked(company.company_id, today=now.date().isoformat()):
        log.info("learned: %s refuses plain HTTP; it is fetched with the browser from now on", company.company_id)

    prev = db.last_successful_job_count(company.company_id)
    if not jobs and prev:
        streak = db.suspect_zero_streak(company.company_id)
        if streak + 1 < SUSPECT_ZERO_LIMIT:
            # Probably a broken fetcher or a changed page, not a company that closed every job. Record it as
            # NOT ok so the 'last good count' stays armed for the next run, and close nothing.
            report.canary_warnings.append(
                f"{company.company_id} returned 0 jobs (last run: {prev}) - possible broken fetcher "
                "or changed board; open jobs NOT closed this run"
            )
            db.record_fetch_run(company.company_id, started_at=started, ok=False,
                                error=f"{SUSPECT_ZERO}: returned 0 jobs (last good run: {prev})")
            report.companies_ok += 1
            report.ok_ids.append(company.company_id)
            return
        # the board stayed empty for several runs in a row: believe it
    ratio = settings.canary_drop_ratio
    dropped = ratio > 0 and bool(prev) and len(jobs) < prev * ratio
    if dropped:
        # A big drop is more likely a broken fetch than real closures: warn AND close nothing this run. The run is
        # recorded with a CANARY_DROP note so a drop that persists for CANARY_LIMIT runs in a row is believed.
        streak = db.error_prefix_streak(company.company_id, CANARY_DROP)
        if streak + 1 < CANARY_LIMIT:
            report.canary_warnings.append(
                f"{company.company_id} returned {len(jobs)} jobs (last run: {prev}) - large drop, "
                "check the board; no postings removed this run"
            )
            report.suppressed_closures.append(company.company_id)
        else:
            dropped = False  # the board stayed small for several runs: believe it

    # Jobs outside the allowed locations are never stored. ``jobs`` stays whole for the
    # canary checks and for mark_missing, so nothing is closed by mistake.
    storable = [dataclasses.replace(j, title=clean_title(j.title)) if clean_title(j.title) != j.title else j
                for j in jobs if location_status(j, criteria) != "out"  # provisional ones are stored
                and not is_junk_title(j.title)]  # A121: "Showing 1 location", "Applied R&D (288)", nav text
    report.dropped_location += len(jobs) - len(storable)
    new_ids, _ = db.upsert_seen_jobs(storable, now=_iso(now))
    closed: list[str] = []
    if not partial and not dropped:  # an incomplete list or a canary drop is not evidence that a job was closed
        closed = db.mark_missing(
            company.company_id, {j.job_id for j in jobs}, close_after=settings.close_after_missed_runs
        )
    # A successful fetch with zero jobs gets its own note, so `empty_fetch_streaks` can tell a quiet board from a
    # broken one without any network call.
    db.record_fetch_run(company.company_id, started_at=started, ok=True, job_count=len(jobs),
                        error=(f"{CANARY_DROP}: {len(jobs)} jobs (last good run: {prev})" if dropped
                               else "" if jobs else EMPTY_FETCH))
    if not jobs:
        if not fetched.quick and lane_of(company) == 2:  # a full render of a site that shows nothing: remember the day
            try:
                db.set_meta(_full_render_key(company.company_id), now.date().isoformat())
            except Exception:  # noqa: BLE001
                pass
        report.empty_ok.append(company.company_id)
        n = db.empty_fetch_streak(company.company_id)
        if prev or n >= EMPTY_STREAK_WARN:
            report.empty_fetches.append((company.company_id, n))
    report.companies_ok += 1
    report.ok_ids.append(company.company_id)
    report.new_jobs += len(new_ids)
    report.closed_jobs += len(closed)

    _triage_company(db, http, criteria, fetcher, company, now, report, enrich_pool)


def _triage_company(db, http, criteria, fetcher, company, now, report, enrich_pool) -> None:
    """NEW -> FILTERED_OUT, PROVISIONAL or PASSED_FILTER. Descriptions are downloaded (in parallel) only for jobs
    that already pass the cheap title/location rules (a missing location may be filled in by the detail page).
    Then jobs re-seen with changed content are re-judged (``_refilter_changed``)."""
    pending: list[tuple[JobState, Stage, str]] = []
    for state in db.list_jobs(stages=[Stage.NEW], company_id=company.company_id):
        job = state.job
        stage, reason = listing_stage(job, criteria, now=now)
        if stage != Stage.FILTERED_OUT and not job.description_text and hasattr(fetcher, "enrich"):
            pending.append((state, stage, reason))
        else:
            _settle(db, criteria, job, stage, reason, report)
    if pending:
        def work(item):
            try:
                return fetcher.enrich(item[0].job, company, http), None
            except Exception as e:
                return None, e

        results = list(enrich_pool.map(work, pending)) if enrich_pool is not None else [work(p) for p in pending]
        for (state, stage0, reason0), (enriched, err) in zip(pending, results):
            job = state.job
            if err is not None:
                if isinstance(err, RateLimitedError):
                    report.enrich_rate_limited += 1  # not a permanent failure: enrich_missing/next run retries it
                log.warning("enrich failed for %s: %s", job.job_id, err)
                report.unverified += 1  # stays NEW: the years rule never saw its text; retried next run
                continue
            db.upsert_seen_jobs([enriched], now=_iso(now))  # preserves stage
            stage, reason = listing_stage(enriched, criteria, now=now)  # detail data can carry a better location
            if not enriched.description_text.strip():
                if stage == Stage.FILTERED_OUT:  # still rejected on listing data (e.g. a location now out of Canada)
                    _settle(db, criteria, enriched, stage, reason, report)
                else:
                    report.unverified += 1  # no text: the years rule cannot run, so the job stays NEW
                continue
            report.enriched += 1
            _settle(db, criteria, enriched, stage, reason, report)
    _refilter_changed(db, criteria, now, report, company_id=company.company_id)


def _settle(db, criteria, job: Job, stage: Stage, reason: str, report: IngestReport) -> None:
    if stage != Stage.FILTERED_OUT:
        ok, dreason = check_description(job, criteria)
        if not ok:
            stage, reason = Stage.FILTERED_OUT, dreason
    db.set_stage(job.job_id, stage, filter_reason=reason)
    if stage == Stage.PASSED_FILTER:
        report.passed_filter += 1
    elif stage == Stage.PROVISIONAL:
        report.provisional += 1
    else:
        report.filtered_out += 1


def _late_block(job: Job, criteria: Criteria, rescued: bool = False) -> str:
    """Reason a SCORED / SHORTLISTED job must leave the counted list: the seniority rule, or a location that has
    moved out of Canada ('' when it stays). A missing location does not demote a job already scored."""
    if reason := rule_block(job, criteria, rescued=rescued):
        return reason
    if location_status(job, criteria) == "out":
        return f"location '{job.location}' not in allowed list"
    return ""


def _refilter_changed(db, criteria, now, report: IngestReport | None = None, *, company_id: str | None = None) -> int:
    """Re-judge open jobs whose title, location or description changed since the rules last saw them (not only
    Stage.NEW). A job that now fails leaves the counted list; one scored/shortlisted job keeps its score and
    queue row is skipped. Applied / skipped jobs and forced shortlists are only unflagged."""
    n = 0
    rescued = db.rescued_ids()  # roles the owner rescued from the reject list: no re-judge may undo that
    for state in db.jobs_needing_refilter():
        job = state.job
        if company_id and job.company_id != company_id:
            continue
        if job.job_id in rescued:
            db.clear_needs_refilter(job.job_id)
            continue
        if state.stage in (Stage.FILTERED_OUT, Stage.PASSED_FILTER, Stage.PROVISIONAL):
            stage, reason = evaluate(job, criteria, now=now)
            if stage != state.stage or reason != state.filter_reason:
                db.set_stage(job.job_id, stage, filter_reason=reason)
                n += 1
        elif state.stage in _LATE_STAGES and not state.filter_reason.startswith(FORCED_PREFIX):
            if reason := _late_block(job, criteria, rescued=job.job_id in rescued):
                db.set_stage(job.job_id, Stage.FILTERED_OUT, filter_reason=reason)
                _skip_queue(db, job.job_id)
                n += 1
        db.clear_needs_refilter(job.job_id)
    if report is not None:
        report.refiltered += n
    return n


def _skip_queue(db, job_id: str) -> int:
    q = db.get_queue(job_id)
    if q is not None and q["status"] not in (QueueStatus.SUBMITTED, QueueStatus.SKIPPED):
        db.set_queue(job_id, QueueStatus.SKIPPED, reason=q["reason"], detail=RULE_NOTE)
        return 1
    return 0


RULE_NOTE = "excluded by title rule"
FORCED_PREFIX = "forced:"  # filter_reason a job keeps when the owner shortlisted it with --force
_LATE_STAGES = [Stage.SCORED, Stage.SHORTLISTED]


@dataclass
class RefilterResult:
    passed: int = 0
    filtered: int = 0
    # old stage -> job ids the seniority rule newly excludes (scored / shortlisted, plus passed_filter)
    newly_excluded: dict[str, list[str]] = field(default_factory=dict)
    queue_skipped: int = 0
    provisional: int = 0  # location unconfirmed (stored, not counted)
    codes: dict[str, int] = field(default_factory=dict)  # reject code -> filtered-out jobs now
    newly_by_code: dict[str, int] = field(default_factory=dict)  # reject code -> jobs newly excluded by this run


def refilter_detail(
    db: Database, criteria: Criteria, *, now: datetime | None = None, dry_run: bool = False
) -> RefilterResult:
    """Re-run the rules on every open job that has not been applied to. ``dry_run`` writes nothing.

    FILTERED_OUT / PASSED_FILTER / PROVISIONAL jobs get the full listing + description check. SCORED / SHORTLISTED jobs
    (including their FIT/STRETCH tier and queue row) get the seniority rule (title and required years): a
    newly excluded one moves to FILTERED_OUT with the reason; its row and score are kept and an apply_queue
    row (unless already submitted) is marked skipped. A job the owner shortlisted with --force is left alone.
    """
    now = now or datetime.now(timezone.utc)
    res = RefilterResult()
    rescued = db.rescued_ids()  # rescued roles keep the verdict the owner gave them (is_rescued, see pipeline.rescue)
    for state in db.list_jobs(stages=[Stage.FILTERED_OUT, Stage.PASSED_FILTER, Stage.PROVISIONAL]):
        if state.job.job_id in rescued:
            res.passed += state.stage == Stage.PASSED_FILTER
            res.provisional += state.stage == Stage.PROVISIONAL
            res.filtered += state.stage == Stage.FILTERED_OUT
            continue
        stage, reason = evaluate(state.job, criteria, now=now)
        if not dry_run and (stage != state.stage or reason != state.filter_reason):
            db.set_stage(state.job.job_id, stage, filter_reason=reason)
        if stage == Stage.FILTERED_OUT and state.stage in (Stage.PASSED_FILTER, Stage.PROVISIONAL):
            res.newly_excluded.setdefault(state.stage.value, []).append(state.job.job_id)
        res.passed += stage == Stage.PASSED_FILTER
        res.provisional += stage == Stage.PROVISIONAL
        res.filtered += stage == Stage.FILTERED_OUT
        if stage == Stage.FILTERED_OUT:
            code = reason_code(reason)
            res.codes[code] = res.codes.get(code, 0) + 1
            if state.stage != Stage.FILTERED_OUT or reason_code(state.filter_reason) != code:
                res.newly_by_code[code] = res.newly_by_code.get(code, 0) + 1
    for state in db.list_jobs(stages=_LATE_STAGES):
        if state.filter_reason.startswith(FORCED_PREFIX):
            continue
        reason = _late_block(state.job, criteria, rescued=state.job.job_id in rescued)
        if not reason:
            continue
        res.newly_excluded.setdefault(state.stage.value, []).append(state.job.job_id)
        res.filtered += 1
        code = reason_code(reason)
        res.newly_by_code[code] = res.newly_by_code.get(code, 0) + 1
        if dry_run:
            continue
        db.set_stage(state.job.job_id, Stage.FILTERED_OUT, filter_reason=reason)
        res.queue_skipped += _skip_queue(db, state.job.job_id)
    if not dry_run:
        for state in db.jobs_needing_refilter():
            db.clear_needs_refilter(state.job.job_id)
    return res


def refilter(db: Database, criteria: Criteria, *, now: datetime | None = None) -> tuple[int, int]:
    """Re-run the rule filter after the user edits criteria.toml. Returns (passed, filtered)."""
    r = refilter_detail(db, criteria, now=now)
    return r.passed, r.filtered


def _iso(now: datetime) -> str:
    return now.replace(microsecond=0).isoformat()


ENRICH_PAUSE_SECONDS = 2.0


BROWSER_ENRICH_PER_RUN = 60  # default for [ingest] browser_enrich_per_run


@dataclass
class EnrichReport:
    """What one ``enrich_missing`` run did, with the reasons for jobs that stay without text."""

    enriched: int = 0
    missing: int = 0
    reasons: dict[str, int] = field(default_factory=dict)  # no_text | wall | listing | rate_limited | over_cap | unsupported
    browser_attempts: int = 0
    gave_up: int = 0  # Maybe roles left alone after too many unresolved tries (listed as "Gave up", still pickable)
    tenants_skipped: list[str] = field(default_factory=list)  # Workday tenants the DNS breaker skipped this pass
    out_of_time: bool = False  # the pass stopped at its time budget (the rest waits for the next pass)

    def count(self, reason: str) -> None:
        self.missing += 1
        self.reasons[reason] = self.reasons.get(reason, 0) + 1

    def summary(self) -> str:
        why = ", ".join(f"{k} {v}" for k, v in sorted(self.reasons.items())) or "none"
        return f"descriptions: {self.enriched} fetched, {self.missing} still missing ({why}); browser pages tried {self.browser_attempts}"


LAST_ENRICH_REPORT: EnrichReport | None = None  # the most recent run, for callers that want the breakdown


def _title_priority(title: str, terms: list[str]) -> int:
    low = title.lower()
    return sum(1 for t in terms if t and t.lower() in low)


ENRICH_BACKOFF_DAYS = 7  # a provisional role whose description read did not resolve it is not read again for this long
BACKLOG_SHARE = 3  # the normal (passed-filter) backlog is guaranteed at least 1/BACKLOG_SHARE of the browser reads per run
LOCATION_DETAIL_PER_RUN = 150  # Workday detail reads made only to find a location (the description is already stored)


def _enrich_rank(state: JobState) -> int:
    """0 location unconfirmed, 1 technical evidence pending, 2 level II pending, 3 everything else: the provisional
    roles (hidden from the main Board count) are read first, so the Maybe chip drains before the backlog does."""
    if state.stage != Stage.PROVISIONAL:
        return 3
    reason = (state.filter_reason or "").lower()
    if reason.startswith(LOCATION_UNCONFIRMED):
        return 0
    if reason.startswith(TECH_PENDING_PREFIX):
        return 1
    if reason.startswith(LEVEL_PENDING_PREFIX.lower()):
        return 2
    return 3


def _needs_location_detail(state: JobState) -> bool:
    """A provisional Workday role that has its text but still no usable place: its detail page may list it."""
    job = state.job
    return (state.stage == Stage.PROVISIONAL and job.source == "workday"
            and (state.filter_reason or "").lower().startswith(LOCATION_UNCONFIRMED)
            and (not job.location.strip() or is_placeholder_location(job.location))
            and not workday_path_location(job))


WORKDAY_ENRICH_PER_RUN = 200  # default for [ingest] workday_enrich_per_run
TENANT_BREAKER = 3  # this many connection/DNS failures in a row on one Workday tenant: skip it for the rest of the pass


def gave_up_ids(db: Database, attempts: int = 4) -> set[str]:
    """Open Maybe (provisional) roles whose description read failed to resolve them ``attempts`` times. A view
    change only: the role stays in the database, stays pickable (the owner's override), and is no longer retried."""
    if attempts <= 0:
        return set()
    return {r["job_id"] for r in db.conn.execute(
        "SELECT a.job_id FROM enrich_attempts a JOIN jobs j ON j.job_id = a.job_id "
        "WHERE a.attempts >= ? AND j.stage = ? AND j.is_open = 1", (attempts, Stage.PROVISIONAL.value))}


def gave_up_reason(attempts: int) -> str:
    return f"Couldn't confirm in {attempts} tries"


def dynamic_browser_cap(base: int, provisional: int) -> int:
    """While the Maybe backlog is over 100 roles, read more pages per pass: min(180, base + backlog / 4)."""
    return min(180, base + provisional // 4) if provisional > 100 and base > 0 else base


def enrich_missing(
    db: Database,
    http: HttpClient,
    *,
    now: datetime | None = None,
    browser_limit: int | None = None,
    priority_terms: list[str] | None = None,
    report: EnrichReport | None = None,
    criteria=None,
    budget_seconds: float = 0.0,
    dynamic_cap: bool = False,
    workday_limit: int | None = None,
    giveup_attempts: int = 0,
    rank_fn=None,
    reuse_browser: bool = True,
    browser_workers: int = 2,
    clock=time.monotonic,
    wall_clock=time.time,
) -> tuple[int, int]:
    """Fetch descriptions for live jobs that have none (an earlier enrich failed).

    With ``criteria``, every job whose text just loaded is re-judged at once (a title kept as 'technical
    evidence pending' passes or fails on its new description instead of staying hidden).

    Scores made from an empty description are meaningless, so those scores are
    cleared and the job returns to PASSED_FILTER (only if you had not decided on it).
    Jobs on browser-only sites are read at most ``browser_limit`` per run (default 60), those whose title
    matches ``priority_terms`` (the owner's title keywords) first, then by company and recency; the rest
    wait for the next run. Returns (enriched, still_missing); the per-reason breakdown goes to ``report``
    (and ``LAST_ENRICH_REPORT``).

    Maybe-backlog controls (all neutral by default): ``budget_seconds`` stops the pass cleanly after that much awake
    OR real time (the rest waits); ``dynamic_cap`` raises the browser cap while the backlog is large;
    ``workday_limit`` caps Workday detail reads; a Workday tenant failing on the network ``TENANT_BREAKER`` times
    in a row is skipped for the rest of the pass (not counted as an attempt); ``giveup_attempts`` leaves roles that
    stayed unresolved after that many tries alone; ``rank_fn(state)`` (higher first) orders roles after the stage
    rank; ``reuse_browser`` reads browser pages through one shared browser instead of launching one per page.
    """
    global LAST_ENRICH_REPORT
    now = now or datetime.now(timezone.utc)
    rep = report if report is not None else EnrichReport()
    LAST_ENRICH_REPORT = rep
    cap = BROWSER_ENRICH_PER_RUN if browser_limit is None else max(0, browser_limit)
    terms = priority_terms or []
    fetchers: dict[str, Fetcher | None] = {}
    live = db.list_jobs(stages=[Stage.PASSED_FILTER, Stage.PROVISIONAL, Stage.SCORED, Stage.SHORTLISTED])
    since = _iso(now - timedelta(days=ENRICH_BACKOFF_DAYS))
    waiting = db.recent_enrich_attempts(since)  # tried lately and still provisional: not again yet

    def due(s: JobState) -> bool:
        return not (s.stage == Stage.PROVISIONAL and s.job.job_id in waiting)

    pending = [s for s in live if not s.job.description_text.strip() and due(s)]
    location_only = [s for s in live if s.job.description_text.strip() and _needs_location_detail(s) and due(s)]
    location_only.sort(key=lambda s: (s.job.company_id, _neg(s.last_seen)))
    pending += location_only[:LOCATION_DETAIL_PER_RUN]
    gave_up = gave_up_ids(db, giveup_attempts) if giveup_attempts else set()
    for st in [x for x in pending if x.job.job_id in gave_up]:
        pending.remove(st)
        rep.gave_up += 1
        rep.count("gave_up")
    if dynamic_cap:
        cap = dynamic_browser_cap(cap, sum(1 for x in live if x.stage == Stage.PROVISIONAL))
    pending.sort(key=lambda s: (_enrich_rank(s), -(rank_fn(s) if rank_fn else 0), -_title_priority(s.job.title, terms),
                                s.job.company_id, _neg(s.last_seen)))
    t0, w0 = clock(), wall_clock()
    workday_cap = WORKDAY_ENRICH_PER_RUN if workday_limit is None else max(0, workday_limit)
    workday_reads = 0
    net_fails: dict[str, int] = {}
    broken: set[str] = set()
    shared = None  # a browser this pass started (and so must stop)
    # The provisional roles go first, but the normal backlog keeps a guaranteed share of the browser reads.
    normal_browser = sum(1 for s in pending if _enrich_rank(s) == 3 and s.job.source == "browser")
    reserve = min(-(-cap // BACKLOG_SHARE), normal_browser)
    provisional_limit = cap - reserve
    provisional_browser = 0

    def tried(st: JobState) -> None:
        if st.stage == Stage.PROVISIONAL:
            db.record_enrich_attempt(st.job.job_id, _iso(now))

    shared_urls: dict[str, int] = {}
    for s in pending:  # one URL for many jobs is a list of openings, not a posting
        shared_urls[s.job.url] = shared_urls.get(s.job.url, 0) + 1
    stop_pass = False
    for state in pending:
        job = state.job
        if not stop_pass and budget_seconds > 0 and (clock() - t0 > budget_seconds or wall_clock() - w0 > budget_seconds):
            stop_pass = rep.out_of_time = True  # a clean stop: what is left waits for the next pass
        if stop_pass:
            rep.count("budget")
            continue
        company = apply_override_for(db, db.get_company(job.company_id))
        if company is None:
            rep.count("unsupported")
            continue
        if company.company_id in broken:
            rep.count("dns")  # the tenant stopped answering on the network: not counted as an attempt
            continue
        if company.company_id not in fetchers:
            try:
                fetchers[company.company_id] = get_fetcher(company.ats_type)
            except Exception:
                fetchers[company.company_id] = None
        fetcher = fetchers[company.company_id]
        if fetcher is None or not hasattr(fetcher, "enrich"):
            rep.count("unsupported")
            continue
        is_browser = isinstance(fetcher, BrowserFallbackFetcher) and job.source == "browser"
        if is_browser:
            if rep.browser_attempts >= cap:
                rep.count("over_cap")
                continue
            if shared_urls.get(job.url, 0) > 1 and not _has_own_page(job):
                rep.count("listing")
                continue
            if _enrich_rank(state) < 3:
                if provisional_browser >= provisional_limit:
                    rep.count("over_cap")
                    continue
                provisional_browser += 1
            rep.browser_attempts += 1
            if reuse_browser and shared is None and getattr(fetcher, "_render", None) is default_render:
                try:  # one shared browser for the whole pass, not a launch per page
                    from ..fetchers import browser as _b
                    if _b._SHARED is None:
                        shared = start_shared_renderer(max(1, browser_workers))
                except Exception:  # noqa: BLE001 - fall back to a browser per page
                    shared = None
        new = None
        if company.ats_type == AtsType.WORKDAY:
            if workday_reads >= workday_cap:
                rep.count("over_cap")
                continue
            workday_reads += 1
            # The Workday fetcher paces itself per host (Retry-After, adaptive delay, bounded retries).
            # A 429 that survives that is simply left for the next run: it counts as 'still unavailable'.
            try:
                new = fetcher.enrich(job, company, http)
                net_fails[company.company_id] = 0
            except Exception as e:
                log.warning("enrich failed for %s: %s", job.job_id, e)
                limited = "429" in str(e)
                if is_connection_error(str(e)) or is_outage_error(str(e)):
                    net_fails[company.company_id] = net_fails.get(company.company_id, 0) + 1
                    if net_fails[company.company_id] >= TENANT_BREAKER:
                        broken.add(company.company_id)
                        rep.tenants_skipped.append(company.company_id)
                    rep.count("dns")  # a network problem, not the posting's: no attempt is recorded
                    continue
                rep.count("rate_limited" if limited else "no_text")
                if not limited:
                    tried(state)
                continue
        else:
            reason = "no_text"
            for attempt in range(4):  # other hosts: pause and retry on HTTP 429
                _sleep(ENRICH_PAUSE_SECONDS * (attempt + 1) if attempt else ENRICH_PAUSE_SECONDS)
                try:
                    new = fetcher.enrich(job, company, http)
                    break
                except Exception as e:
                    reason = getattr(e, "reason", "") or ("rate_limited" if "429" in str(e) else "no_text")
                    if "429" not in str(e) or attempt == 3:
                        log.warning("enrich failed for %s: %s", job.job_id, e)
                        break
            if new is None:
                rep.count(reason)
                if reason != "rate_limited":
                    tried(state)
                continue
        if not new.description_text.strip():  # the fetcher returned the job unchanged
            rep.count("no_text")
            tried(state)
            continue
        tried(state)  # if the new text does not resolve it (see _refilter_changed), it waits before the next read
        db.upsert_seen_jobs([new], now=_iso(now))
        rep.enriched += 1
        if state.score_json and not job.description_text.strip():  # scored without a description: discard the score
            db.clear_score(job.job_id)
    if shared is not None:
        stop_shared_renderer(shared)
    if criteria is not None and rep.enriched:
        _refilter_changed(db, criteria, now)
    log.info(rep.summary())
    return rep.enriched, rep.missing


def _neg(ts: str) -> tuple[int, ...]:
    """Sort key putting the most recent timestamp first (ISO strings: compare by negated code points)."""
    return tuple(-ord(c) for c in ts)


def _has_own_page(job: Job) -> bool:
    """A shared URL is still fine when the job id can build its own page (HiBob, UKG boards)."""
    host = (urlsplit(job.url).hostname or "").lower()
    return host.endswith(".careers.hibob.com") or host.startswith("recruiting.ultipro.")
