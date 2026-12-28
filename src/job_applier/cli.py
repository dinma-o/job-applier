"""Command-line interface: ``./run <command>``. See README.md for the workflow.

Each command is a thin wrapper: parse arguments, build the objects it needs
(database, HTTP client, LLM client), call one library function, print a short
human-readable result. All real logic lives in the library modules.
"""

from __future__ import annotations

import argparse
import contextlib
import dataclasses
import hashlib
import importlib.util
import json
import logging
import os
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from . import config
from .llm.base import LLMRateLimited
from .db import Database
from .llm.base import LLMError, LLMUnavailable
from .models import AppStatus, QueueReason, QueueStatus, Stage, Tier
from .net import HttpClient
from . import netcheck
from .packet import export, guidance, latex
from .packet.latex import CompileResult, LatexError

log = logging.getLogger("job_applier")


# ---------------------------------------------------------------------- helpers


class Context:
    """Lazily built shared objects for one CLI invocation."""

    def __init__(self, args: argparse.Namespace):
        self.args = args
        self.settings = config.load_settings()
        self._db: Database | None = None

    @property
    def db(self) -> Database:
        if self._db is None:
            self._db = Database(self.settings.data_dir / "jobs.db")
        return self._db

    def close(self) -> None:
        if self._db is not None:
            self._db.close()
            self._db = None

    def http(self) -> HttpClient:
        h = self.settings.http
        return HttpClient(timeout=h.timeout, retries=h.retries, min_interval_per_host=h.min_interval_per_host)

    def criteria(self):
        return config.load_criteria(self.settings)

    def profile(self):
        return config.load_profile(self.settings)

    def llm(self, task: str, *, warn_fake: bool = True):
        from .llm.factory import build_llm

        client = build_llm(self.settings, task, override_provider=getattr(self.args, "provider", None))
        if warn_fake and client.model_label.startswith("fake:"):
            log.warning("Using the FAKE model provider: scores and text are placeholders, not real. "
                        "Set [llm] provider in config/settings.toml (see README).")
        return client

    def require_job(self, job_id_or_ref: str):
        """Accept a full job_id or the short 8-character ref shown by `list`."""
        state = self.db.get_job(job_id_or_ref)
        if state is None and len(job_id_or_ref) == REF_LEN:
            matches = [s for s in self.db.list_jobs(open_only=False) if job_ref(s.job.job_id) == job_id_or_ref]
            state = matches[0] if len(matches) == 1 else None
        if state is None:
            raise ValueError(f"no job with id or ref {job_id_or_ref!r} (see `./run list`)")
        return state

    def resolve_ids(self, refs: list[str]) -> list[str]:
        return [self.require_job(r).job.job_id for r in refs]


REF_LEN = 8


def _profile_city(profile) -> str:
    """First part of the profile location (the city), for location autocompletes. Never raises."""
    try:
        return (profile.location or "").split(",")[0].strip()
    except Exception:  # noqa: BLE001
        return ""


def job_ref(job_id: str) -> str:
    """Short, stable handle for long IDs (Workday IDs are whole URL paths)."""
    return hashlib.sha1(job_id.encode()).hexdigest()[:REF_LEN]


def _today() -> str:
    return date.today().isoformat()


def _print_table(headers: list[str], rows: list[list[str]], max_width: int = 48) -> None:
    def clip(v: object) -> str:
        s = "" if v is None else str(v)
        return s if len(s) <= max_width else s[: max_width - 1] + "…"

    rows = [[clip(c) for c in r] for r in rows]
    widths = [max(len(h), *(len(r[i]) for r in rows)) if rows else len(h) for i, h in enumerate(headers)]
    print("  ".join(h.ljust(w) for h, w in zip(headers, widths)))
    print("  ".join("-" * w for w in widths))
    for r in rows:
        print("  ".join(c.ljust(w) for c, w in zip(r, widths)))


def _copy_to_clipboard(text: str) -> bool:
    """macOS clipboard via pbcopy (fixed argv, no shell). Returns False if unavailable."""
    if not shutil.which("pbcopy"):
        return False
    subprocess.run(["pbcopy"], input=text.encode(), check=True)
    return True


def _report_compile(result: CompileResult) -> None:
    print(("OK: " if result.ok else "NOT BUILT: ") + result.message)
    if result.pages is not None:
        print(f"  pages: {result.pages}")
    for w in result.warnings:
        print(f"  WARNING: {w}")


def _packet_folder(state) -> Path | None:
    return Path(state.packet_path).parent if state.packet_path else None


def resume_upload_path(folder: Path | None) -> str:
    """The file to upload to an application: the compiled PDF if it exists, else the HTML resume."""
    if folder is None:
        return ""
    for name in (latex.PDF_NAME, "resume.html"):
        if (folder / name).is_file():
            return str(folder / name)
    return ""


def _resume_version(folder: Path | None) -> str:
    """Identify exactly which PDF was submitted: its path plus a short content hash."""
    pdf = folder / latex.PDF_NAME if folder else None
    if pdf is None or not pdf.is_file():
        return ""
    return f"{pdf} (sha256 {hashlib.sha256(pdf.read_bytes()).hexdigest()[:8]})"


# --------------------------------------------------------------------- commands


def cmd_init(ctx: Context) -> int:
    s = ctx.settings
    profile = s.path(s.paths.profile)
    if profile.exists():
        print(f"✓ {profile} already exists (left untouched)")
    else:
        shutil.copyfile(s.root / "config" / "profile.example.toml", profile)
        print(f"✓ created {profile} from the FICTIONAL example. Replace it with your real experience.")
    s.data_dir  # creates data/
    print("Next: edit config/profile.toml and config/criteria.toml, point [paths] companies_source "
          "in config/settings.toml at your sheet, then run `./run import`.")
    return 0


def _doctor_latex(s) -> bool:
    """Print the LaTeX resume status. A missing engine is fine; a broken template or engine name is not."""
    r = s.resume
    if not r.latex:
        print("LaTeX resume: disabled ([resume] latex = false)")
        return True
    try:
        latex.load_template(s.path(r.template))
        found = latex.find_engine(r.engine)
    except LatexError as e:
        print(f"LaTeX resume: PROBLEM. {e}")
        return False
    print(f"LaTeX resume: enabled, template ok ({s.path(r.template)})")
    if found:
        print(f"LaTeX engine: {found[0]} ({found[1]}); run `./run latex-check` to verify it")
    else:
        print("LaTeX engine: none found. resume.tex is still written; install one to get PDFs (README: LaTeX resume)")
    return True


def _doctor_guidance(s) -> None:
    """Print the writing-guidance status (informational; nothing here can fail the check)."""
    g = guidance.load_guidance(s)
    real = [u for u in s.guidance.urls if not guidance.url_problem(u)]
    todo = len(s.guidance.urls) - len(real)
    print(f"Writing guidance: preferences file {'has text' if g.personal else 'is empty'} ({s.guidance.file}); "
          f"{len(g.sources)} saved guide(s); {len(real)} guide link(s) set"
          + (f", {todo} still a placeholder or invalid" if todo else ""))


def cmd_doctor(ctx: Context) -> int:
    s = ctx.settings
    ok = True
    print(f"Python {sys.version.split()[0]} (needs 3.11+): {'ok' if sys.version_info >= (3, 11) else 'TOO OLD'}")
    profile = s.path(s.paths.profile)
    print(f"Profile: {profile} {'ok' if profile.exists() else 'MISSING (run ./run init)'}")
    ok &= profile.exists()
    src = s.path(s.paths.companies_source)
    print(f"Companies source: {src} {'ok' if src.exists() else 'MISSING'}")
    companies = ctx.db.list_companies(active_only=False)
    print(f"Database: {len(companies)} companies, {len(ctx.db.list_jobs(open_only=True))} open jobs")
    print(f".env file: {'present' if (s.root / '.env').exists() else 'none (fine if you use no API keys)'}")
    for task in ("score", "packet", "apply"):
        try:
            label = ctx.llm(task, warn_fake=False).model_label
            note = "  (FAKE: placeholder output, choose a real provider)" if label.startswith("fake:") else ""
            print(f"LLM for {task!r}: {label}{note}")
        except LLMError as e:
            ok = False
            print(f"LLM for {task!r}: NOT READY. {e}")
    ok &= _doctor_latex(s)
    _doctor_guidance(s)
    for pkg, why in (("anthropic", "Claude provider"), ("playwright", "optional browser driver")):
        present = importlib.util.find_spec(pkg) is not None
        print(f"Optional package {pkg} ({why}): {'installed' if present else 'not installed'}")
    return 0 if ok else 1


def cmd_import(ctx: Context) -> int:
    from .sheets.sync import import_companies

    from .manual_only import manual_ids

    path = Path(ctx.args.file) if ctx.args.file else ctx.settings.path(ctx.settings.paths.companies_source)
    entries = []
    if path.exists():
        from .sheets import dedupe

        check = dedupe.check_file(path)
        entries = check.entries
        dedupe.write_report(check, ctx.settings.data_dir / "company_check.csv")
        for line in check.lines()[1:] if check.findings else []:
            print(line)
        if check.duplicates:
            if not getattr(ctx.args, "allow_duplicates", False):
                print(f"Import refused: {len(check.duplicates)} duplicate group(s) in {path}. Fix the sheet (one row per "
                      f"company; merged names go in Also Known As) or re-run with --allow-duplicates. Nothing was imported.")
                return 2
            print(f"WARNING: importing despite {len(check.duplicates)} duplicate group(s) (--allow-duplicates).")
    report = import_companies(ctx.db, path, manual_ids=manual_ids(ctx.settings))
    if entries:
        from .sheets import dedupe
        from .textutil import slugify

        for old, new in dedupe.deactivate_renamed(ctx.db, entries, slugify):
            print(f"Deactivated old database row {old!r}: the sheet now lists it as {new!r} (name or Also Known As).")
        for names in dedupe.db_name_collisions(ctx.db):
            print(f"WARNING: active database companies share one name: {', '.join(names)}")
    print(f"Imported from {path}: {report.added} added, {report.updated} updated, {len(report.skipped)} skipped")
    for reason in report.skipped:
        print(f"  skipped: {reason}")
    if report.manual_only:
        print(f"Kept inactive (manual-only, apply by email or contact page): {len(report.manual_only)} compan"
              f"{'y' if len(report.manual_only) == 1 else 'ies'}")
    if report.browser_hint:
        print(f"Marked to be fetched with the browser (sheet says 'needs browser fetcher'): {len(report.browser_hint)}")
    if report.kept_inactive:
        print(f"Kept inactive (inactive in the database; the sheet's Active column is not an explicit yes with a "
              f"careers URL): {len(report.kept_inactive)} compan{'y' if len(report.kept_inactive) == 1 else 'ies'}")
    return 0


def cmd_companies(ctx: Context) -> int:
    from .sheets import dedupe

    path = Path(ctx.args.csv) if getattr(ctx.args, "csv", None) else ctx.settings.path(ctx.settings.paths.companies_source)
    if not path.exists():
        print(f"No company sheet at {path}")
        return 1
    check = dedupe.check_file(path)
    for line in check.lines():
        print(line)
    out = ctx.settings.data_dir / "company_check.csv"
    dedupe.write_report(check, out)
    print(f"Wrote {out}")
    return 2 if check.duplicates else 0


def cmd_validate(ctx: Context) -> int:
    from .discovery.search import build_search
    from .discovery.validate import validate_all

    from .manual_only import skip_ids

    if not _network_ok(ctx, wait=False):
        return 1
    http = ctx.http()
    report = validate_all(ctx.db, http, build_search(ctx.settings, http),
                          only_unchecked=ctx.args.only_unchecked, company_ids=ctx.args.company or None,
                          skip_ids=skip_ids(ctx.db, ctx.settings),
                          is_offline=lambda: not netcheck.check_connectivity(getattr(ctx, "network_probe", None) or netcheck.probe_host))
    print(f"Checked {report.checked} companies")
    if report.offline:
        print(f"  {report.offline} not checked because the network was down; their link status is unchanged")
    print("  by link status: " + ", ".join(f"{k}={v}" for k, v in sorted(report.by_status.items())))
    print("  by ATS:         " + ", ".join(f"{k}={v}" for k, v in sorted(report.by_ats.items())))
    for company_id, problem in report.problems:
        print(f"  ! {company_id}: {problem}")
    return 0


def _network_ok(ctx, *, wait: bool = True) -> bool:
    """Before any run that needs the internet: DNS + HTTPS to a few well-known hosts. When offline, wait and retry
    (every 60 s up to [ingest] wait_for_network_minutes) and then give up with a clear line. A context with no
    settings (some tests) is treated as online. ``ctx.network_probe`` / ``ctx.sleep`` can be injected."""
    st = getattr(getattr(ctx, "settings", None), "ingest", None)
    if st is None:
        return True
    minutes = float(getattr(st, "wait_for_network_minutes", 0) or 0) if wait else 0.0
    ok = netcheck.wait_for_network(minutes, probe=getattr(ctx, "network_probe", None) or netcheck.probe_host,
                                   sleep=getattr(ctx, "sleep", None) or time.sleep)
    if not ok:
        print(f"{netcheck.SKIPPED_NOTE}: run skipped (waited {minutes:g} minutes)." if minutes else
              f"{netcheck.SKIPPED_NOTE}: nothing was fetched or changed.")
    return ok


def _skip_ids(ctx) -> set[str]:
    from .manual_only import skip_ids

    try:
        return skip_ids(ctx.db, ctx.settings)
    except Exception:  # noqa: BLE001 - some test contexts have neither
        return set()


def cmd_fetch(ctx: Context) -> int:
    from . import checks

    # The lock is taken (or taken over from the web app's pending one) BEFORE the wait for the network, and given back
    # on every way out, so an offline wait can neither be doubled by a second start nor leave a lock behind.
    try:
        with _held_lock(ctx):
            if (getattr(ctx.args, "retry_unread", False) or getattr(ctx.args, "unreached", False)) and not _fetch_ids(ctx):
                print("Nothing to retry: every company that can be retried has been read (or is cooling down).")
                return 0
            if not _network_ok(ctx):
                netcheck.write_run_status(ctx.settings.data_dir, "skipped", netcheck.SKIPPED_NOTE)
                return 1
            report = _run_fetch(ctx)
    except checks.AlreadyRunning:
        print("A check is already running. Wait for it to finish (or stop it from the app), then try again.")
        return 1
    _note_outage(ctx, report)
    for line in report.summary_lines():
        print(line)
    for c, n in ctx.db.empty_fetch_streaks():
        print(f"Empty fetches in a row: {c} x{n}")
    _notify_unchecked(ctx, report)
    return 0


def _fetch_ids(ctx) -> list[str] | None:
    """Company ids named on the command line: --company (repeatable), --companies a,b,c, --retry-unread."""
    a = ctx.args
    ids = list(getattr(a, "company", None) or [])
    ids += [x.strip() for x in (getattr(a, "companies", "") or "").split(",") if x.strip()]
    if getattr(a, "retry_unread", False):
        from . import checks

        ids += checks.retry_ids(ctx.db)
    if getattr(a, "unreached", False):
        from . import checks

        ids += checks.unreached_ids(ctx.db)
    return list(dict.fromkeys(ids)) or None


LAUNCHD_LABEL = "com.local.job-applier.daily"  # the Label in scripts/com.local.job-applier.daily.plist.example.xml
LIVENESS_MAX_SECONDS = 1800  # one liveness pass stops after this long (awake or real time); the rest waits a day
_HELD_LOCKS: set = set()  # data dirs whose fetch lock this process holds through _held_lock


def _fetch_scope(ctx) -> str:
    ids = _fetch_ids(ctx)
    return "subset" if ids else "full" if getattr(ctx.args, "force", False) else "quick"


@contextlib.contextmanager
def _held_lock(ctx):
    """Hold data/fetch.lock (taking over the web app's pending one when we carry its nonce) for the whole block, with a
    heartbeat that keeps its timestamp fresh, and release it on every way out. Re-entrant within this process.
    Raises checks.AlreadyRunning when someone else holds it."""
    from . import checks

    data_dir = getattr(getattr(ctx, "settings", None), "data_dir", None)
    if data_dir is None or str(data_dir) in _HELD_LOCKS:
        yield
        return
    if not checks.acquire_lock(data_dir, "cli", scope=_fetch_scope(ctx)):
        raise checks.AlreadyRunning("a check is already running")
    _HELD_LOCKS.add(str(data_dir))
    beat = checks.Heartbeat(data_dir).start()
    try:
        yield
    finally:
        beat.stop()
        _HELD_LOCKS.discard(str(data_dir))
        checks.release_lock(data_dir)


def _run_fetch(ctx):
    """One fetch at a time (data/fetch.lock, shared with the web app and the scheduled run); SIGTERM stops it
    gracefully: companies not yet started are recorded as not checked. Raises checks.AlreadyRunning."""
    from . import checks
    from .pipeline.ingest import ingest_all

    data_dir = getattr(ctx.settings, "data_dir", None)
    ids = _fetch_ids(ctx)
    force = bool(getattr(ctx.args, "force", False))
    scope = "subset" if ids else "full" if force else "quick"
    stop = threading.Event()
    phased = bool(getattr(ctx, "phased", False)) and not ids
    progress = checks.Progress(data_dir or Path("."), scope)
    progress.flush = (lambda: None) if data_dir is None else progress.flush
    previous = None
    with _held_lock(ctx):
        try:
            def on_term(signum, frame):  # noqa: ARG001
                stop.set()
                progress.stopping()

            try:
                previous = signal.signal(signal.SIGTERM, on_term)
            except ValueError:  # not the main thread (tests): no handler
                previous = None
            progress.flush()
            try:  # a run that died earlier left a 'running' row; its lock is gone, so close it
                n = ctx.db.abandon_running_summaries()
                if n:
                    print(f"Closed {n} earlier check(s) that never finished (marked abandoned).")
            except Exception as e:  # noqa: BLE001
                log.warning("could not close old running rows: %s", type(e).__name__)
            minutes = float(getattr(ctx.settings.ingest, "wait_for_network_minutes", 0) or 0)

            def on_wake(gap: float) -> None:  # the Mac slept: wait for the network before work resumes
                print(f"The Mac slept for about {int(gap // 60)} min; waiting for the network before going on.")
                netcheck.wait_for_network(minutes, probe=getattr(ctx, "network_probe", None) or netcheck.probe_host,
                                          sleep=getattr(ctx, "sleep", None) or time.sleep)

            return ingest_all(ctx.db, ctx.http(), ctx.criteria(), ctx.settings.ingest, company_ids=ids, force=force,
                              skip_ids=_skip_ids(ctx), stop=stop.is_set, progress=progress.update,
                              trigger=_trigger(), phased=phased, on_phase1=getattr(ctx, "on_phase1", None),
                              on_phase=progress.set_phase, on_wake=on_wake,
                              net_probe=getattr(ctx, "network_probe", None) or netcheck.probe_host,
                              net_sleep=getattr(ctx, "sleep", None))
        finally:
            if previous is not None:
                try:
                    signal.signal(signal.SIGTERM, previous)
                except ValueError:
                    pass
            if data_dir is not None:
                progress.clear()


def _trigger() -> str:
    """Who started this process: the web app (it passes a lock nonce), launchd, or someone at the command line."""
    if os.environ.get("JOB_APPLIER_LOCK_NONCE"):
        return "web"
    return "launchd" if _launched_by_launchd() else "cli"


def _launched_by_launchd() -> bool:
    return os.environ.get("XPC_SERVICE_NAME", "") == LAUNCHD_LABEL


def _crumb(ctx, outcome: str, note: str = "", crumb_id: int = 0) -> int:
    """One row per launch of ``daily`` in daily_runs, so a missed day can be told from a skipped one. With
    ``crumb_id`` the row is updated instead. Never raises (a context with no database just gets 0)."""
    try:
        db = ctx.db
        if crumb_id:
            with db.transaction() as tx:
                tx.execute("UPDATE daily_runs SET outcome = ?, note = ? WHERE id = ?", (outcome[:200], note[:500], crumb_id))
            return crumb_id
        return db.add_daily_run(trigger=_trigger(), outcome=outcome, pid=os.getpid(), note=note)
    except Exception:  # noqa: BLE001
        return 0


class _Stamped:
    """stdout wrapper for the unattended run: every line gets a time, so daily.log shows when things happened."""

    def __init__(self, inner):
        self._inner, self._start = inner, True

    def write(self, text: str) -> int:
        out = []
        for part in text.splitlines(keepends=True):
            if self._start:
                out.append(datetime.now().strftime("[%H:%M:%S] "))
            out.append(part)
            self._start = part.endswith("\n")
        self._inner.write("".join(out))
        return len(text)

    def flush(self) -> None:
        self._inner.flush()

    def __getattr__(self, name):
        return getattr(self._inner, name)


def _notify_unchecked(ctx, report) -> None:
    """Tell the owner about companies a run could not read, but only when notifications are already switched on."""
    try:
        if getattr(report, "stopped", False):
            return  # the owner stopped it on purpose
        from . import notify

        res = notify.unchecked_alert(ctx.settings, ctx.db)
        if res is not None:
            print(f"Unchecked-companies alert: {res.status}")
    except Exception as e:  # noqa: BLE001
        log.warning("unchecked-companies alert failed: %s", type(e).__name__)


def _note_outage(ctx, report) -> bool:
    """Record (for the dashboard) whether this run was stopped by an outage. True when it was."""
    try:
        if getattr(report, "outage_aborted", False):
            netcheck.write_run_status(ctx.settings.data_dir, "aborted",
                                      "Last run stopped: no internet connection (nothing was recorded as failed)")
            return True
        netcheck.write_run_status(ctx.settings.data_dir, "ok")
    except Exception:  # noqa: BLE001 - never let a note break a run
        pass
    return False


def _run_liveness(ctx: Context, company_ids: list[str] | None = None):
    from .pipeline.liveness import verify_live

    report = verify_live(ctx.db, ctx.http(), company_ids=company_ids, skip_ids=_skip_ids(ctx),
                         max_seconds=LIVENESS_MAX_SECONDS)
    for line in report.summary_lines():
        print(line)
    return report


def cmd_verify_live(ctx: Context) -> int:
    _run_liveness(ctx, getattr(ctx.args, "company", None) or None)
    return 0


def retry_locked(fn, *, tries: int = 4, pause: float = 5.0, sleep=time.sleep):
    """Run ``fn``; if the database is still locked after SQLite's own 30 s busy wait (the web app is mid-write),
    wait and try again a few times before giving up. ``fn`` must be safe to repeat (refilter is)."""
    import sqlite3

    for attempt in range(tries):
        try:
            return fn()
        except sqlite3.OperationalError as e:
            if "locked" not in str(e).lower() or attempt == tries - 1:
                raise
            print(f"The database is busy (the web app is writing); trying again in {int(pause)} s.")
            sleep(pause)


def cmd_refilter(ctx: Context) -> int:
    from .pipeline.ingest import RULE_NOTE, refilter_detail

    dry = getattr(ctx.args, "dry_run", False)
    crit = ctx.criteria()
    res = retry_locked(lambda: refilter_detail(ctx.db, crit, dry_run=dry))
    print(f"{'Would re-filter' if dry else 'Re-filtered'}: {res.passed} pass, {res.provisional} location unconfirmed, "
          f"{res.filtered} filtered out")
    for code, n in sorted(res.newly_by_code.items()):
        from .pipeline.filter import reject_label
        print(f"  newly excluded {code} ({reject_label(code)}): {n}")
    for stage, ids in sorted(res.newly_excluded.items()):
        print(f"  newly excluded from {stage}: {len(ids)}")
    if res.queue_skipped:
        print(f"  apply-queue rows marked skipped ('{RULE_NOTE}'): {res.queue_skipped}")
    return 0


def cmd_relocate(ctx: Context) -> int:
    from .pipeline.relocate import format_report, relocate

    a = ctx.args
    dry = bool(a.dry_run)
    rep = relocate(ctx.db, ctx.criteria(), None if dry else ctx.http(), limit=a.limit, source=a.source, dry_run=dry)
    print("\n".join(format_report(rep)))
    return 0


def _cmd_rescore(ctx: Context) -> int:
    from .scoring.scorer import rescore_stale

    a = ctx.args
    tiers = ("fit", "stretch") if a.tier == "all" else (a.tier,)
    kw = dict(max_input_chars=ctx.settings.llm.max_input_chars, tiers=tiers, limit=a.limit,
              max_per_run=ctx.settings.llm.max_scored_per_run)
    if a.dry_run:
        r = rescore_stale(ctx.db, None, ctx.profile(), ctx.criteria(), dry_run=True, **kw)
        typ, worst = r.est_calls
        print(f"Dry run: {r.candidates} job(s) scored under an older prompt ({'+'.join(tiers)}); "
              f"{r.selected} would be re-scored this run ({r.deferred} deferred).")
        print(f"Estimated model calls: ~{typ} typical, up to {worst} with repairs. No model was called.")
        return 0
    r = rescore_stale(ctx.db, ctx.llm("score"), ctx.profile(), ctx.criteria(), **kw)
    print(f"Re-scored {r.rescored} of {r.selected} job(s) ({r.deferred} deferred to a later run)")
    moves: dict[tuple[str, str], int] = {}
    for c in r.changes:
        moves[(c.old_tier, c.new_tier)] = moves.get((c.old_tier, c.new_tier), 0) + 1
    print(f"  tier changed: {len(r.tier_changed)}")
    for (o, n), k in sorted(moves.items()):
        print(f"    {o:8} -> {n:8} {k}{'' if o != n else '  (unchanged)'}")
    if r.dropped:
        print("  dropped:")
        for c in r.dropped:
            print(f"    {job_ref(c.job_id)}  {c.old_tier} {c.old_pct:.0%} -> {c.new_tier} {c.new_pct:.0%}")
    for job_id, err in r.failed:
        print(f"  ! {job_ref(job_id)}: {err}")
    if r.stopped_reason:
        print(f"  stopped early: {r.stopped_reason}")
    return 0


def cmd_score(ctx: Context) -> int:
    if getattr(ctx.args, "retier", False):
        from .scoring.scorer import retier

        changes = retier(ctx.db, ctx.profile(), ctx.criteria())
        print(f"Re-derived tiers from stored scores (no model calls): {len(changes)} changed")
        for jid, old_t, new_t, old_p, new_p in changes:
            print(f"  {job_ref(jid)}  {old_t} {old_p:.0%} -> {new_t} {new_p:.0%}")
        return 0
    if getattr(ctx.args, "rescore", False):
        return _cmd_rescore(ctx)
    report = _run_score(ctx, limit=ctx.args.limit)
    _print_score_report(report)
    return 0


def _run_score(ctx: Context, *, limit: int | None):
    from .pipeline.ingest import enrich_missing
    from .scoring.scorer import score_pending

    enriched, missing = enrich_missing(ctx.db, ctx.http(),
                                      browser_limit=ctx.settings.ingest.browser_enrich_per_run, criteria=_criteria_or_none(ctx))
    if enriched or missing:
        print(f"Descriptions: fetched {enriched} missing, {missing} still unavailable")
    ctx.description_summary = (enriched, missing)
    return score_pending(ctx.db, ctx.llm("score"), ctx.profile(), ctx.criteria(),
                         max_input_chars=ctx.settings.llm.max_input_chars, limit=limit,
                         min_keyword_score=ctx.settings.llm.min_keyword_score,
                         max_per_run=ctx.settings.llm.max_scored_per_run)


def _print_score_report(report) -> None:
    tiers = ", ".join(f"{k}={v}" for k, v in sorted(report.by_tier.items())) or "none"
    print(f"Scored {report.scored} jobs ({tiers})")
    if report.no_description:
        print(f"  skipped {report.no_description} job(s) with no description (cannot assess)")
    if report.below_keyword_cutoff or report.deferred:
        print(f"  not sent to the model: {report.below_keyword_cutoff} low keyword match, "
              f"{report.deferred} over the per-run cap (next run)")
    for job_id, err in report.failed:
        print(f"  ! {job_id}: {err}")
    if report.stopped_reason:
        print(f"  stopped early: {report.stopped_reason}")


def cmd_sync(ctx: Context) -> int:
    _run_sync(ctx)
    return 0


def _run_sync(ctx: Context) -> None:
    """Pull the user's edits from the workbook FIRST, then rewrite it."""
    from .sheets.sync import export_workbook, import_decisions

    path = ctx.settings.path(ctx.settings.paths.workbook)
    rep = import_decisions(ctx.db, path, ctx.criteria())
    print(f"Read decisions: {rep.shortlisted} shortlisted, {rep.skipped} skipped, {rep.applied} applied, "
          f"{rep.notes_updated} notes, {rep.apps_updated} application updates")
    for item in rep.unknown:
        print(f"  ! {item}")
    if getattr(ctx.args, "verbose", False):
        for job_id in rep.stale_ids:
            print(f"    stale: {job_id}")
    export_workbook(ctx.db, path, include_filtered=getattr(ctx.args, "include_filtered", False))
    print(f"Wrote {path}")


def cmd_list(ctx: Context) -> int:
    # Default view hides filtered-out jobs; ask for them with --stage filtered_out.
    every = getattr(ctx.args, "include_filtered", False)
    stages = [Stage(s) for s in ctx.args.stage] if ctx.args.stage else [s for s in Stage if every or s not in (Stage.FILTERED_OUT, Stage.PROVISIONAL)]
    jobs = ctx.db.list_jobs(stages=stages, open_only=not ctx.args.all)
    if ctx.args.tier:
        jobs = [j for j in jobs if j.tier and j.tier.value in ctx.args.tier]
    names = {c.company_id: c.name for c in ctx.db.list_companies(active_only=False)}
    scoring = getattr(getattr(ctx, "settings", None), "scoring", None)
    if scoring is not None and not scoring.gate and not every and not ctx.args.stage:
        return _list_eligible(ctx, jobs, names)
    rows = [
        [job_ref(j.job.job_id), j.tier.value if j.tier else "",
         f"{j.match_pct:.0%}" if j.match_pct is not None else "",
         names.get(j.job.company_id, j.job.company_id), j.job.title, j.job.location, j.stage.value]
        for j in jobs[: ctx.args.limit]
    ]
    _print_table(["ref", "tier", "match", "company", "title", "location", "stage"], rows)
    print(f"\n{len(rows)} of {len(jobs)} shown")
    return 0


def _list_eligible(ctx: Context, jobs, names: dict) -> int:
    """Score gate off: the jobs that will be tailored, in tailoring order, with 'ready to tailor / tailored / queued'."""
    from .pipeline import tailor_queue as tq

    if not ctx.args.stage and not ctx.args.all:  # default view: only what passed the rules (and has a description)
        jobs = tq.eligible(ctx.db, ctx.criteria(), log_skips=False)
    else:
        prio = {c.company_id: c.priority for c in ctx.db.list_companies(active_only=False)}
        jobs = sorted(jobs, key=lambda s: tq.order_key(s, prio.get(s.job.company_id, "") or ""))
    if ctx.args.tier:
        jobs = [j for j in jobs if j.tier and j.tier.value in ctx.args.tier]
    rows = [[job_ref(j.job.job_id), tq.label_of(ctx.db, j), j.tier.value if j.tier else "",
             f"{j.match_pct:.0%}" if j.match_pct is not None else "",
             names.get(j.job.company_id, j.job.company_id), j.job.title, j.job.location]
            for j in jobs[: ctx.args.limit]]
    _print_table(["ref", "status", "tier", "match", "company", "title", "location"], rows)
    print(f"\n{len(rows)} of {len(jobs)} shown; {tq.pace(ctx.db, ctx.settings).line()}")
    return 0


def cmd_show(ctx: Context) -> int:
    import json

    s = ctx.require_job(ctx.args.job_id)
    j = s.job
    print(f"{j.title}  (ref {job_ref(j.job_id)}, id {j.job_id})")
    print(f"  location: {j.location} [{j.remote.value}]   posted: {j.posted_at or 'unknown'}")
    print(f"  url: {j.url}")
    print(f"  stage: {s.stage.value}{'  (' + s.filter_reason + ')' if s.filter_reason else ''}"
          f"   open: {s.is_open}   first seen: {s.first_seen}")
    if s.score_json:
        score = json.loads(s.score_json)
        print(f"  tier: {score['tier']}  match: {score['match_pct']:.0%}  model: {score['model']}")
        print(f"  summary: {score['assessment']['summary']}")
        for r in score["assessment"]["requirements"]:
            mark = {"met": "✓", "partial": "~", "gap": "✗"}.get(r["status"], "?")
            req = "required" if r["required"] else "nice"
            print(f"    {mark} [{req}] {r['requirement']}  {', '.join(r['evidence_bullet_ids'])}")
        for flag in score["assessment"]["red_flags"]:
            print(f"    ! {flag}")
    if s.packet_path:
        print(f"  packet: {s.packet_path}")
    if ctx.args.description:
        print("\n" + j.description_text)
    return 0


def cmd_shortlist(ctx: Context) -> int:
    from .tracker import shortlist

    code = 0
    force = getattr(ctx.args, "force", False)
    for job_id in ctx.args.job_ids:
        try:
            shortlist(ctx.db, job_id, criteria=ctx.criteria(), force=force)
        except ValueError as e:
            print(f"refused: {e}")
            code = 1
            continue
        print(f"shortlisted {job_id}")
    return code


def cmd_skip(ctx: Context) -> int:
    from .tracker import skip

    for job_id in ctx.args.job_ids:
        skip(ctx.db, job_id)
        print(f"skipped {job_id}")
    return 0


def cmd_packet(ctx: Context) -> int:
    from .packet.generator import generate_packet

    path = generate_packet(ctx.db, ctx.llm("packet"), ctx.args.job_id, ctx.profile(), ctx.criteria(),
                           ctx.settings, force=ctx.args.force,
                           feedback=ctx.args.feedback or "")
    folder = path.parent
    print(f"Packet written: {path}")
    print(f"HTML resume: {folder / 'resume.html'} (open in Chrome, Print, Save as PDF)")
    if ctx.settings.resume.latex:
        if (folder / latex.TEX_NAME).is_file():
            print(f"LaTeX resume: {folder / latex.TEX_NAME}")
            _report_compile(latex.compile_resume(ctx.settings, folder))
        else:
            print("LaTeX resume: not written (see the warning above)")
    return 0


def cmd_applied(ctx: Context) -> int:
    from .tracker import mark_applied

    version = ctx.args.resume or _resume_version(_packet_folder(ctx.require_job(ctx.args.job_id)))
    app = mark_applied(ctx.db, ctx.args.job_id, date=ctx.args.date, resume_version=version,
                       notes=ctx.args.notes or "", source="cli")
    print(f"Tracked: {app.company} / {app.role} applied {app.date_applied}; "
          f"next: {app.next_action} on {app.next_action_date}")
    return 0


def cmd_status(ctx: Context) -> int:
    from .tracker import update_status

    app = update_status(ctx.db, ctx.args.application_id, AppStatus(ctx.args.status),
                        next_action=ctx.args.next_action, next_action_date=ctx.args.next_date,
                        notes=ctx.args.notes)
    print(f"{app.company} / {app.role}: {app.status.value}")
    return 0


def cmd_applications(ctx: Context) -> int:
    """List submitted applications with their stage and follow-up date."""
    from .web import outcomes
    for line in outcomes.applied_rows_text(outcomes.list_applications(ctx.db)):
        print(line)
    return 0


def cmd_stage(ctx: Context) -> int:
    """Move one submitted application to a stage (Applied, Online assessment, Interview, Offer, Rejected, Withdrawn)."""
    from .web import outcomes
    try:
        app = outcomes.update_stage(ctx.db, ctx.args.ref, ctx.args.stage, followup_days=ctx.settings.web.followup_days,
                                     source="cli")
    except ValueError as e:
        print(str(e))
        return 1
    print(f"{app.company} / {app.role}: {outcomes.stage_label(app.status)}"
          + (f"; follow up {app.next_action_date}" if app.next_action_date else ""))
    return 0


def cmd_digest(ctx: Context) -> int:
    _run_digest(ctx, since=ctx.args.since, extra=None, email=ctx.args.email)
    return 0


def _run_digest(ctx: Context, *, since: str | None, extra, email: bool) -> None:
    from .digest import build_digest, notify_local, send_digest_email, write_digest

    today = _today()
    since = since or (datetime.now(timezone.utc) - timedelta(days=1)).replace(microsecond=0).isoformat()
    pace = None
    if not ctx.settings.scoring.gate:
        try:
            from .pipeline import tailor_queue

            pace = tailor_queue.counts(ctx.db, ctx.settings, ctx.criteria())
        except Exception as e:  # noqa: BLE001 - the digest must not fail on a count
            print(f"Tailoring counts skipped: {type(e).__name__}")
    text = build_digest(ctx.db, since=since, today=today, extra_sections=extra, pace=pace)
    path = write_digest(text, ctx.settings, today)
    print(f"Digest written: {path}")
    if notify_local(ctx.settings, text, today, path):
        print("Local status alert sent")
    if email or ctx.settings.email.enabled:
        sent = send_digest_email(ctx.settings, text, today)
        print("Digest emailed" if sent else "Digest NOT emailed (check [email] settings and env vars)")


def _after_phase1(ctx, report) -> None:
    """The fast API boards are done and their roles are stored and filtered: refresh the dashboard now, so the Board
    shows them while Workday and the browser sites are still being read."""
    print(f"Phase 1 done: {getattr(report, 'attempted', 0)} fast boards read, {getattr(report, 'new_jobs', 0)} new roles. "
          "Workday and browser sites continue.")
    _run_dashboard(ctx, notify=False)


def _notify_finished(ctx, report) -> bool:
    """The slow phase ended: one local notification (and the phone reminder if that is already on). True = sent."""
    try:
        from . import notify

        res = notify.check_finished_alert(ctx.settings, ctx.db, report)
        if res is not None:
            print(f"Check-finished alert: {res.status}")
        return res is not None and res.ok
    except Exception as e:  # noqa: BLE001
        log.warning("check-finished alert failed: %s", type(e).__name__)
        return False


def cmd_daily(ctx: Context) -> int:
    """fetch -> score -> sync -> digest. Designed for a daily launchd/cron run. ``--if-needed`` makes it a no-op when
    a full check already finished today (launchd calls it three times a day so one missed slot is not a missed day).
    Every launch leaves a row in daily_runs, whatever happens."""
    from . import checks

    real_stdout = None
    if _launched_by_launchd() or os.environ.get("JOB_APPLIER_LOG_STAMPS"):
        real_stdout, sys.stdout = sys.stdout, _Stamped(sys.stdout)
    try:
        print(f"=== daily start {datetime.now().astimezone().isoformat(timespec='seconds')} "
              f"trigger={_trigger()} pid={os.getpid()}")
        return _daily(ctx, checks)
    finally:
        if real_stdout is not None:
            sys.stdout = real_stdout


def _nothing_needed(ctx, checks) -> bool:
    """``--if-needed``, with the lock held: True when today's full check is complete. A row still 'running' belongs
    to a process that is gone (we hold the lock), so it is closed as abandoned first. When today's run was cut short,
    only the companies it did not reach are read."""
    try:
        ctx.db.abandon_running_summaries()
        if checks.ran_today(ctx.db):
            return True
        resume = checks.resume_ids(ctx.db)
        if resume:
            ctx.args.unreached = True
            print(f"Today's check did not reach {len(resume)} companies; reading only those.")
    except Exception:  # noqa: BLE001 - when in doubt, run
        pass
    return False


def _daily(ctx, checks) -> int:
    started = datetime.now(timezone.utc).replace(microsecond=0).isoformat()
    ctx.args.force = True  # the daily run attempts every active company, whatever [ingest] scheduled says
    ctx.phased = True
    ctx.on_phase1 = lambda rep: _after_phase1(ctx, rep)
    crumb = _crumb(ctx, "started")
    outcome, report = "ok", None
    extra: list[tuple[str, list[str]]] = []
    finished_local = False
    try:
        # One lock covers the wait for the network, the fetch and the board-repair fetch.
        with _held_lock(ctx):
            if getattr(ctx.args, "if_needed", False) and _nothing_needed(ctx, checks):
                _crumb(ctx, "skipped: already ran today", crumb_id=crumb)
                print("A full check already finished today, so this slot did nothing (daily --if-needed).")
                return 0
            if not _network_ok(ctx):
                outcome = "offline"
            else:
                report = _run_fetch(ctx)
                for line in report.summary_lines():
                    print(line)
                _notify_unchecked(ctx, report)
                if _note_outage(ctx, report):
                    outcome = "outage"
                elif getattr(report, "stopped", False):
                    outcome = "stopped"
                else:
                    finished_local = _notify_finished(ctx, report)
                    extra.append(("Fetch run", report.summary_lines()))
                    _run_board_repair(ctx, extra)
    except checks.AlreadyRunning:
        _crumb(ctx, "skipped: already running", crumb_id=crumb)
        print("A check is already running, so the daily fetch was skipped (nothing was changed).")
        return 0
    except BaseException as e:
        _crumb(ctx, f"failed: {type(e).__name__}", str(e)[:200], crumb_id=crumb)
        raise
    if outcome == "offline":
        # Offline: do nothing that could look like a company problem, send no notification; the dashboard says why.
        _crumb(ctx, "skipped: offline", crumb_id=crumb)
        print(f"{netcheck.SKIPPED_NOTE}: the daily run was skipped; nothing was fetched, marked or closed.")
        netcheck.write_run_status(ctx.settings.data_dir, "skipped", netcheck.SKIPPED_NOTE)
        _run_dashboard(ctx, notify=False)
        return 0
    if outcome == "outage":
        _crumb(ctx, "stopped: network outage", crumb_id=crumb)
        print("The network went down during the run: board repair, liveness and the rest of the daily steps are "
              "skipped; no failure, link status or board status was changed for the unreached companies.")
        _run_dashboard(ctx, notify=False)
        return 0
    if outcome == "stopped":
        _crumb(ctx, "stopped", crumb_id=crumb)
        print("The fetch was stopped before it finished, so the rest of the daily run (board repair, liveness, scoring, "
              "sync, digest) was skipped. Nothing was marked failed; run it again when you are ready.")
        return 1
    try:
        live = _run_liveness(ctx)
        extra.append(("Liveness", live.summary_lines()))
    except Exception as e:  # a failed check must not stop scoring or the digest
        print(f"Liveness check skipped: {e}")
        extra.append(("Liveness check skipped", [str(e)]))
    if report.canary_warnings:
        extra.append(("Canary warnings", report.canary_warnings))
    empties = ctx.db.empty_fetch_streaks()
    if empties:
        extra.append(("Companies with consecutive empty fetches (count only, no network)",
                      [f"{c}: {n} in a row" for c, n in empties]))
    _run_daily_score(ctx, extra)
    _run_sync(ctx)
    _run_leads_weekly(ctx)
    _run_digest(ctx, since=started, extra=extra, email=False)
    _run_dashboard(ctx, notify=not finished_local)  # the finish alert already said it, locally
    _notify_iphone(ctx)
    _crumb(ctx, "ran", crumb_id=crumb)
    return 0


def _criteria_or_none(ctx):
    """The rules, so freshly loaded descriptions are re-judged at once; None when the context has none."""
    get = getattr(ctx, "criteria", None)
    try:
        return get() if callable(get) else None
    except Exception:  # noqa: BLE001 - a broken criteria file must not stop the description fetch
        return None


def _enrich_kwargs(ctx, minutes: float | None = None) -> dict:
    """The Maybe-backlog settings for one description pass: a time budget, the dynamic browser cap, the Workday read
    cap and the give-up count (all from [ingest])."""
    st = ctx.settings.ingest
    m = float(st.enrich_budget_minutes if minutes is None else minutes)
    return dict(browser_limit=st.browser_enrich_per_run, criteria=_criteria_or_none(ctx), budget_seconds=m * 60,
                dynamic_cap=st.enrich_dynamic_cap, workday_limit=st.workday_enrich_per_run,
                giveup_attempts=st.enrich_giveup_attempts, browser_workers=max(1, st.browser_workers))


def cmd_enrich(ctx: Context) -> int:
    """Read the descriptions that are missing (the Maybe backlog first), within a time budget, then stop cleanly."""
    from . import checks
    from .pipeline import ingest as _ing

    if not _network_ok(ctx, wait=False):
        return 1
    rep = _ing.EnrichReport()
    try:
        with _held_lock(ctx):
            got, still = _ing.enrich_missing(ctx.db, ctx.http(), report=rep,
                                             **_enrich_kwargs(ctx, getattr(ctx.args, "budget_minutes", None)))
    except checks.AlreadyRunning:
        print("A check is already running. Try again when it has finished.")
        return 1
    print(f"Descriptions: fetched {got}, {still} still missing. {rep.summary()}")
    if rep.out_of_time:
        print("Stopped at the time budget; run `./run enrich` again to carry on.")
    if rep.gave_up:
        print(f"{rep.gave_up} roles are listed as gave up (still pickable): {_ing.gave_up_reason(ctx.settings.ingest.enrich_giveup_attempts)}")
    return 0


def _run_daily_score(ctx: Context, extra: list[tuple[str, list[str]]]) -> None:
    """The daily scoring step. With [scoring] enabled = false it makes no model call (it only reads descriptions)."""
    if not ctx.settings.scoring.enabled:
        print("Scoring is off ([scoring] enabled = false); `./run score` ranks jobs when you want it.")
        try:
            from .pipeline.ingest import enrich_missing

            got, still = enrich_missing(ctx.db, ctx.http(), **_enrich_kwargs(ctx))
            extra.append(("Job descriptions", [f"fetched {got} that were missing",
                                               f"{still} still unavailable: these are not tailored until they load"]))
        except Exception as e:  # noqa: BLE001 - never stop the digest
            print(f"Description fetch skipped: {type(e).__name__}")
        return
    try:
        score_report = _run_score(ctx, limit=ctx.args.score_limit)
        _print_score_report(score_report)
        got, still = getattr(ctx, "description_summary", (0, 0))
        if got or still:
            extra.append(("Job descriptions", [f"fetched {got} that were missing",
                                               f"{still} still unavailable: these cannot be scored until they load"]))
        if score_report.stopped_reason:
            extra.append(("Scoring stopped early", [score_report.stopped_reason]))
    except LLMError as e:  # e.g. cloud provider blocked or Ollama not running: still sync + digest
        print(f"Scoring skipped: {e}")
        extra.append(("Scoring skipped", [str(e)]))


def _run_board_repair(ctx, extra: list[tuple[str, list[str]]] | None = None):
    """Daily self-healing of job boards, right after fetch. Never raises; log lines only (the digest and dashboard
    read data/board_overrides.json themselves). Repaired boards are fetched once now so today's run sees their jobs."""
    try:
        if not getattr(ctx.settings.boards, "enabled", False):
            return None
        from .boards import repair

        try:
            terms = list(ctx.criteria().workday_search_terms)
        except Exception:  # noqa: BLE001 - Workday verification then uses an empty term list
            terms = []
        rep = repair.run(ctx.db, ctx.settings, search_terms=terms)
        for line in rep.summary_lines():
            print(line)
        if rep.repaired:
            try:
                from .pipeline.ingest import ingest_all

                ingest_all(ctx.db, ctx.http(), ctx.criteria(), ctx.settings.ingest,
                           company_ids=[r.company_id for r in rep.repaired], force=True)
            except Exception as e:  # noqa: BLE001
                print(f"Fetch of repaired boards skipped: {type(e).__name__}")
        return rep
    except Exception as e:  # noqa: BLE001 - the daily run must not fail because of this step
        print(f"Board repair skipped: {type(e).__name__}")
        return None


def _run_dashboard(ctx: Context, *, notify: bool = False) -> Path | None:
    """Refresh data/dashboard/index.html; with notify, show one local macOS notification. Never email."""
    from . import dashboard

    try:
        path, summary = dashboard.generate(ctx.db, ctx.settings)
    except Exception as e:  # the dashboard must never fail the daily run
        print(f"Dashboard skipped: {type(e).__name__}: {e}")
        return None
    print(f"Dashboard written: {path}")
    if notify and ctx.settings.notify.macos_notification:
        script = f"display notification {json.dumps(summary)} with title {json.dumps('Job applier ' + _today())}"
        try:
            subprocess.run(["osascript", "-e", script], check=False, timeout=10, capture_output=True)
        except (OSError, subprocess.SubprocessError) as e:
            log.warning("notification failed: %s", type(e).__name__)
    return path


def cmd_track_sync(ctx: Context) -> int:
    from .mailtrack import track

    print(track.cmd_track_sync(ctx.db, dict(os.environ)))
    return 0


def cmd_track_review(ctx: Context) -> int:
    from .mailtrack import track

    print(track.cmd_track_review(ctx.db))
    return 0


def cmd_track_match(ctx: Context) -> int:
    from .mailtrack import track

    print(track.cmd_track_match(ctx.db, ctx.args.message_id, ctx.args.job_ref_or_id))
    return 0


def cmd_dashboard(ctx: Context) -> int:
    path = _run_dashboard(ctx)
    if path is None:
        return 1
    if not ctx.args.no_open:
        try:
            subprocess.run(["open", str(path)], check=False, timeout=10)
        except (OSError, subprocess.SubprocessError) as e:
            print(f"Could not open the page ({type(e).__name__}); open {path} yourself")
    return 0


def cmd_resume(ctx: Context) -> int:
    """Compile (and with --regenerate, first rebuild) the LaTeX resume of an existing packet."""
    state = ctx.require_job(ctx.args.job_id)
    folder = _packet_folder(state)
    if folder is None:
        raise ValueError("no packet for this job yet; run `./run packet <ref>` first")
    if ctx.args.engine:
        ctx.settings.resume = dataclasses.replace(ctx.settings.resume, engine=ctx.args.engine)
    if ctx.args.regenerate:
        profile = ctx.profile()
        city = latex.resume_city(state.job.location)  # the location line follows the job's city
        if city:
            profile = dataclasses.replace(profile, location=city)
        print(f"Regenerated {latex.regenerate_tex(ctx.settings, folder, profile)} "
              "from the packet and your current profile (no AI call)")
        result = latex.fit_to_page(ctx.settings, folder, profile)  # trims to the page limit, like a new packet
    else:
        result = latex.compile_resume(ctx.settings, folder)
    _report_compile(result)
    if result.ok:
        print(f"Upload this file: {result.pdf_path}")
    return 0 if result.ok else 1


def cmd_guidance(ctx: Context) -> int:
    """`guidance fetch` downloads the configured guides; `guidance show` prints what the model will see."""
    s = ctx.settings
    if ctx.args.action == "fetch":
        if not s.guidance.urls:
            print("No guide links set. Add them under [guidance] urls in config/settings.toml.")
            return 0
        results = guidance.fetch_guides(s, ctx.http())
        for r in results:
            print(f"{'OK     ' if r.ok else 'SKIPPED' if r.skipped else 'FAILED '} {r.url}")
            print(f"        {r.message}" + (f": {r.path} ({r.chars} characters)" if r.path else ""))
        if any(r.ok for r in results):
            print("\nOpen the saved files and delete anything that is not writing advice (menus, ads). "
                  "You can also write your own notes into data/guidance/<name>.md.")
        return 1 if any(not r.ok and not r.skipped for r in results) else 0
    block, notes = guidance.render_guidance(guidance.load_guidance(s), ctx.args.feedback or "", s.guidance)
    print(block or "(no guidance yet: write preferences in config/writing_guidance.md, pass --feedback, "
                   "or run `./run guidance fetch` after setting real links)")
    for n in notes:
        print(f"note: {n}")
    return 0


def cmd_latex_check(ctx: Context) -> int:
    """Build your real profile plus a deliberately nasty test entry on THIS machine."""
    s = ctx.settings
    if ctx.args.engine:
        s.resume = dataclasses.replace(s.resume, engine=ctx.args.engine)
    out = s.data_dir / "latex-check"
    result = latex.self_test(s, ctx.profile(), out)
    print(f"Template: {s.path(s.resume.template)} (body marker and all macros present)")
    if result.message == latex.NO_ENGINE_HELP:
        print("NOT BUILT: no LaTeX engine found on PATH. Install one (README, 'LaTeX resume'), "
              "then run `./run latex-check` again.")
    else:
        _report_compile(result)
    if result.ok:
        print(f"Open {result.pdf_path}. The last entry should show symbols like % # _ {{}} \\ literally.")
    else:
        print(f"Generated source for inspection: {out / latex.TEX_NAME}")
    return 0 if result.ok else 1


# ---- apply (human-in-the-loop form filling) ------------------------------------


def cmd_apply_extract(ctx: Context) -> int:
    from .apply.extract_js import extract_script

    script = extract_script()
    out = ctx.settings.data_dir / "apply" / "extract.js"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(script)
    copied = ctx.args.copy and _copy_to_clipboard(script)
    print(f"Extract script saved to {out}" + (" and copied to the clipboard." if copied else "."))
    print("1. Open the application form in Chrome, press Cmd+Option+J (DevTools Console).")
    print("2. Paste the script and press Enter (Chrome may ask you to type 'allow pasting' first).")
    print("3. The field list is copied to your clipboard. Then run:")
    print("     pbpaste | ./run apply map <job_id>")
    return 0


def cmd_apply_map(ctx: Context) -> int:
    from .apply.answer_bank import load_bank
    from .apply.fields import parse_snapshot
    from .apply.mapper import build_plan
    from .apply.session import review_table, save_plan

    state = ctx.require_job(ctx.args.job_id)
    raw = Path(ctx.args.file).read_text() if ctx.args.file else sys.stdin.read()
    snapshot = parse_snapshot(raw)
    try:
        llm = ctx.llm("apply")
    except LLMUnavailable as e:
        print(f"LLM unavailable ({e}); free-text questions will be left for you.")
        llm = None
    resume = resume_upload_path(_packet_folder(state))
    plan = build_plan(snapshot, job=state.job, company=ctx.db.get_company(state.job.company_id),
                      profile=ctx.profile(), bank=load_bank(ctx.settings.path(ctx.settings.paths.answer_bank)),
                      llm=llm, resume_path=resume)
    saved = save_plan(plan, ctx.settings)
    print(review_table(plan))
    print(f"\n(plan file: {saved})")
    print(f"\nPlan saved. Next: ./run apply fill-script {job_ref(state.job.job_id)} --copy, then paste into the console.")
    return 0


def cmd_apply_fill(ctx: Context) -> int:
    from .apply.fill_js import fill_script
    from .apply.session import load_plan, plan_path

    script = fill_script(load_plan(ctx.settings, ctx.args.job_id))
    out = plan_path(ctx.settings, ctx.args.job_id).with_name("fill.js")
    out.write_text(script)
    copied = ctx.args.copy and _copy_to_clipboard(script)
    print(f"Fill script saved to {out}" + (" and copied to the clipboard." if copied else "."))
    print("Paste it into the DevTools Console on the form. It fills fields and highlights them; it never submits.")
    print("Review orange fields, upload your resume, complete any CAPTCHA, then click Submit yourself.")
    ref = job_ref(ctx.args.job_id)
    print(f"Afterwards: ./run applied {ref}   and optionally: ./run apply learn {ref}")
    return 0


def cmd_apply_learn(ctx: Context) -> int:
    from .apply.session import learn_from_plan, load_plan

    n = learn_from_plan(load_plan(ctx.settings, ctx.args.job_id), ctx.settings)
    print(f"Added {n} drafted answers to {ctx.settings.paths.answer_bank} with approved=no. "
          "Review them and change approved to yes to reuse them.")
    return 0


def _select_for_apply(ctx: Context):
    from . import autoapply as aa
    from .pipeline.filter import rule_block

    s = ctx.settings
    if ctx.args.refs:
        states = []
        for r in ctx.args.refs:
            st = ctx.require_job(r)
            block = rule_block(st.job, ctx.criteria(), rescued=st.job.job_id in ctx.db.rescued_ids())
            if block and not getattr(ctx.args, "force", False):
                print(f"  skipped {r}: {block} (pass --force to override)")
                continue
            if block:
                print(f"  WARNING: forcing {r} against the rules: {block}")
                from .tracker import shortlist
                st = shortlist(ctx.db, st.job.job_id, criteria=ctx.criteria(), force=True)
            states.append(st)
    else:
        min_match = ctx.args.min_match if ctx.args.min_match is not None else s.auto.min_match_pct
        if not s.scoring.gate:
            _enrich_and_report_pace(ctx)
        states = aa.select_jobs(ctx.db, s, min_match=min_match, limit=ctx.args.limit or s.auto.max_per_run,
                                max_years=getattr(ctx.criteria(), "max_required_years", 0), criteria=ctx.criteria())
        if getattr(ctx.args, "unattended", False):
            # a job already parked, filled or finished is not redone; only new or failed ones are
            # a FAILED job is retried only while it is under the [auto] max_attempts cap
            cap = s.auto.max_attempts
            done, capped = set(), 0
            for r in ctx.db.list_queue():
                if r["status"] != QueueStatus.FAILED:
                    done.add(r["job_id"])
                elif r["attempts"] >= cap:
                    done.add(r["job_id"])
                    capped += 1
            states = [st for st in states if st.job.job_id not in done]
            if capped:
                print(f"  {capped} failed job(s) skipped: already tried {cap} times "
                      "(`./run review --requeue <ref>` to reset one).")
    return states


def _enrich_and_report_pace(ctx: Context) -> None:
    """Score gate off: read the descriptions that are missing (existing enrichment) before choosing, then say
    how the daily pace stands. A job still without a description is skipped (logged), never tailored."""
    from .pipeline import tailor_queue
    from .pipeline.ingest import enrich_missing

    try:
        got, still = enrich_missing(ctx.db, ctx.http(), browser_limit=ctx.settings.ingest.browser_enrich_per_run, criteria=_criteria_or_none(ctx))
        if got or still:
            print(f"Descriptions: fetched {got} missing, {still} still unavailable (those are skipped)")
    except Exception as e:  # noqa: BLE001 - a failed fetch must not stop the jobs that already have text
        print(f"Description fetch skipped: {type(e).__name__}")
    print(tailor_queue.pace(ctx.db, ctx.settings).line())


def _drop_closed(ctx: Context, states):
    from .pipeline.liveness import verify_live

    verify_live(ctx.db, ctx.http(), company_ids=sorted({st.job.company_id for st in states}))
    still_open = {st.job.job_id for st in ctx.db.list_jobs(open_only=True)}
    for st in states:
        if st.job.job_id not in still_open:
            print(f"  skipped (posting closed): {st.job.title}")
            ctx.db.set_queue(st.job.job_id, QueueStatus.FAILED, reason=QueueReason.CLOSED, detail="posting closed")
    return [st for st in states if st.job.job_id in still_open]


def _short_error(e: BaseException) -> str:
    """Type name plus a short one-line message: enough to diagnose, too short to leak page content."""
    msg = " ".join(str(e).split())[:200]
    return f"{type(e).__name__}: {msg}" if msg else type(e).__name__


def _already_applied(ctx: Context, jid: str) -> bool:
    """A job with a row in `applications` is done: never open its form again."""
    if ctx.db.get_application(jid) is None:
        return False
    print("  already tracked as applied; not opening it again.")
    ctx.db.set_queue(jid, QueueStatus.SUBMITTED, detail="already in applications")
    return True


def _prepare_for(ctx: Context, state, llm, *, reuse: bool):
    """Reuse the packet and resume already on disk when asked; otherwise build them."""
    from . import autoapply as aa

    if reuse or (not ctx.settings.scoring.gate and not getattr(ctx.args, "regenerate", False)):
        # score gate off: a job already tailored is never redone
        found = aa.load_prepared(ctx.db, state, ctx.settings, ctx.profile())
        if found is not None:
            print("  reusing prepared packet and resume (use `review --regenerate` to rebuild)")
            return found
    return aa.prepare(ctx.db, llm, state, ctx.profile(), ctx.criteria(), ctx.settings,
                      critique=not ctx.args.no_critique)


_CONSENT_LABEL = re.compile(r"\b(agree|consent|acknowledg\w*|certify|attest|i have read|i understand|privacy|terms)\b", re.I)


def required_blockers(required_empty: list[str]) -> list[str]:
    """Required fields still empty, minus consent/acknowledgement ticks (the owner's own click by design)."""
    return [r for r in required_empty if not _CONSENT_LABEL.search(r)]


def _apply_one(ctx: Context, state, i: int, n: int, *, unattended: bool, llm, apply_llm, reuse: bool = False,
               hooks=None) -> None:
    """One job, start to finish. Unattended: fill as far as possible without a person, park it, never wait.

    Any Exception from prepare or the browser is recorded here and the batch goes on.
    KeyboardInterrupt is deliberately not caught.

    ``hooks`` (the web worker only; duck-typed: handoff, browser_ctx, park): the worker's own hand-off, its
    long-lived browser context and the review-page callback. With hooks nothing ever prompts on the terminal."""
    from . import autoapply as aa
    from .apply.answer_bank import load_bank
    from .apply.browser import run_application
    from .apply.mapper import build_plan
    from .apply.session import save_plan

    s = ctx.settings
    job = state.job
    jid = job.job_id
    company = ctx.db.get_company(job.company_id)
    name = company.name if company else job.company_id

    def _q(status, **kw):
        """Set the queue status and keep the job folder's application.json in step (best effort)."""
        ctx.db.set_queue(jid, status, **kw)
        try:
            aa.sync_status(ctx.db, s, state, name)
        except Exception:  # noqa: BLE001 - a status file must never break an application run
            log.debug("could not update application.json for %s", jid, exc_info=True)
    print(f"\n[{i}/{n}] {name} - {job.title}  (ref {job_ref(jid)}, match {(state.match_pct or 0):.0%})")
    if _already_applied(ctx, jid):
        return
    try:
        prepared = _prepare_for(ctx, state, llm, reuse=reuse)
    except LLMRateLimited as e:
        # the model provider is busy or briefly down: not this job's fault, so it does not use up one of its tries
        print(f"  provider busy ({_short_error(e)}); left for the next run")
        return
    except Exception as e:  # noqa: BLE001 - one job's prepare problem must not stop the batch
        print(f"  skipped: {_short_error(e)}")
        _q(QueueStatus.FAILED, reason=QueueReason.PREPARE_FAILED, detail=_short_error(e))
        return
    for kind, path in prepared.exported.items():
        print(f"  {kind}: {path}")
    for note in prepared.notes:
        print(f"  note: {note}")
    if getattr(ctx.args, "prepare_only", False):
        return
    url = aa.application_url(job, company, ctx.db.get_apply_override(job.job_id))
    if not url:
        print("  no application URL; apply by hand with the packet")
        _q(QueueStatus.FAILED, reason=QueueReason.NO_URL, detail="no application URL")
        return

    def make_plan(snapshot):
        cover_path = prepared.exported.get("cover")
        try:
            cover_note = Path(cover_path).read_text(encoding="utf-8") if cover_path else ""
        except OSError:
            cover_note = ""
        plan = build_plan(snapshot, job=job, company=company, profile=ctx.profile(),
                          bank=load_bank(s.path(s.paths.answer_bank)), llm=apply_llm, resume_path=prepared.pdf,
                          cover_note=cover_note)
        save_plan(plan, s)
        try:
            export.write_fill_plan(s, job, name, plan)
        except Exception:  # noqa: BLE001
            log.debug("could not write fill-plan.md", exc_info=True)
        return plan

    def approve(summary):
        print(f"  filled {summary.filled} fields; uploaded: {', '.join(summary.uploaded) or 'none'}")
        for label, items in (("needs your review", summary.needs_review),
                             ("still empty (required)", summary.required_empty),
                             ("you must do", summary.manual)):
            if items:
                print(f"  {label}:")
                for it in items:
                    print(f"    - {it}")
        if summary.captcha:
            print("  CAPTCHA present: solve it in the browser BEFORE approving.")
        print(f"  screenshot: {summary.screenshot}")
        print("  Review the browser window; fix anything you like there.")
        while True:
            ans = input(f"  Type 'submit' to submit to {name}, 'hold' to finish by hand, 'skip' to abandon: ").strip().lower()
            if ans == "submit" and not _acknowledge_risky(s, jid):
                print("  not submitted: tick every answer, or type hold to finish by hand")
                continue
            if ans in ("submit", "hold", "skip"):
                return ans
            print("  please type exactly: submit, hold or skip")

    def learn_cb(snapshot, plan, values):
        from .apply.learn import learn

        entries = learn(s, plan, snapshot, values, job_id=jid, company_name=name)
        if entries:
            ready = sum(e.approved for e in entries)
            print(f"  learned {len(entries)} answer(s) for next time ({ready} ready to use, "
                  f"{len(entries) - ready} need your OK in config/answer_bank.csv)")

    if unattended:
        # nothing may prompt or approve: safe stand-ins that can never submit
        approve_cb, hold_cb, assist_cb = (lambda summary: "skip"), (lambda: None), (lambda msg: None)
    else:
        approve_cb = approve
        hold_cb = lambda: input("  Press Enter here when you are done with the browser window... ")  # noqa: E731
        assist_cb = lambda msg: input(f"  {msg} Press Enter here when done... ")  # noqa: E731
    cover_path = prepared.exported.get("cover")
    try:
        cover_text = Path(cover_path).read_text(encoding="utf-8") if cover_path else ""
    except OSError:
        cover_text = ""
    hand = (getattr(hooks, "handoff", None) if hooks is not None else _handoff_for(ctx, jid, name)) if unattended else None
    try:
        result = run_application(
            url, s.path(s.auto.browser_profile), make_plan, resume_pdf=prepared.pdf,
            screenshot_path=export.job_folder(s, job, name) / "filled.png", approve=approve_cb,
            hold=hold_cb, headless=ctx.args.headless, learn=None if unattended else learn_cb,
            assist=assist_cb, unattended=unattended, cover_note=cover_text,
            profile_city=_profile_city(ctx.profile()),
            profile_location=(ctx.profile().location or ""),
            login=_login_config(ctx), handoff=hand,
            browser_ctx=getattr(hooks, "browser_ctx", None), park=getattr(hooks, "park", None),
            escalate=getattr(hooks, "escalate", None), cover_path=str(cover_path or ""),
            skip_complete=bool(getattr(hooks, "reopen", False)),  # resuming: steps the account already holds are not refilled
        )
    except Exception as e:  # noqa: BLE001 - Playwright, timeouts, OS errors: park it and go on
        print(f"  failed: {_short_error(e)}")
        _q(QueueStatus.FAILED, reason=QueueReason.BROWSER_ERROR, detail=_short_error(e))
        return
    print(f"  result: {result.status}" + (f" ({result.reason})" if result.reason else ""))
    if result.plan is not None:  # the plan on disk should show what the page really got (uploads, cover note)
        try:
            export.write_fill_plan(s, job, name, result.plan)
        except Exception:  # noqa: BLE001
            log.debug("could not rewrite fill-plan.md", exc_info=True)
    for note in result.summary.notes:
        print(f"  note: {note}")
    detail = "; ".join(result.summary.notes[-2:])
    if result.status == "failed":
        _q(QueueStatus.FAILED, reason=result.reason or QueueReason.BROWSER_ERROR,
                         detail=detail or result.reason or "failed")
        print("  failed; it will be retried on a later run (up to the [auto] max_attempts cap)")
        return
    if unattended and hooks is None and result.status in ("held", "submit_unconfirmed"):
        # cannot happen unattended, but never ask a question if it does
        _q(QueueStatus.NEEDS_HUMAN, reason=QueueReason.STUCK, detail=detail or result.status)
        print("  parked: needs you; handle it with `./run review`")
        return
    if result.status == "needs_human":
        _q(QueueStatus.NEEDS_HUMAN, reason=result.reason, detail=detail)
        print("  parked: needs you; handle it with `./run review`")
        return
    if result.status == "ready_to_review":
        missing = required_blockers(result.summary.required_empty)
        if missing:  # a required field is empty: it is not ready, whatever the page looks like
            _q(QueueStatus.NEEDS_HUMAN, reason=QueueReason.NEEDS_INPUT, detail="required and empty: " + "; ".join(missing))
            print("  parked: required fields are empty; handle it with `./run review`")
            return
        _q(QueueStatus.READY_TO_REVIEW, detail=detail)
        print("  filled and ready: `./run review` to look it over and decide")
        return
    done = result.status == "submitted"
    if result.status in ("submit_unconfirmed", "held"):
        q = "No confirmation page detected. Did the application go through?" if result.status == "submit_unconfirmed" \
            else "Did you submit it?"
        done = False if hooks is not None else input(f"  {q} [y/N]: ").strip().lower() == "y"
    if done:
        aa.record_applied(ctx.db, state, prepared, "auto-filled via ./run autoapply", ctx.settings.web.followup_days)
        _q(QueueStatus.SUBMITTED)
        print("  tracked as applied")
    elif result.status == "skipped":
        _q(QueueStatus.SKIPPED)
    elif result.status == "closed":
        _q(QueueStatus.FAILED, reason=QueueReason.CLOSED, detail=detail)
    elif result.status in ("needs_login", "no_form"):
        _q(QueueStatus.NEEDS_HUMAN,
                         reason=QueueReason.LOGIN if result.status == "needs_login" else QueueReason.NO_FORM, detail=detail)
    else:
        _q(QueueStatus.HELD, detail=detail or ("No confirmation page detected" if result.status == "submit_unconfirmed" else ""))


def _handoff_for(ctx: Context, job_id: str, company: str):
    """The hand-off for one job when ``[handoff] enabled``; None otherwise (behaviour as before)."""
    s = ctx.settings
    if not s.handoff.enabled:
        return None
    from . import notify
    from .apply.handoff import Handoff

    def alert(who: str, reason: str) -> None:
        notify.handoff_needed(s, who, reason)

    print(f"  hand-off on: a human step keeps the browser open for up to {s.handoff.wait_minutes} min")
    return Handoff(data_dir=s.data_dir, wait_minutes=s.handoff.wait_minutes, notify=alert, company=company, job_id=job_id)


def cmd_web(ctx: Context) -> int:
    """The private web app: board, queue and hand-off (127.0.0.1 only; phone access via Tailscale Serve)."""
    from .web.commands import run_command

    return run_command(ctx)


def _acknowledge_risky(settings, job_id: str, ask=input) -> bool:
    """Every answer that is a default, a model guess or flagged must be confirmed one by one before a typed submit."""
    from .web import review
    try:
        items = review.ack_items(review.load_plan_checked(settings, job_id))
    except review.PlanUnavailable:  # fail closed: answers that cannot be checked are not submitted
        print(f"  {review.PLAN_UNAVAILABLE}")
        return False
    for it in items:
        ans = ask(f"  Checked: {it['label']} = {it['value']}  ({it['note'] or it['source']})  [y/N] ").strip().lower()
        if ans not in ("y", "yes"):
            return False
    return True


def cmd_handoff(ctx: Context) -> int:
    """Show the jobs waiting at a human step, or signal one to resume or skip."""
    from .apply import handoff as h
    a = ctx.args
    for ref in a.resume or []:
        jid = ctx.require_job(ref).job.job_id
        h.signal_resume(jid, ctx.settings.data_dir)
        print(f"  resume signalled for {job_ref(jid)}")
    for ref in a.skip or []:
        jid = ctx.require_job(ref).job.job_id
        h.signal_skip(jid, ctx.settings.data_dir)
        print(f"  skip signalled for {job_ref(jid)}")
    if a.list or not (a.resume or a.skip):
        items = h.list_waiting(ctx.settings.data_dir)
        if not items:
            print("Nothing waiting at a human step.")
        for it in items:
            print(f"  {job_ref(it['id'])}  {it['company'] or '-':24} {it['reason']:12} {it['minutes_left']:.0f} min left")
    return 0


def _apply_all(ctx: Context, states, *, unattended: bool, reuse: bool = False) -> int:
    states = _drop_closed(ctx, states)
    if not states:
        print("No eligible jobs: every candidate is closed. Run `./run fetch` for fresh postings.")
        return 0
    print(f"{len(states)} job(s) queued" + (" (unattended: nothing waits for you, nothing is submitted)." if unattended else "."))
    llm = ctx.llm("packet")
    try:
        apply_llm = ctx.llm("apply")
    except LLMUnavailable:
        apply_llm = None
    for i, state in enumerate(states, 1):
        try:
            _apply_one(ctx, state, i, len(states), unattended=unattended, llm=llm, apply_llm=apply_llm,
                       reuse=reuse)
        except Exception as e:  # noqa: BLE001 - belt and braces: one job never stops the loop
            print(f"  failed: {_short_error(e)}")
            try:
                ctx.db.set_queue(state.job.job_id, QueueStatus.FAILED, reason=QueueReason.BROWSER_ERROR,
                                 detail=_short_error(e))
            except Exception:  # noqa: BLE001
                pass
    if unattended:
        _print_queue_counts(ctx)
    _notify_iphone(ctx)
    return 0


def _notify_iphone(ctx: Context) -> None:
    """One summary reminder for anything waiting on you. Never fails the run."""
    try:
        from . import notify
        res = notify.alert_pending(ctx.db, ctx.settings)
        if res is not None:
            print(f"iPhone alert: {res.status}")
    except Exception as e:  # noqa: BLE001
        log.warning("iphone alert failed: %s", type(e).__name__)


def cmd_notify_test(ctx: Context) -> int:
    """Send one harmless test reminder, or with --dry-run show what would be sent."""
    from . import notify
    cfg = ctx.settings.notify
    if ctx.args.dry_run:
        print("AppleScript (values are passed as arguments, never inside the script):")
        print("\n".join("  " + l for l in notify.SCRIPT_LINES))
        new, title, body = notify.pending_summary(ctx.db, ctx.settings)
        print(f"\nList: {cfg.reminders_list}   iphone setting: {cfg.iphone}")
        print("Summary for the current queue (nothing sent):")
        print(f"  Title: {title}\n  Body:\n" + "\n".join("    " + l for l in body.splitlines())
              if new else "  nothing new to alert")
        return 0
    print("Sending a test reminder to the Reminders list '%s'." % cfg.reminders_list)
    print("First run: macOS asks 'Terminal wants to control Reminders'. Click Allow.")
    print("iPhone: Reminders must be enabled in iCloud settings and notifications allowed for Reminders.")
    print("Expect it in about a minute: 'Job applier test: if you see this on your iPhone, alerts work'.")
    res = notify.reminders("Job applier test: if you see this on your iPhone, alerts work",
                           "Test only. Nothing to do.", list_name=cfg.reminders_list)
    print(f"Result: {res.status}" + (f" ({res.detail})" if res.detail else ""))
    if cfg.iphone != "reminders":
        print("Alerts are still off. After the test works, set iphone = \"reminders\" under [notify] in config/settings.toml.")
    return 0 if res.ok else 1


def _print_queue_counts(ctx: Context) -> None:
    rows = ctx.db.list_queue([QueueStatus.NEEDS_HUMAN, QueueStatus.READY_TO_REVIEW])
    needs = sum(r["status"] == QueueStatus.NEEDS_HUMAN for r in rows)
    print(f"\nQueue: {needs} need you, {len(rows) - needs} ready to review. Run `./run review`.")


def cmd_autoapply(ctx: Context) -> int:
    """Packet + critique + named resume + browser fill; you approve each submission."""
    states = _select_for_apply(ctx)
    if not states:
        if not ctx.settings.scoring.gate:
            from .pipeline import tailor_queue

            pc = tailor_queue.pace(ctx.db, ctx.settings)
            print(f"No jobs to tailor now ({pc.line()}). Jobs that passed the rules are tailored newest first.")
            return 0
        print("No eligible jobs (FIT, not applied). Run `./run score` first, or pass refs.")
        return 0
    return _apply_all(ctx, states, unattended=bool(ctx.args.unattended))


def cmd_probe(ctx: Context) -> int:
    """Read-only measurement of how many application pages the form automation can handle."""
    from .apply import probe
    from .apply.answer_bank import load_bank

    a = ctx.args
    return probe.run_command(
        ctx.db, ctx.profile(), load_bank(ctx.settings.path(ctx.settings.paths.answer_bank)), ref_of=job_ref,
        limit=a.limit, ats=a.ats or "", tier=a.tier, seed=a.seed, json_path=a.json or "", compare_path=a.compare or "", refs=a.refs or "")


def _review_requeue(ctx: Context) -> int:
    """Forget the queue row for these jobs so the next autoapply treats them as new."""
    for ref in ctx.args.requeue:
        state = ctx.require_job(ref)
        ctx.db.reset_queue(state.job.job_id)
        print(f"  requeued {job_ref(state.job.job_id)}: {state.job.title}")
    return 0


def cmd_review(ctx: Context) -> int:
    """Your sitting: jobs that need you first, then filled ones, then held ones to reopen."""
    if getattr(ctx.args, "requeue", None):
        return _review_requeue(ctx)
    order = [QueueStatus.NEEDS_HUMAN, QueueStatus.READY_TO_REVIEW, QueueStatus.HELD]
    rows = ctx.db.list_queue(order)
    rows.sort(key=lambda r: (order.index(r["status"]), r["updated_at"]))
    if ctx.args.list or not rows:
        if not rows:
            print("Nothing waiting. Run `./run autoapply --unattended` to prepare jobs.")
        for r in ctx.db.list_queue():
            st = ctx.db.get_job(r["job_id"])
            label = f"{st.job.title}" if st else r["job_id"]
            why = f" ({r['reason']})" if r["reason"] else ""
            print(f"  {r['status']:16}{why:15} tries={r['attempts']} {job_ref(r['job_id'])}  {label}")
        return 0
    states = [st for st in (ctx.db.get_job(r["job_id"]) for r in rows) if st]
    for r in rows:
        print(f"  {r['status']:16} ({r['reason'] or 'ok'}) {job_ref(r['job_id'])}")
    return _apply_all(ctx, states, unattended=False, reuse=not getattr(ctx.args, "regenerate", False))


# ---------------------------------------------------------------- employer accounts (saved logins)


def _login_config(ctx: Context):
    """Vault + profile email for the browser's login hand-off. The vault only acts on hosts you consented to."""
    from .apply.browser import LoginConfig
    from .apply.vault import Vault
    try:
        prof = ctx.profile()
        acct = getattr(ctx.settings, "accounts", None)  # [accounts] auto_create supersedes per-host consent (D44 reversed)
        return LoginConfig(vault=Vault(ctx.settings.data_dir), email=prof.email or "", name=prof.name or "",
                           phone=getattr(prof, "phone", "") or "",
                           auto_create=bool(acct and acct.auto_create), allowed=bool(acct.allowed) if acct else True,
                           keychain_signin=bool(acct.keychain_signin) if acct else True,
                           max_new_per_day=int(acct.max_new_per_day) if acct else 10)
    except Exception:  # noqa: BLE001 - no profile: no saved-login help, the plain hand-off still works
        return None


def _account_host(raw: str) -> tuple[str, bool]:
    """Exact host from a hostname or a pasted URL; (host, was_url). Wildcards and junk raise ValueError."""
    from urllib.parse import urlsplit
    from .apply.vault import DomainError, normalize_domain
    raw = (raw or "").strip()
    if "*" in raw or raw.startswith(".") or raw.startswith("*"):
        raise ValueError("wildcards are not allowed: give one exact host, e.g. acme.wd5.myworkdayjobs.com")
    was_url = "://" in raw
    if was_url:
        raw = urlsplit(raw).hostname or ""
    elif "/" in raw:
        raise ValueError("give a host name or a full https URL, not a partial path")
    try:
        return normalize_domain(raw), was_url
    except DomainError as e:
        raise ValueError(str(e)) from e


def cmd_accounts(ctx: Context) -> int:
    from .apply.vault import Vault
    if getattr(ctx.args, "action", None) == "allow":  # typing this IS the consent for that one exact host (D44)
        try:
            host, _ = _account_host(getattr(ctx.args, "host", "") or "")
        except ValueError as e:
            log.error("%s", e)
            return 1
        Vault(ctx.settings.data_dir).record_consent(host)
        print(f"{host}: account creation allowed for this exact host only (not its parent or sibling hosts)")
        return 0
    st = Vault(ctx.settings.data_dir).status()
    creds = {c["domain"]: c for c in st["credentials"]}
    hosts = sorted(set(st["consent"]) | set(creds) | set(st["sessions"]))
    if not hosts:
        print("no employer accounts yet; they are created automatically when a site asks (settings [accounts] auto_create)")
        return 0
    print(f"  {'host':44} {'consent':8} {'login':10} session")
    for h in hosts:
        c = creds.get(h)
        login = "-" if c is None else ("pending" if c["pending"] else "saved")
        print(f"  {h:44} {'yes' if h in st['consent'] else 'no':8} {login:10} {'yes' if h in st['sessions'] else 'no'}")
    return 0


def cmd_account_consent(ctx: Context) -> int:
    # Compatibility only: [accounts] auto_create = true (the default) supersedes per-host consent (D44 reversed).
    # This still records consent, which matters only when auto_create is switched off.
    from .apply.vault import Vault
    try:
        host, was_url = _account_host(ctx.args.host)
    except ValueError as e:
        log.error("%s", e)
        return 1
    if was_url:
        print(f"That is a URL; consent is per exact host. Host: {host}")
        if input(f"  Use {host}? [y/N]: ").strip().lower() != "y":
            print("nothing recorded")
            return 1
    q = (f"Let the tool fill sign-in and create-account forms on {host} using the profile email and a "
         f"generated password stored in your macOS Keychain? You still tick every consent box, press Create "
         f"yourself, and do any CAPTCHA or code. [y/N]: ")
    if input(q).strip().lower() != "y":
        print("nothing recorded")
        return 1
    Vault(ctx.settings.data_dir).record_consent(host)
    print(f"recorded for {host} only (not its parent or sibling hosts)")
    return 0


def cmd_account_confirm(ctx: Context) -> int:
    from .apply.vault import Vault, VaultError
    try:
        host, _ = _account_host(ctx.args.host)
        Vault(ctx.settings.data_dir).confirm_account(host)
    except (ValueError, VaultError) as e:
        log.error("%s", e)
        return 1
    print(f"{host}: saved login marked as a live account")
    return 0


def cmd_account_forget(ctx: Context) -> int:
    from .apply.vault import Vault, VaultError
    try:
        host, _ = _account_host(ctx.args.host)
        removed = Vault(ctx.settings.data_dir).forget(host)
    except (ValueError, VaultError) as e:
        log.error("%s", e)
        return 1
    print(f"{host}: credential, session and consent removed" if removed else f"{host}: nothing was stored")
    return 0


def _run_leads_weekly(ctx) -> None:
    """Daily hook: once a week, when [leads] enabled and weekly are both true, read the public lead lists (suggestions
    only). Never raises and prints at most one line."""
    try:
        from .leads import suggest

        note = suggest.weekly_run(ctx.db, ctx.settings, ctx.criteria)
        if note:
            print(note)
    except Exception as e:  # noqa: BLE001 - a lead list can never break the daily check
        print(f"Lead lists skipped: {type(e).__name__}")


def cmd_leads(ctx: Context) -> int:
    """Public lead lists that only SUGGEST companies. Never adds one; the Add button on /suggestions does that."""
    from .leads import suggest
    from .sheets.dedupe import name_key

    a = ctx.args
    if a.leads_cmd == "fetch":
        if not ctx.settings.leads.enabled:
            print("Lead lists are off. Set [leads] enabled = true and add sources in config/settings.local.toml.")
            return 1
        if not ctx.settings.leads.sources:
            print("No sources: add [leads] sources = [...] to config/settings.local.toml.")
            return 1
        r = suggest.fetch_leads(ctx.db, ctx.settings, ctx.criteria())
        print(f"Read {r['read']} of {r['sources']} sources ({r['rows']} rows): {r['suggested']} suggestions. "
              "Nothing was added to your company list.")
        return 0
    if a.leads_cmd == "list":
        rows = ctx.db.lead_suggestions()
        for r in rows:
            print(f"{r['name']}: {r['reason']} [{r['ats'] or 'ats unknown'}] ({r['source']})")
        if not rows:
            print("No suggestions. Run `./run leads fetch` (needs [leads] enabled = true).")
        return 0
    if a.leads_cmd == "dismiss":
        key = name_key(a.name)
        if not key:
            print("Give a company name.")
            return 1
        ctx.db.dismiss_lead(key)
        print(f"Dismissed '{a.name}': it will not be suggested again.")
        return 0
    return 1


def cmd_boards(ctx: Context) -> int:
    from .boards import repair
    from .boards.overrides import store_for_db

    store = store_for_db(ctx.db)
    if store is None:
        print("No data folder.")
        return 1
    a = ctx.args
    if a.boards_cmd == "list":
        for line in repair.format_list(ctx.db, store):
            print(line)
        return 0
    if a.boards_cmd == "forget":
        found = [c for c in ctx.db.list_companies(active_only=False)
                 if a.company.strip().lower() in (c.company_id.lower(), c.name.strip().lower())]
        cid = found[0].company_id if found else a.company
        if store.forget(cid):
            print(f"{found[0].name if found else cid}: override removed; the sheet's value applies again")
            return 0
        print(f"{a.company}: no override")
        return 1
    if a.boards_cmd == "reset-outage":
        return _boards_reset_outage(ctx, store, dry_run=a.dry_run)
    if a.boards_cmd == "import":
        rep = repair.import_csv(ctx.db, ctx.settings, Path(a.file), trust=a.trust, store=store,
                                search_terms=list(ctx.criteria().workday_search_terms))
        for line in rep.summary_lines():
            print(line)
        return 0
    # repair
    rep = repair.run(ctx.db, ctx.settings, dry_run=a.dry_run, limit=a.limit, only=a.company, store=store,
                     search_terms=list(ctx.criteria().workday_search_terms))
    if a.dry_run:
        print(f"Dry run: no network, nothing written. {rep.candidates} unresolved candidate(s), oldest-attempted first:")
        for line in rep.plan:
            print(line)
        return 0
    for line in rep.summary_lines():
        print(line)
    return 0


def _boards_reset_outage(ctx, store, *, dry_run: bool) -> int:
    """Revert board statuses that an offline run set to 'unresolved'. Backs up the file first (once per day)."""
    from .boards import repair

    if not dry_run and store.path.is_file():
        bak = store.path.with_name(f"{store.path.name}.bak-outage-{datetime.now().strftime('%Y%m%d')}")
        if bak.exists():
            print(f"Backup already exists: {bak.name} (kept as it is)")
        else:
            shutil.copy2(store.path, bak)
            os.chmod(bak, 0o600)
            print(f"Backed up {store.path.name} to {bak.name}")
    res = repair.reset_outage(ctx.db, store, dry_run=dry_run)
    print(("Dry run, nothing written. " if dry_run else "") + res.summary_lines()[0])
    return 0


def cmd_links(ctx: Context) -> int:
    """`links report`: one verdict per active company from stored data only (no network)."""
    from .discovery import validate
    from .manual_only import manual_ids

    rows = validate.build_link_report(ctx.db, skip_ids=manual_ids(ctx.settings))
    path = Path(ctx.args.csv) if getattr(ctx.args, "csv", None) else ctx.settings.data_dir / "link_report.csv"
    validate.write_link_report(rows, path)
    counts = validate.verdict_counts(rows)
    print(f"Wrote {path} ({len(rows)} companies, from stored data; no network)")
    for k in (validate.WORKS, validate.WORKS_BROWSER, validate.LOADS_NO_JOBS, validate.DEAD, validate.BLOCKED, validate.UNKNOWN):
        print(f"  {k}: {counts.get(k, 0)}")
    return 0


def cmd_health(ctx: Context) -> int:
    """`health`: companies that read 0 jobs although they should have some. Maintenance only, no network."""
    from . import fetch_health

    items = fetch_health.analyse(ctx.db)
    if getattr(ctx.args, "json", False):
        print(fetch_health.to_json(items))
    else:
        print(fetch_health.format_report(items, verbose=not getattr(ctx.args, "brief", False)))
    return 0


def cmd_skills(ctx: Context) -> int:
    """Refresh the skills tables behind the Insights page (free: no model, no network)."""
    from . import skills

    n = skills.refresh(ctx.db, ctx.settings)
    print(f"Skills refreshed: {n['skills']} in the taxonomy, {n['jobs_with_text']} roles with text, "
          f"{n['jobs_with_score']} roles with scored requirements, {n['job_skill_rows']} role-skill rows, "
          f"{n['profile_skills']} profile skills.")
    return 0


# ------------------------------------------------------------------------ parser


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="./run", description="Personal job search pipeline (see README.md).")
    p.add_argument("-v", "--verbose", action="store_true", help="debug logging")
    sub = p.add_subparsers(dest="command", required=True, metavar="<command>")

    def add(name: str, func, help_text: str) -> argparse.ArgumentParser:
        sp = sub.add_parser(name, help=help_text, description=help_text)
        sp.set_defaults(func=func)
        return sp

    def add_provider(sp: argparse.ArgumentParser) -> None:
        sp.add_argument("--provider", help="override [llm] provider for this run (fake, ollama, gemini, ...)")

    sp = add("accounts", cmd_accounts, "list employer hosts with consent / saved login / session status (never shows secrets); "
             "`accounts allow <host>` records consent to create an account on that one exact host")
    sp.add_argument("action", nargs="?", choices=["allow"], help="allow: record consent for one exact host")
    sp.add_argument("host", nargs="?", help="exact host, e.g. acme.wd5.myworkdayjobs.com")
    sp = add("account-consent", cmd_account_consent,
             "allow the tool to fill sign-in and create-account forms on ONE exact host, using the profile email and a "
             "generated password kept in your macOS Keychain (asks y/N; no wildcards)")
    sp.add_argument("host", help="exact host, e.g. acme.wd5.myworkdayjobs.com (a pasted URL is reduced to its host)")
    sp = add("account-confirm", cmd_account_confirm,
             "after YOU ticked the boxes and pressed Create on the filled form: mark that host's saved login as a live account")
    sp.add_argument("host")
    sp = add("account-forget", cmd_account_forget,
             "delete the saved login, saved session and consent for one host")
    sp.add_argument("host")
    sp = add("leads", cmd_leads, "public lead lists that only suggest companies: fetch / list / dismiss (never adds one)")
    lsub0 = sp.add_subparsers(dest="leads_cmd", required=True, metavar="<action>")
    lsub0.add_parser("fetch", help="read the sources in [leads] sources (needs [leads] enabled = true; the only network step)")
    lsub0.add_parser("list", help="show open suggestions")
    lp0 = lsub0.add_parser("dismiss", help="never suggest this company again")
    lp0.add_argument("name")
    sp = add("boards", cmd_boards, "self-heal job-board sources: list / repair / forget / import (never edits your sheet)")
    bsub = sp.add_subparsers(dest="boards_cmd", required=True, metavar="<action>")
    bsub.add_parser("list", help="overrides, recent unresolved attempts and hosts being left alone")
    bp = bsub.add_parser("repair", help="find and verify real boards for failing, empty or unknown companies")
    bp.add_argument("--dry-run", action="store_true", help="no network: print the candidates and what would be tried")
    bp.add_argument("--limit", type=int, help="try only the first N candidates (default: all, within the request and time caps)")
    bp.add_argument("--company", help="one company (name or id), even if it was tried recently")
    bp = bsub.add_parser("forget", help="remove one override; the sheet's value applies again")
    bp.add_argument("company")
    bp = bsub.add_parser("reset-outage", help="undo 'unresolved' board statuses set by runs made while offline "
                                              "(backs up board_overrides.json first)")
    bp.add_argument("--dry-run", action="store_true", help="show the counts; change nothing")
    bp = bsub.add_parser("import", help="import verified=yes, high/med confidence rows from a research boards.csv")
    bp.add_argument("file")
    bp.add_argument("--trust", action="store_true", help="skip the fetcher check (the company-name check still runs)")
    sp = add("links", cmd_links, "link report: works / loads_no_jobs / dead / blocked per company, from stored data (no network)")
    lsub = sp.add_subparsers(dest="links_cmd", required=True, metavar="<action>")
    lp = lsub.add_parser("report", help="write data/link_report.csv")
    lp.add_argument("--csv", help="write the report here instead of data/link_report.csv")
    sp = add("health", cmd_health, "maintenance: companies that read 0 jobs although they should have some, by job system (no network)")
    sp.add_argument("--json", action="store_true", help="machine-readable output")
    sp.add_argument("--brief", action="store_true", help="counts only, no company lists")
    add("track-sync", cmd_track_sync, "read job emails from your Gmail tracker feed and update application status")
    add("track-review", cmd_track_review, "list tracker emails that matched no job, and the last sync status")
    sp = add("track-match", cmd_track_match, "link one tracker email to a job")
    sp.add_argument("message_id")
    sp.add_argument("job_ref_or_id", help="the job's id (see ./run show)")
    sp = add("dashboard", cmd_dashboard, "write data/dashboard/index.html (today's view) and open it")
    sp.add_argument("--no-open", action="store_true", help="write the page but do not open it")
    add("init", cmd_init, "create config/profile.toml and data/")
    sp = add("notify-test", cmd_notify_test, "send one test reminder to your iPhone (via Apple Reminders)")
    sp.add_argument("--dry-run", action="store_true", help="print the AppleScript and the summary for the current queue; send nothing")
    add_provider(add("doctor", cmd_doctor, "check configuration and model setup"))

    sp = add("import", cmd_import, "import companies from your spreadsheet (.xlsx or .csv)")
    sp.add_argument("--file", help="path to the sheet (default: [paths] companies_source)")
    sp.add_argument("--allow-duplicates", action="store_true", help="import even when the sheet has duplicate companies (warns)")

    sp = add("companies", cmd_companies, "company list tools")
    csub = sp.add_subparsers(dest="companies_cmd", required=True, metavar="<action>")
    cp = csub.add_parser("check", help="find duplicate companies and shared careers links; writes data/company_check.csv")
    cp.add_argument("--csv", help="path to the sheet (default: [paths] companies_source)")

    sp = add("validate", cmd_validate, "check careers links, detect each company's ATS, recover stale links")
    sp.add_argument("--only-unchecked", action="store_true")
    sp.add_argument("--company", action="append", help="company_id (repeatable)")

    sp = add("fetch", cmd_fetch, "fetch jobs from every company and apply the rule filter")
    sp.add_argument("--force", action="store_true", help="ignore the schedule: check every company now")
    sp.add_argument("--company", action="append", help="company_id (repeatable)")
    sp.add_argument("--companies", default="", help="company_ids separated by commas (a retry of just those)")
    sp.add_argument("--unreached", action="store_true",
                    help="check only the companies a stopped check never got to")
    sp.add_argument("--retry-unread", action="store_true",
                    help="retry every company the latest check could not read (the ones worth another try)")

    sp = add("verify-live", cmd_verify_live, "check each open job is still posted; close the ones that are gone")
    sp.add_argument("--company", action="append", help="company_id (repeatable)")

    sp = add("refilter", cmd_refilter, "re-run the rule filter after editing config/criteria.toml")
    sp.add_argument("--dry-run", action="store_true", help="count what would change, write nothing")

    sp = add("relocate", cmd_relocate, "re-read the location of open jobs whose location is empty or '2 Locations'")
    sp.add_argument("--limit", type=int, default=300, help="most jobs to try this run (default 300)")
    sp.add_argument("--source", choices=["workday", "browser", "jsonld"], help="only this source")
    sp.add_argument("--dry-run", action="store_true", help="count per source; no requests, no writes")

    sp = add("score", cmd_score, "LLM-score jobs that passed the filter (fit / stretch / skip)")
    sp.add_argument("--limit", type=int)
    sp.add_argument("--retier", action="store_true",
                    help="re-derive tiers from stored scores after a rule change (no model calls)")
    sp.add_argument("--rescore", action="store_true",
                    help="re-score fit/stretch jobs scored under an older prompt version")
    sp.add_argument("--tier", choices=["fit", "stretch", "all"], default="all", help="with --rescore")
    sp.add_argument("--dry-run", action="store_true", help="with --rescore: count only, no model calls")
    add_provider(sp)

    sp = add("sync", cmd_sync, "read your decisions from data/workbook.xlsx, then rewrite it")
    sp.add_argument("--include-filtered", action="store_true", help="also list filtered-out jobs")

    sp = add("list", cmd_list, "list jobs in the terminal")
    sp.add_argument("--stage", action="append", choices=[s.value for s in Stage])
    sp.add_argument("--tier", action="append", choices=[t.value for t in Tier])
    sp.add_argument("--all", action="store_true", help="include closed jobs")
    sp.add_argument("--include-filtered", action="store_true",
                    help="also list jobs the rule filter dropped (hidden by default; they still have refs)")
    sp.add_argument("--limit", type=int, default=50)

    sp = add("autoapply", cmd_autoapply, "packet + critique + named resume + browser fill; you approve each submit")
    sp.add_argument("refs", nargs="*", help="job refs; default: every open FIT job not yet applied to")
    sp.add_argument("--min-match", type=float, default=None, help="minimum match (0-1), default from [auto]")
    sp.add_argument("--limit", type=int, default=None, help="max jobs this run, default [auto] max_per_run")
    sp.add_argument("--force", action="store_true", help="queue refs even if the title/years rule excludes them")
    sp.add_argument("--prepare-only", action="store_true", help="build packets and resumes, do not open the browser")
    sp.add_argument("--no-critique", action="store_true", help="skip the critique-and-improve rounds")
    sp.add_argument("--headless", action="store_true", help="hidden browser (testing only; you cannot review)")
    sp.add_argument("--unattended", action="store_true",
                    help="fill as far as possible without you; park jobs that need you (see `review`); never submits")
    add_provider(sp)

    sp = add("web", cmd_web, "private web app (127.0.0.1 only): run | setup | pair | devices")
    sp.add_argument("action", nargs="?", choices=["run", "setup", "pair", "devices"], default="run")
    sp.add_argument("--no-worker", action="store_true", help="viewing only: do not start the tailor-and-fill worker")
    sp.add_argument("--port", type=int, help="override [web] port")
    sp.add_argument("--revoke", metavar="ID", help="with 'devices': revoke one paired device")
    sp.add_argument("--revoke-all", action="store_true", help="with 'devices': revoke every paired device")

    add("applications", cmd_applications, "submitted applications: stage and follow-up date")
    sp = add("stage", cmd_stage, "set an application's stage: Applied | Online assessment | Interview | Offer | Rejected | Withdrawn")
    sp.add_argument("ref", help="the ref shown by `./run applications`")
    sp.add_argument("stage", help="stage name (quote it if it has a space)")

    sp = add("web-devices", cmd_web, "list paired web devices; --revoke ID or --revoke-all signs them out")
    sp.set_defaults(func_name="web-devices", action="devices", no_worker=False, port=None)
    sp.add_argument("--revoke", metavar="ID", help="revoke one paired device")
    sp.add_argument("--revoke-all", action="store_true", help="revoke every paired device (sign out all)")

    sp = add("handoff", cmd_handoff, "jobs waiting with the browser open at a human step (needs [handoff] enabled)")
    sp.add_argument("--list", action="store_true", help="show the waiting jobs (the default)")
    sp.add_argument("--resume", action="append", metavar="REF", help="tell a waiting job you finished the step")
    sp.add_argument("--skip", action="append", metavar="REF", help="tell a waiting job to give up and park")

    sp = add("review", cmd_review, "your sitting: do the steps parked for you, then decide on the filled applications")
    sp.add_argument("--list", action="store_true", help="show the apply queue and exit")
    sp.add_argument("--regenerate", action="store_true", help="rebuild packet and resume instead of reusing them")
    sp.add_argument("--requeue", action="append", metavar="REF",
                    help="forget this job's queue row (and its attempt count) so autoapply retries it; repeatable")
    sp.add_argument("--no-critique", action="store_true", help="skip the critique-and-improve rounds")
    sp.add_argument("--headless", action="store_true", help=argparse.SUPPRESS)
    sp.add_argument("--prepare-only", action="store_true", help=argparse.SUPPRESS)
    add_provider(sp)

    sp = add("show", cmd_show, "show one job with its score breakdown")
    sp.add_argument("job_id")
    sp.add_argument("--description", action="store_true", help="also print the full description")

    for name, func, text in (("shortlist", cmd_shortlist, "mark jobs for a packet"),
                             ("skip", cmd_skip, "mark jobs as not interested")):
        sp = add(name, func, text)
        sp.add_argument("job_ids", nargs="+")
        if name == "shortlist":
            sp.add_argument("--force", action="store_true", help="shortlist even if the title/years rule excludes it")

    sp = add("packet", cmd_packet, "generate the application packet + tailored resume for a shortlisted job")
    sp.add_argument("job_id")
    sp.add_argument("--force", action="store_true", help="allow jobs that are not shortlisted")
    sp.add_argument("--feedback", help="style feedback for this packet, e.g. 'shorter bullets, stress testing'")
    add_provider(sp)

    sp = add("guidance", cmd_guidance, "fetch public resume guides / preview the writing guidance the model sees")
    sp.add_argument("action", choices=["show", "fetch"], nargs="?", default="show")
    sp.add_argument("--feedback", help="with 'show': include this feedback in the preview")

    sp = add("resume", cmd_resume, "build resume.pdf from a packet's resume.tex (LaTeX)")
    sp.add_argument("job_id")
    sp.add_argument("--regenerate", action="store_true",
                    help="rebuild resume.tex from packet.json and the current profile first (no AI call)")
    sp.add_argument("--engine", choices=["auto", *latex.ENGINES], help="override [resume] engine for this run")

    sp = add("latex-check", cmd_latex_check, "verify the LaTeX setup on this machine")
    sp.add_argument("--engine", choices=["auto", *latex.ENGINES])

    sp = add("applied", cmd_applied, "record that you applied (adds it to the tracker)")
    sp.add_argument("job_id")
    sp.add_argument("--date", help="ISO date, default today")
    sp.add_argument("--resume", help="resume file/version you used")
    sp.add_argument("--notes")

    sp = add("status", cmd_status, "update an application's status")
    sp.add_argument("application_id")
    sp.add_argument("status", choices=[s.value for s in AppStatus])
    sp.add_argument("--next-action")
    sp.add_argument("--next-date", help="ISO date for the next action")
    sp.add_argument("--notes")

    add("skills", cmd_skills, "refresh the skills taxonomy tables behind the Insights page (free, no model, no network)")
    sp = add("digest", cmd_digest, "write the daily digest markdown (and email it if enabled)")
    sp.add_argument("--since", help="ISO timestamp, default 24h ago")
    sp.add_argument("--email", action="store_true")

    sp = add("daily", cmd_daily, "fetch, score, sync and digest in one go (for launchd/cron)")
    sp.add_argument("--score-limit", type=int, default=None)
    sp.add_argument("--if-needed", action="store_true",
                    help="do nothing when a full check already finished today (what the launchd slots run)")
    add_provider(sp)

    sp = add("enrich", cmd_enrich, "read missing job descriptions (Maybe roles first) within a time budget, then stop cleanly")
    sp.add_argument("--budget-minutes", type=float, default=None, help="stop after this long (default [ingest] enrich_budget_minutes)")

    sp = add("probe", cmd_probe, "read-only check of how many open jobs' application forms the automation can handle")
    sp.add_argument("--limit", type=int, default=30, help="jobs to visit (default 30, hard max 60)")
    sp.add_argument("--ats", help="only this ATS: greenhouse, lever, ashby, workday, smartrecruiters, workable, browser")
    sp.add_argument("--tier", choices=["fit", "stretch", "any"], default="any")
    sp.add_argument("--seed", type=int, default=0, help="sampling seed (same seed, same sample)")
    sp.add_argument("--compare", help="a previous --json file: report improved/regressed/unchanged per job and ATS")
    sp.add_argument("--refs", help="re-probe these jobs: a previous --json file, or comma-separated refs")
    sp.add_argument("--json", help="also write results (companies, refs, reason codes only) to this path")

    ap = sub.add_parser("apply", help="human-in-the-loop form filling (never submits)")
    asub = ap.add_subparsers(dest="apply_command", required=True, metavar="<step>")
    sp = asub.add_parser("extract-script", help="print the console script that reads a form's fields")
    sp.add_argument("--copy", action="store_true", help="copy to the clipboard (pbcopy)")
    sp.set_defaults(func=cmd_apply_extract)
    sp = asub.add_parser("map", help="map extracted fields (stdin or --file) to answers")
    sp.add_argument("job_id")
    sp.add_argument("--file")
    add_provider(sp)
    sp.set_defaults(func=cmd_apply_map)
    sp = asub.add_parser("fill-script", help="generate the console script that fills the form")
    sp.add_argument("job_id")
    sp.add_argument("--copy", action="store_true")
    sp.set_defaults(func=cmd_apply_fill)
    sp = asub.add_parser("learn", help="add AI-drafted answers to the answer bank for review")
    sp.add_argument("job_id")
    sp.set_defaults(func=cmd_apply_learn)
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s", datefmt="%H:%M:%S")
    ctx: Context | None = None
    try:
        ctx = Context(args)
        # Every command accepts a short ref (from `list`) wherever a job id is expected.
        if getattr(args, "job_id", None):
            args.job_id = ctx.require_job(args.job_id).job.job_id
        if getattr(args, "job_ids", None):
            args.job_ids = ctx.resolve_ids(args.job_ids)
        if getattr(args, "application_id", None):  # application_id == job_id
            args.application_id = ctx.require_job(args.application_id).job.job_id
        return args.func(ctx) or 0
    except (FileNotFoundError, ValueError, LLMError, LatexError) as e:
        # Expected, user-fixable problems: one clear line, no traceback.
        log.error("%s", e)
        if args.verbose:
            raise
        return 1
    except KeyboardInterrupt:
        return 130
    finally:
        if ctx is not None:
            ctx.close()
