"""What happened to every company in a fetch run, in plain words, plus the "one check at a time" lock.

* ``classify`` turns a raw fetch error into (kind, plain reason). ``need_link`` means retrying will not help until the
  owner supplies a new careers link; ``retry`` means trying again may work.
* ``rows_from_report`` turns an ingest report into one row per company (ok / empty / failed / not_checked / no_source),
  so that NOTHING that was not read is hidden. Stored in ``fetch_company_results``.
* ``status`` reads the newest full/scheduled run and says which companies are still unread.
* A lock file (``data/fetch.lock``) lets only one fetch run at a time, whether the web app or the command line or the
  scheduled job started it. ``data/fetch_progress.json`` is written by the running fetch for the web app to show.

Nothing here touches the network. Bot-blocked sites are learned silently by the fetch and are never reported here.
"""

from __future__ import annotations

import contextlib
import csv
import io
import ipaddress
import json
import logging
import os
import re
import secrets
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlsplit

try:
    import fcntl
except ImportError:  # pragma: no cover - not on Windows
    fcntl = None

from .db import Database
from .models import AtsType, Company, LinkStatus, Stage
from .netcheck import DNS_MARKERS
from .textutil import slugify

log = logging.getLogger(__name__)

UNREAD = ("failed", "not_checked", "no_source")
NEED_LINK, RETRY = "need_link", "retry"
FULL_SCOPES = ("all", "scheduled")
LOCK_NAME, PROGRESS_NAME = "fetch.lock", "fetch_progress.json"
PENDING_SECONDS = 90  # a lock the web app wrote for a fetch that has not started yet goes stale after this

R_GONE = "Site no longer exists"
R_NO_LINK = "No careers link"
R_CERT = "Site's security certificate is broken"
R_404 = "Page not found"
R_REPEAT = "Not read 3 checks in a row"
R_SLOW = "Site too slow"
R_SILENT = "Site didn't answer"
R_CUT = "Page cut off"
R_REDIRECT = "Keeps redirecting"
R_BUSY = "Site busy"
R_SILENT_BEFORE = "Showed jobs before, nothing for 2 weeks"
R_NEVER = "Never shown a job"
BUSY_COOLDOWN_MINUTES = 30  # a site that said "busy" (HTTP 429) is left alone this long before a retry
SNOOZE_DAYS = 7
SILENT_DAYS = 14
NEVER_READS = 5  # successful reads, on this many different days, ...
NEVER_SPAN_DAYS = 14  # ... spread over at least this many days
SILENT_ZERO_READS = 3  # zero reads on different days (spanning SILENT_DAYS) after the last read that had jobs
LOCK_BEAT_SECONDS = 20  # a running check refreshes its lock this often
PROBE_KEEP_SECONDS = 3600
SHEET_NOTE = "Saved in the app. Also update your company sheet, or the next import will undo this."
R_STOPPED = "Check stopped early"
R_TIME = "Ran out of time"
R_OFFLINE = "No internet connection"
R_INTERRUPTED = "The last check stopped early and didn't finish"


# ------------------------------------------------------------------------------------------ classification

def classify(error: str | None) -> tuple[str, str]:
    """(kind, plain reason) for a raw fetch error. Unknown errors are worth one more try."""
    t = (error or "").lower()
    if any(m in t for m in DNS_MARKERS) or "dead domain" in t or "does not resolve" in t:
        return NEED_LINK, R_GONE
    if "no careers url" in t or "no fetcher" in t:
        return NEED_LINK, R_NO_LINK
    if any(m in t for m in ("certificate", "cert_", "ssl:", "ssl error", "sslerror")):
        return NEED_LINK, R_CERT
    if "careers link is dead" in t:
        return NEED_LINK, R_404
    if "429" in t or "rate limit" in t or "too many requests" in t:
        return RETRY, R_BUSY
    if "redirect" in t:
        return RETRY, R_REDIRECT
    if "timed out" in t or "timeout" in t:
        return RETRY, R_SLOW
    if re.search(r"\b(404|410)\b", t) or "not found" in t:
        return NEED_LINK, R_404
    if re.search(r"\bhttp 5\d\d\b", t):
        return RETRY, R_SILENT
    if any(m in t for m in ("incomplete", "cut off", "truncated", "remote end closed", "connection reset",
                            "partial", "unexpected eof", "premature")):
        return RETRY, R_CUT
    if "protocol" in t:
        return RETRY, R_SILENT
    return RETRY, R_SILENT


def partial_reason(note: str | None) -> str:
    """Plain words for why a read returned only part of a company's list, from the fetcher's note."""
    t = (note or "").lower()
    if "429" in t or "rate" in t or "too many" in t:
        return "rate limited"
    if "cap" in t or "limit" in t:
        return "page limit"
    if "failed" in t or "error" in t:
        return "a page failed to load"
    if "malformed" in t or "skipped" in t:
        return "some postings were unreadable"
    if "search term" in t:
        return "no location filter, so it read by search terms"
    return "the site gave only part of the list"


def rows_from_report(db: Database, report, run_id: int) -> list[tuple]:
    """One (company_id, status, kind, message, seconds, detail) per company the run did or did not read."""
    secs = dict(getattr(report, "timings", []) or [])
    empty = set(getattr(report, "empty_ok", []) or [])
    rows: list[tuple] = []
    seen: set[str] = set()

    info = getattr(report, "partial_info", {}) or {}

    def add(cid: str, status: str, kind: str = "", message: str = "", detail: str = "") -> None:
        if cid in seen:
            return
        seen.add(cid)
        row = (cid, status, kind, message, secs.get(cid, 0.0), detail)
        if cid in info and status in ("ok", "empty"):  # read, but only part of the list: still counted as read
            n, note = info[cid]
            row = (cid, status, kind, partial_reason(note), secs.get(cid, 0.0), note, 1, n)
        rows.append(row)

    for cid in getattr(report, "ok_ids", []) or []:
        add(cid, "empty" if cid in empty else "ok")
    for cid in empty:
        add(cid, "empty")
    for cid, err in report.companies_failed:
        if cid in seen or db.get_company(cid) is None:
            continue
        kind, why = classify(err)
        company = db.get_company(cid)
        patient = why == R_BUSY or (company.ats_type == AtsType.WORKDAY and why in (R_SLOW, R_BUSY))
        # Timeouts, 5xx, protocol errors, cut-off reads, redirects and 429 are never "dead": only DNS, 404 on the careers
        # page, no link, certificate and silent zeros need a new link. After 3 failed checks in a row the reason says
        # so, but the company stays retryable. (A busy site keeps its "busy" reason and its cooldown.)
        if kind == RETRY and not patient and db.recent_company_statuses(cid, 2, before_run=run_id) == ["failed", "failed"]:
            why = R_REPEAT
        add(cid, "failed", kind, why, err or "")
    for cid, why in report.skipped_no_url:
        add(cid, "no_source", NEED_LINK, R_NO_LINK if "no careers" in why.lower() else R_404, why)
    for cid in report.skipped_unsupported:
        add(cid, "no_source", NEED_LINK, R_NO_LINK, "no fetcher for its ATS")
    for cid in getattr(report, "stopped_ids", []) or []:
        add(cid, "not_checked", RETRY, R_STOPPED)
    for cid in list(report.outage_skipped) + list(report.outage_companies):
        add(cid, "not_checked", RETRY, R_OFFLINE if not report.outage_aborted else R_STOPPED)
    for cid in report.deferred:
        add(cid, "not_checked", RETRY, R_TIME)
    return rows


# ------------------------------------------------------------------------------------------ status

def _local_hm(t: datetime) -> str:
    return t.astimezone().strftime("%H:%M")


def _parse(iso: str) -> datetime | None:
    try:
        t = datetime.fromisoformat(str(iso).replace("Z", "+00:00"))
    except (ValueError, TypeError):
        return None
    return t if t.tzinfo else t.replace(tzinfo=timezone.utc)


def _day(iso: str):
    t = _parse(iso)
    return t.date() if t is not None else None


def silent_zeros(db: Database, now: datetime, skip: set[str]) -> list[dict]:
    """Active companies that read fine but never give us anything. Counted in distinct DAYS, never in reads, so
    several retries in one day are one read: (a) they showed jobs before and then gave zero on 3+ different days
    spanning 14+ days since the last read that had jobs; (b) they have never produced a job after good reads on 5+
    different days spanning 14+ days. The next read with jobs clears it by itself. (A silent failure is still a failure.)"""
    ever = {r[0] for r in db.conn.execute("SELECT DISTINCT company_id FROM jobs")}
    reads: dict[str, list[tuple]] = {}
    for r in db.conn.execute("SELECT company_id, started_at, job_count FROM fetch_runs "
                             "WHERE ok = 1 OR error LIKE 'suspect-zero%' ORDER BY id"):
        d = _day(r["started_at"])
        if d is not None:
            reads.setdefault(r["company_id"], []).append((d, int(r["job_count"] or 0)))
    out = []
    for c in db.list_companies(active_only=True):
        if c.company_id in skip:
            continue
        rs = reads.get(c.company_id, [])
        zero_days: list = []
        for d, n in reversed(rs):
            if n:
                break
            zero_days.append(d)
        zero_days = sorted(set(zero_days))
        if c.company_id in ever:
            if (len(zero_days) >= SILENT_ZERO_READS and (zero_days[-1] - zero_days[0]).days >= SILENT_DAYS):
                out.append({"id": c.company_id, "name": c.name, "reason": R_SILENT_BEFORE, "kind": NEED_LINK, "status": "silent"})
        elif not any(n for _, n in rs):
            days = sorted({d for d, _ in rs})
            if len(days) >= NEVER_READS and (days[-1] - days[0]).days >= NEVER_SPAN_DAYS:
                out.append({"id": c.company_id, "name": c.name, "reason": R_NEVER, "kind": NEED_LINK, "status": "silent"})
    return out


def status(db: Database, now: datetime | None = None) -> dict:
    """The state of the newest full/scheduled/aborted run: which companies are still unread, and why.

    state: none | healthy | amber | red (red = the run stopped early and some companies were never reached).
    Snoozed companies are left out everywhere. ``need_link`` also holds the silent zeros (they were read fine but
    never give us a job); the banner and the run counts only speak about companies that were really not read."""
    now = now or datetime.now(timezone.utc)
    snoozed = db.snoozed_ids(now.replace(microsecond=0).isoformat())
    # a run still 'running' has no company rows yet, so it never replaces the last result. A run that died
    # ('abandoned') does: it is shown as "stopped early", never silently replaced by the day before.
    base = db.conn.execute("SELECT * FROM fetch_run_summaries WHERE scope IN ('all','scheduled','aborted') "
                           "AND state IN ('done','stopped','abandoned') ORDER BY id DESC LIMIT 1").fetchone()
    out = {"state": "none", "run_id": 0, "scope": "", "finished": None, "checked": 0, "total": 0, "unread": 0,
           "need_link": [], "retry": [], "wait": [], "not_checked": [], "retry_n": 0, "link_n": 0, "stopped": False,
           "active": 0, "of": 0, "read": 0, "sum_of": 0, "sum_read": 0, "run_link_n": 0, "silent_n": 0, "wait_n": 0, "retry_after": "",
           "interrupted": False, "note": "", "outage": False}
    out["active"] = db.conn.execute("SELECT COUNT(*) FROM companies WHERE active = 1").fetchone()[0]
    ids = {"need_link": [], "retry": [], "wait": [], "not_checked": []}
    partly: list[dict] = []  # read, but only part of the list (a page or rate cap); never bot-blocked sites
    seen: set[str] = set()
    if base is not None:
        try:
            detail = json.loads(base["detail_json"] or "{}")
        except ValueError:
            detail = {}
        interrupted = base["state"] == "abandoned"
        stopped = (interrupted or base["scope"] == "aborted" or bool(detail.get("stopped"))
                   or bool((detail.get("outage") or {}).get("aborted")))
        out.update(run_id=base["id"], scope=base["scope"], stopped=stopped, interrupted=interrupted,
                   outage=bool((detail.get("outage") or {}).get("aborted")),
                   finished=base["finished_at"] or base["started_at"])
        if interrupted:
            out["note"] = R_INTERRUPTED
        q = ("SELECT r.*, c.name, c.link_status AS link_status FROM fetch_company_results r JOIN companies c ON c.company_id = r.company_id "
             "WHERE r.run_id = ? AND c.active = 1")
        first = {r["company_id"]: r for r in db.conn.execute(q, (base["id"],))}
        later = {r["company_id"]: r for r in db.conn.execute(
            "SELECT * FROM fetch_company_results WHERE run_id > ? ORDER BY run_id", (base["id"],)) if r["company_id"] in first}
        waits: list[datetime] = []
        if interrupted:  # nobody wrote a result for the companies it never reached: they were not checked
            for r in db.conn.execute("SELECT company_id, name FROM companies WHERE active = 1"):
                if r["company_id"] not in first and r["company_id"] not in snoozed:
                    ids["not_checked"].append({"id": r["company_id"], "name": r["name"], "reason": R_STOPPED,
                                               "kind": RETRY, "status": "not_checked"})
                    seen.add(r["company_id"])
        for cid, r0 in first.items():
            r = later.get(cid, r0)
            if (r["status"] in ("ok", "empty") and r["partial"] and cid not in snoozed
                    and r0["link_status"] != LinkStatus.BOT_BLOCKED.value):
                partly.append({"id": cid, "name": r0["name"], "jobs": int(r["jobs"] or 0), "status": "partial",
                               "reason": r["message"] or partial_reason(r["detail"])})
            if r["status"] not in UNREAD or cid in snoozed:
                continue
            seen.add(cid)
            item = {"id": cid, "name": r0["name"], "reason": r["message"] or R_SILENT, "kind": r["kind"], "status": r["status"]}
            if r["kind"] == NEED_LINK:
                ids["need_link"].append(item)
            elif r["status"] == "not_checked":
                ids["not_checked"].append(item)
            else:
                t = _parse(r["at"])
                if item["reason"] == R_BUSY and t is not None and t + timedelta(minutes=BUSY_COOLDOWN_MINUTES) > now:
                    ready = t + timedelta(minutes=BUSY_COOLDOWN_MINUTES)
                    item["retry_after"] = _local_hm(ready)
                    waits.append(ready)
                    ids["wait"].append(item)
                else:
                    ids["retry"].append(item)
        out["of"] = len(first)
        out["sum_read"] = int(base["ok"] or 0)  # ok already counts the zero-job reads; run-summary fallback for runs with no per-company rows
        out["sum_of"] = max(int(base["active"] or 0), int(base["attempted"] or 0), out["sum_read"])
        out["read"] = sum(1 for cid, r0 in first.items() if later.get(cid, r0)["status"] in ("ok", "empty"))
        base_not = sum(1 for r in first.values() if r["status"] == "not_checked")
        out["total"] = sum(1 for r in first.values() if r["status"] in ("ok", "empty", "failed")) + base_not
        out["checked"] = out["total"] - len(ids["not_checked"])
        if waits:
            out["retry_after"] = _local_hm(min(waits))
    out["run_link_n"] = len(ids["need_link"])
    silent = silent_zeros(db, now, snoozed | seen)
    out["silent_n"] = len(silent)
    ids["need_link"] += silent
    for k in ids:
        ids[k].sort(key=lambda i: i["name"].lower())
    partly.sort(key=lambda i: i["name"].lower())
    out["partial"] = partly
    out["partial_n"] = len(partly)
    out.update(ids)
    urls = {r["company_id"]: r["careers_url"] for r in db.conn.execute("SELECT company_id, careers_url FROM companies")}
    for group in (*ids.values(), partly):  # the public careers page of each row (never an API endpoint)
        for item in group:
            item["url"] = urls.get(item["id"], "") or ""
    out["unread"] = len(ids["retry"]) + len(ids["wait"]) + len(ids["not_checked"]) + out["run_link_n"]
    out["retry_n"] = len(ids["retry"]) + len(ids["not_checked"])
    out["wait_n"] = len(ids["wait"])
    out["link_n"] = len(ids["need_link"])
    if base is None:
        out["state"] = "none"
    else:
        out["state"] = "red" if out["stopped"] and ids["not_checked"] else "amber" if out["unread"] else "healthy"
    return out


def ran_today(db: Database, now: datetime | None = None) -> bool:
    """True when today's full ('all') run is complete: it finished (or was cut short by the machine and the rest has
    since been read) and nobody is left unchecked. A run the owner stopped, one still running, and phase rows do not
    count. Companies a time cap deferred, or a dead run never reached, keep this False until they are read, so
    ``daily --if-needed`` tries again in a later slot."""
    now = now or datetime.now(timezone.utc)
    today = now.astimezone().date()
    for r in db.conn.execute("SELECT started_at, finished_at, state, detail_json FROM fetch_run_summaries WHERE scope = 'all' "
                             "AND state IN ('done','abandoned','stopped') AND finished_at != '' ORDER BY id DESC LIMIT 5"):
        t = _parse(r["started_at"] if r["state"] == "abandoned" else r["finished_at"])  # an abandoned row is closed later
        if t is None or t.astimezone().date() != today:
            continue
        try:
            detail = json.loads(r["detail_json"] or "{}")
        except ValueError:
            detail = {}
        if r["state"] == "stopped" and not detail.get("wall_capped"):
            continue  # stopped on purpose
        return not unreached_ids(db)
    return False


def resume_ids(db: Database, now: datetime | None = None) -> list[str]:
    """Today's full run was cut short by the machine (died, or hit a time cap) and left companies unread: their ids,
    so a later slot reads only those. Empty when the run was stopped by the owner, or there is nothing to resume."""
    now = now or datetime.now(timezone.utc)
    today = now.astimezone().date()
    r = db.conn.execute("SELECT * FROM fetch_run_summaries WHERE scope = 'all' AND state IN ('done','stopped','abandoned') "
                        "ORDER BY id DESC LIMIT 1").fetchone()
    if r is None:
        return []
    t = _parse(r["started_at"])
    if t is None or t.astimezone().date() != today:
        return []
    try:
        detail = json.loads(r["detail_json"] or "{}")
    except ValueError:
        detail = {}
    cut = (r["state"] == "abandoned" or int(r["deferred"] or 0) > 0 or bool(detail.get("wall_capped"))
           or bool((detail.get("outage") or {}).get("aborted")))  # an outage that never lifted
    return unreached_ids(db) if cut else []


def retry_ids(db: Database) -> list[str]:
    """Every unread company worth trying again right now (not the ones that need a new link or are cooling down)."""
    st = status(db)
    return [i["id"] for i in st["retry"] + st["not_checked"]]


def unreached_ids(db: Database) -> list[str]:
    """Only the companies the stopped run never got to."""
    return [i["id"] for i in status(db)["not_checked"]]


def cooling_ids(db: Database) -> dict[str, str]:
    """company_id -> 'HH:MM' for sites that said "busy" recently and must not be retried yet."""
    return {i["id"]: i["retry_after"] for i in status(db)["wait"]}


# ------------------------------------------------------------------------------------------ lock and progress

def _path(data_dir: Path, name: str) -> Path:
    return Path(data_dir) / name


def pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def proc_start(pid: int) -> str:
    """When this process started (``ps -o lstart``), or '' when unknown. Tells a live holder from a reused pid."""
    try:
        r = subprocess.run(["ps", "-p", str(pid), "-o", "lstart="], capture_output=True, text=True, timeout=5)
        return " ".join(r.stdout.split())
    except Exception:  # noqa: BLE001
        return ""


def _holder_alive(lock: dict) -> bool:
    pid = int(lock.get("pid") or 0)
    if not pid_alive(pid):
        return False
    want = str(lock.get("started") or "")
    if not want:
        return True
    got = proc_start(pid)
    return not got or got == want  # unknown start time: trust the pid


def _write_json(path: Path, obj: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(obj, fh)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _read_json(path: Path) -> dict | None:
    try:
        v = json.loads(path.read_text(encoding="utf-8"))
        return v if isinstance(v, dict) else None
    except (OSError, ValueError):
        return None


@contextlib.contextmanager
def _guard(data_dir: Path, name: str | None = None):
    """Short exclusive section (flock on a sidecar file) so that "is this lock stale?" + "remove it" + "create a new
    one" happen as one step: two starters can never both conclude the lock is stale and both win."""
    p = _path(data_dir, name or LOCK_NAME + ".guard")
    p.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(p, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        if fcntl is not None:
            fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        try:
            if fcntl is not None:
                fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


def _inspect(p: Path, now: float) -> tuple[dict | None, bool]:
    """(lock, stale). A missing file is (None, False); an unreadable one is (None, True)."""
    if not p.exists():
        return None, False
    lock = _read_json(p)
    if lock is None:
        return None, True
    stale = (now - float(lock.get("ts") or 0) > PENDING_SECONDS) if lock.get("pending") else not _holder_alive(lock)
    return lock, stale


def read_lock(data_dir: Path, now: float | None = None) -> dict | None:
    """The live lock, or None. A lock whose process is gone (or a never-started web request) is removed."""
    p = _path(data_dir, LOCK_NAME)
    now = time.time() if now is None else now
    lock, stale = _inspect(p, now)
    if not stale:
        return lock
    with _guard(data_dir):
        lock, stale = _inspect(p, now)  # look again: someone may have replaced it while we waited
        if stale:
            _unlink(p)
            return None
        return lock


def _unlink(p: Path) -> None:
    try:
        p.unlink()
    except OSError:
        pass


def _create(path: Path, obj: dict) -> bool:
    """Create ``path`` with its full content in one atomic step (write a private file, hard-link it into place),
    so nobody can ever read a half-written lock. False when it already exists."""
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".new")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(obj, fh)
        try:
            os.link(tmp, path)
        except FileExistsError:
            return False
        return True
    finally:
        _unlink(Path(tmp))


def acquire_lock(data_dir: Path, source: str, *, scope: str = "", pending: bool = False, nonce: str = "") -> bool:
    """Take the one-fetch-at-a-time lock. The web app takes it ``pending`` (with a nonce) for the process it is about
    to start; that process presents the nonce (env JOB_APPLIER_LOCK_NONCE) and takes it over."""
    p = _path(data_dir, LOCK_NAME)
    p.parent.mkdir(parents=True, exist_ok=True)
    body = {"pid": os.getpid(), "source": source, "scope": scope, "ts": time.time(), "pending": pending, "nonce": nonce,
            "started": proc_start(os.getpid())}
    with _guard(data_dir):
        if _create(p, body):
            return True
        cur, stale = _inspect(p, time.time())
        if stale:
            _unlink(p)
            return _create(p, body)
        mine = os.environ.get("JOB_APPLIER_LOCK_NONCE", "")
        if cur and cur.get("pending") and mine and cur.get("nonce") == mine and not pending:
            _write_json(p, {**body, "source": cur.get("source", source), "scope": cur.get("scope", scope)})
            return True
        return False


def touch_lock(data_dir: Path) -> None:
    """Refresh the timestamp of the lock this process holds (so a live check's lock never looks old)."""
    p = _path(data_dir, LOCK_NAME)
    with _guard(data_dir):
        lock = _read_json(p)
        if lock is not None and int(lock.get("pid") or 0) == os.getpid():
            try:
                _write_json(p, {**lock, "ts": time.time()})
            except OSError:
                pass


def release_lock(data_dir: Path) -> None:
    p = _path(data_dir, LOCK_NAME)
    with _guard(data_dir):
        lock = _read_json(p)
        if lock is None or int(lock.get("pid") or 0) in (os.getpid(),):
            _unlink(p)


class Heartbeat:
    """Refreshes this process's lock every few seconds while a check waits for the network or runs. It also notices
    when the Mac slept (the wall clock jumps, the monotonic one does not): ``slept_seconds`` adds it up and
    ``on_sleep(seconds)`` is called, so the caller can log it and wait for the network before work resumes."""

    def __init__(self, data_dir: Path, every: float = LOCK_BEAT_SECONDS, *, meter=None, on_sleep=None):
        from .netcheck import SleepMeter

        self.data_dir, self.every = data_dir, every
        self.meter = meter or SleepMeter()
        self.on_sleep = on_sleep
        self._stop = threading.Event()
        self._t = threading.Thread(target=self._run, name="lock-heartbeat", daemon=True)

    @property
    def slept_seconds(self) -> int:
        return int(self.meter.total)

    def beat(self) -> None:
        gap = self.meter.poll()
        if gap > 0:
            log.warning("slept %d min", int(gap // 60))
            if self.on_sleep is not None:
                try:
                    self.on_sleep(gap)
                except Exception:  # noqa: BLE001
                    pass
        touch_lock(self.data_dir)

    def _run(self) -> None:
        while not self._stop.wait(self.every):
            try:
                self.beat()
            except Exception:  # noqa: BLE001 - never let the heartbeat break a run
                pass

    def start(self) -> "Heartbeat":
        self._t.start()
        return self

    def stop(self) -> None:
        self._stop.set()
        self._t.join(timeout=2)


class AlreadyRunning(RuntimeError):
    pass


class Progress:
    """Written by the running fetch (companies done / total, new roles so far); read by the web app."""

    def __init__(self, data_dir: Path, scope: str = ""):
        self.path = _path(data_dir, PROGRESS_NAME)
        self.d = {"pid": os.getpid(), "total": 0, "done": 0, "new": 0, "stopping": False, "scope": scope,
                  "started": time.time(), "phase": 0}
        self._last = 0.0

    def update(self, done: int, total: int, new: int, *, force: bool = False) -> None:
        self.d.update(done=done, total=total, new=new)
        now = time.monotonic()
        if force or now - self._last >= 0.5:
            self._last = now
            self.flush()

    def stopping(self) -> None:
        self.d["stopping"] = True
        self.flush()

    def set_phase(self, phase: int) -> None:
        """1 = fast API boards, 2 = Workday and browser sites (0 = a run without phases)."""
        self.d["phase"] = int(phase)
        self.flush()

    def flush(self) -> None:
        try:
            _write_json(self.path, self.d)
        except OSError:
            pass

    def clear(self) -> None:
        _unlink(self.path)


def running(data_dir: Path) -> dict | None:
    """{source, scope, done, total, new, stopping, starting} when a fetch holds the lock, else None."""
    lock = read_lock(data_dir)
    if lock is None:
        return None
    prog = _read_json(_path(data_dir, PROGRESS_NAME)) or {}
    mine = prog.get("pid") == lock.get("pid") and not lock.get("pending")
    return {"source": lock.get("source", "cli"), "scope": lock.get("scope", ""), "pid": lock.get("pid"),
            "starting": not mine, "done": int(prog.get("done", 0)) if mine else 0,
            "total": int(prog.get("total", 0)) if mine else 0, "new": int(prog.get("new", 0)) if mine else 0,
            "stopping": bool(prog.get("stopping")) if mine else False,
            "phase": int(prog.get("phase", 0) or 0) if mine else 0}


def _command_of(pid: int) -> str:
    try:
        r = subprocess.run(["ps", "-p", str(pid), "-o", "command="], capture_output=True, text=True, timeout=5)
        return r.stdout.strip()
    except Exception:  # noqa: BLE001
        return ""


def stop_running(data_dir: Path, *, kill=None, command_of=None) -> tuple[bool, str]:
    """SIGTERM to the process that holds the lock, and only if it really is a job_applier fetch."""
    lock = read_lock(data_dir)
    if lock is None:
        return False, "No check is running."
    if lock.get("pending"):
        return False, "The check is just starting. Try Stop again in a moment."
    pid = int(lock.get("pid") or 0)
    cmd = (command_of or _command_of)(pid)
    if "job_applier" not in cmd or " fetch" not in cmd:
        return False, "That process is not a check, so it was left alone."
    try:
        (kill or os.kill)(pid, signal.SIGTERM)
    except OSError:
        return False, "Could not stop it."
    return True, "Stopping. The companies not reached yet will be listed as not checked."


# ------------------------------------------------------------------------------------------ starting a check

def build_command(mode: str, ids: list[str] | None = None, *, python: str | None = None) -> list[str]:
    """The command the web app runs: a separate process, kept awake with caffeinate when it exists."""
    args = ["fetch"]
    if mode in ("daily", "quick", "full"):
        args.append("--force")  # what ./run daily fetches: every active company
    elif mode == "retry":
        args += ["--companies", ",".join(ids)] if ids else ["--retry-unread"]
    elif mode == "resume":
        args.append("--unreached")
    else:
        raise ValueError(mode)
    cmd = [python or sys.executable, "-m", "job_applier", *args]
    if shutil.which("caffeinate"):
        cmd = ["caffeinate", "-i", *cmd]
    return cmd


def start_check(settings, mode: str, ids: list[str] | None = None, *, popen=None) -> tuple[bool, str]:
    """Start one check as a separate process. Refused when another one is already running."""
    data_dir = settings.data_dir
    nonce = secrets.token_hex(8)
    if not acquire_lock(data_dir, "web", scope=mode, pending=True, nonce=nonce):
        return False, "A check is already running."
    try:
        env = dict(os.environ)
        src = str(Path(__file__).resolve().parent.parent)
        env["PYTHONPATH"] = src + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
        env["JOB_APPLIER_LOCK_NONCE"] = nonce
        proc = (popen or subprocess.Popen)(build_command(mode, ids), cwd=str(settings.root), env=env, stdin=subprocess.DEVNULL,
                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
        _children.append(proc)
        _reap()
    except Exception as e:  # noqa: BLE001
        _unlink(_path(data_dir, LOCK_NAME))
        log.warning("could not start a check: %s", type(e).__name__)
        return False, "Could not start the check."
    return True, "Started."


_children: list = []


def _reap() -> None:
    for p in list(_children):
        try:
            if p.poll() is not None:
                _children.remove(p)
        except Exception:  # noqa: BLE001
            _children.remove(p)


def battery(run=subprocess.run) -> dict | None:
    """{'on_battery': bool, 'percent': int|None} from `pmset -g batt` (Mac only); None anywhere else or on any trouble."""
    if sys.platform != "darwin":
        return None
    try:
        out = run(["pmset", "-g", "batt"], capture_output=True, text=True, timeout=3).stdout
    except Exception:  # noqa: BLE001
        return None
    if "Battery Power" not in out and "AC Power" not in out:
        return None
    m = re.search(r"(\d+)%", out)
    return {"on_battery": "Battery Power" in out, "percent": int(m.group(1)) if m else None}


# ------------------------------------------------------------------------------------------ fixing a link

_LOCAL_SUFFIXES = (".local", ".localhost", ".internal", ".localdomain", ".lan", ".home.arpa", ".intranet", ".corp")


def host_is_non_public(host: str) -> bool:
    """True for localhost, *.local and friends, any IP address written out (v4, v6, decimal, hex), no-dot names.
    Looks at the text only (no DNS); see ``resolves_public`` for the lookup."""
    h = (host or "").strip().strip("[]").rstrip(".").lower()
    if not h or "." not in h and ":" not in h:
        return True
    if h == "localhost" or h.endswith(_LOCAL_SUFFIXES):
        return True
    try:
        ipaddress.ip_address(h)
        return True  # an address instead of a name: never a careers site
    except ValueError:
        pass
    last = h.rsplit(".", 1)[-1]
    return last.isdigit() or last.startswith("0x")  # 127.1, a bare decimal integer host, 0x7f.0.0.1 ...


def url_is_non_public(url: str) -> bool:
    try:
        parts = urlsplit(url)
        return parts.scheme.lower() not in ("http", "https") or not parts.hostname or host_is_non_public(parts.hostname)
    except ValueError:
        return True


def resolves_public(url: str) -> bool:
    """False when the name resolves to a private, loopback or link-local address (net.check_url). A name that does not
    resolve at all is allowed here: a dead domain is the fetch's business, not a safety problem."""
    from .net import BlockedUrlError, check_url

    try:
        check_url(url)
    except BlockedUrlError:
        return False
    except Exception:  # noqa: BLE001 - DNS failure and the like
        return True
    return True


def clean_url(raw: str) -> str | None:
    """A usable public http(s) address, or None. A bare domain like 'stripe.com/jobs' gets https://. Refuses other
    schemes, IP addresses, localhost, *.local and private-looking names, and addresses with a user name in them."""
    url = (raw or "").strip()
    if not url or len(url) > 500 or re.search(r"\s", url):
        return None
    if "://" not in url and re.match(r"^[\w-]+(\.[\w-]+)+(/\S*)?$", url):
        url = "https://" + url
    try:
        parts = urlsplit(url)
        parts.port  # noqa: B018 - raises on a bad port
    except ValueError:
        return None
    if parts.scheme.lower() not in ("http", "https") or not parts.hostname or "." not in parts.hostname or parts.username:
        return None
    if host_is_non_public(parts.hostname):
        return None
    return url


def _norm(h: str) -> str:
    return re.sub(r"[^a-z]", "", h.lower())


def update_sheet_link(path: Path, company_id: str, url: str) -> bool:
    """Write the new careers URL into the company sheet (CSV only), keeping a .bak of the file as it was."""
    return _edit_sheet(path, company_id, ("careersurl", "careerurl", "careerspage"), url, "fixlink")


def update_sheet_active(path: Path, company_id: str, active: bool) -> bool:
    """Set the sheet's Active column for one company (CSV only), keeping a .bak of the file as it was."""
    return _edit_sheet(path, company_id, ("active",), "yes" if active else "no", "stop-tracking")


_LINES = re.compile(r"[^\n]*\n|[^\n]+")


def _split_raw(rec: str) -> list[str]:
    """The raw text of each comma-separated field of one CSV record (quotes kept)."""
    fields, cur, inq, i = [], [], False, 0
    while i < len(rec):
        ch = rec[i]
        cur.append(ch)
        if inq:
            if ch == '"':
                if rec[i + 1:i + 2] == '"':
                    cur.append('"')
                    i += 1
                else:
                    inq = False
        elif ch == ",":
            cur.pop()
            fields.append("".join(cur))
            cur = []
        elif ch == '"' and len(cur) == 1:
            inq = True
        i += 1
    fields.append("".join(cur))
    return fields


def _records(text: str) -> list[tuple[list[str], str]]:
    """[(parsed row, raw text including its line ending)] for a CSV file's text."""
    lines = _LINES.findall(text)
    out: list[tuple[list[str], str]] = []
    pos = 0

    def feed():
        nonlocal pos
        while pos < len(lines):
            pos += 1
            yield lines[pos - 1]

    reader = csv.reader(feed())
    last = 0
    for row in reader:
        out.append((row, "".join(lines[last:pos])))
        last = pos
    return out


def _edit_sheet(path: Path, company_id: str, columns: tuple[str, ...], value: str, tag: str) -> bool:
    with _guard(path.parent, f".{path.name}.guard"):  # one writer at a time: read, change, replace
        return _edit_sheet_unlocked(path, company_id, columns, value, tag)


def _edit_sheet_unlocked(path: Path, company_id: str, columns: tuple[str, ...], value: str, tag: str) -> bool:
    """Change one cell of the company's row, byte for byte everywhere else: BOM, line endings, quoting and every other
    field stay as the owner had them. A copy of the file as it was is kept as ``<name>.bak-before-<tag>-<date>``."""
    if path.suffix.lower() != ".csv" or not path.is_file():
        return False
    raw = path.read_bytes()
    bom = raw.startswith(b"\xef\xbb\xbf")
    text = raw[3:].decode("utf-8") if bom else raw.decode("utf-8")
    recs = _records(text)
    if not recs:
        return False
    head = [_norm(h) for h in recs[0][0]]
    try:
        ci = next(i for i, h in enumerate(head) if h in ("company", "name"))
        ui = next(i for i, h in enumerate(head) if h in columns)
    except StopIteration:
        return False
    hit = False
    pieces = [recs[0][1]]
    for row, rawrec in recs[1:]:
        if len(row) > max(ci, ui) and company_id_for(row[ci].strip()) == company_id:
            hit = True
            body = rawrec.rstrip("\r\n")
            eol = rawrec[len(body):]
            fields = _split_raw(body)
            if len(fields) == len(row):
                was_quoted = fields[ui].startswith('"')
                need = was_quoted or any(c in value for c in ',"\r\n')
                fields[ui] = '"' + value.replace('"', '""') + '"' if need else value
                rawrec = ",".join(fields) + eol
            else:  # an odd line: rewrite it plainly
                row[ui] = value
                buf = io.StringIO()
                csv.writer(buf, lineterminator=eol or "\n").writerow(row)
                rawrec = buf.getvalue()
        pieces.append(rawrec)
    if not hit:
        return False
    bak = path.with_name(f"{path.name}.bak-before-{tag}-{datetime.now().strftime('%Y%m%d')}")
    if not bak.exists():
        shutil.copy2(path, bak)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write((b"\xef\xbb\xbf" if bom else b"") + "".join(pieces).encode("utf-8"))
        shutil.copymode(path, tmp)
        os.replace(tmp, path)
    except BaseException:
        _unlink(Path(tmp))
        raise
    return True


def fix_link(db: Database, settings, company_id: str, raw_url: str) -> tuple[bool, str, bool]:
    """Save a new careers link for one company: sheet (when it is a CSV) and database. (ok, message, sheet_updated)."""
    url = clean_url(raw_url)
    if url is None or not resolves_public(url):
        return False, "That does not look like a web address. Paste a link that starts with http:// or https://.", False
    c = db.get_company(company_id)
    if c is None:
        return False, "No such company.", False
    sheet = False
    try:
        sheet = update_sheet_link(settings.path(settings.paths.companies_source), company_id, url)
    except Exception as e:  # noqa: BLE001 - the database copy is still worth saving
        log.warning("could not update the company sheet: %s", type(e).__name__)
    db.upsert_company(replace(c, careers_url=url, resolved_url="", ats_type=AtsType.UNKNOWN, ats_config={},
                              link_status=LinkStatus.UNCHECKED, last_checked=""))
    return True, "Saved.", sheet


def exit_company(db: Database, settings, company_id: str, action: str, *, now: datetime | None = None) -> tuple[bool, str]:
    """The three ways out for a company that needs a new link: snooze 7 days, stop tracking, or manual-only."""
    c = db.get_company(company_id)
    if c is None:
        return False, "No such company."
    now = now or datetime.now(timezone.utc)
    if action == "snooze":
        db.snooze_company(company_id, (now + timedelta(days=SNOOZE_DAYS)).replace(microsecond=0).isoformat())
        return True, f"Hidden for {SNOOZE_DAYS} days."
    if action == "stop":
        sheet = False
        try:
            sheet = update_sheet_active(settings.path(settings.paths.companies_source), company_id, False)
        except Exception as e:  # noqa: BLE001 - the database copy is still worth saving
            log.warning("could not update the company sheet: %s", type(e).__name__)
        db.upsert_company(replace(c, active=False))
        return True, "No longer tracked." if sheet else "No longer tracked. " + SHEET_NOTE
    if action == "unsnooze":  # the Undo for Snooze: an expired snooze is no snooze
        db.snooze_company(company_id, "1970-01-01T00:00:00")
        return True, "Back on your list."
    if action == "restart":  # the Undo for Stop tracking
        sheet = False
        try:
            sheet = update_sheet_active(settings.path(settings.paths.companies_source), company_id, True)
        except Exception as e:  # noqa: BLE001
            log.warning("could not update the company sheet: %s", type(e).__name__)
        db.upsert_company(replace(c, active=True))
        return True, "Tracked again." if sheet else "Tracked again. " + SHEET_NOTE
    if action == "manual":
        from . import manual_only

        manual_only.add_manual_only(settings.path(settings.paths.manual_only), c.name, c.careers_url)
        db.upsert_company(replace(c, active=False))
        return True, "Moved to your manual-only list."
    return False, "Unknown choice."


def probe_link(db: Database, settings, company_id: str, url: str, *, http=None, fetcher_for=None,
               timeout: float = 90.0) -> dict:
    """Try a pasted careers link once, through the normal fetcher, without saving anything.
    {'ok': bool, 'found': int}. Never raises."""
    try:
        if clean_url(url) is None or not resolves_public(url):
            return {"ok": False, "found": 0}
        from .fetchers.registry import get_fetcher
        from .net import HttpClient
        from .pipeline.ingest import _call_with_timeout

        c = db.get_company(company_id)
        if c is None:
            return {"ok": False, "found": 0}
        trial = replace(c, careers_url=url, resolved_url="", ats_type=AtsType.UNKNOWN, ats_config={},
                        link_status=LinkStatus.UNCHECKED)
        fetcher = (fetcher_for or get_fetcher)(trial.ats_type)
        if fetcher is None:
            return {"ok": False, "found": 0}
        if http is None:
            h = settings.http
            http = HttpClient(timeout=h.timeout, retries=0, min_interval_per_host=h.min_interval_per_host)
        jobs = _call_with_timeout(lambda: fetcher.fetch(trial, http, search_terms=[]), timeout)
        return {"ok": True, "found": len(jobs)}
    except Exception as e:  # noqa: BLE001
        log.info("link test failed: %s", type(e).__name__)
        return {"ok": False, "found": 0}


# ------------------------------------------------------------------------------------------ adding a company

ADD_NAME_MAX = 80
ADD_SOURCE = "Added in the app"


def clean_name(raw) -> str | None:
    """A company name safe to store and show: one line, 2 to 80 characters, no control characters. None when unusable."""
    name = " ".join(str(raw or "").split())
    if len(name) < 2 or len(name) > ADD_NAME_MAX or any(ord(c) < 32 or ord(c) == 127 for c in name):
        return None
    if sum(c.isalnum() for c in name) < 2:  # "!!" has nothing to call a company by; "日本" is fine (letters count)
        return None
    return name


def company_id_for(name: str) -> str:
    """The id a company added here gets. Latin names slug as before; a name whose letters do not survive an ASCII slug
    ("日本", "Acme 日本") gets a short hash on the end so it never collides with another such name."""
    import hashlib
    import unicodedata

    base = slugify(name)
    ascii_part = unicodedata.normalize("NFKD", name).encode("ascii", "ignore").decode()
    if sum(c.isalnum() for c in name) > sum(c.isalnum() for c in ascii_part) or base == "unnamed":
        base = f"{base}-{hashlib.sha1(name.encode()).hexdigest()[:6]}"
    return base


def find_duplicate(db: Database, settings, name: str, url: str) -> dict | None:
    """The company this name or link already belongs to, or None. {'kind': tracked | stopped | manual | removed,
    'name', 'company_id', 'detail'}. Looks at the database, the manual-only list and the removed list."""
    from . import manual_only
    from .sheets.dedupe import board_key, name_key

    want = name_key(name)
    cid = company_id_for(name)
    bkey, is_ats = board_key(url) if url else ("", False)
    for c in db.list_companies(active_only=False):
        same_name = c.company_id == cid or (want and name_key(c.name) == want)
        same_board = bool(is_ats and bkey and c.careers_url and board_key(c.careers_url) == (bkey, True))
        if same_name or same_board:
            return {"kind": "tracked" if c.active else "stopped", "name": c.name, "company_id": c.company_id, "detail": ""}
    try:  # a company already on the sheet but not imported yet counts too
        from .sheets.sync import read_company_rows

        path = settings.path(settings.paths.companies_source)
        for r in (read_company_rows(path) if path.is_file() else []):
            rn = r.get("name", "")
            if rn and (company_id_for(rn) == cid or (want and name_key(rn) == want)):
                return {"kind": "tracked", "name": rn, "company_id": company_id_for(rn), "detail": ""}
    except Exception as e:  # noqa: BLE001 - an unreadable sheet must not block an add
        log.info("could not read the company sheet for the duplicate check: %s", type(e).__name__)
    for kind, rows, note in (("manual", manual_only.load_manual_only(settings.path(settings.paths.manual_only)), "note"),
                             ("removed", manual_only.load_removed(settings.path(settings.paths.removed_companies)), "reason")):
        for r in rows:
            if company_id_for(r["company"]) == cid or (want and name_key(r["company"]) == want):
                return {"kind": kind, "name": r["company"], "company_id": company_id_for(r["company"]), "detail": r.get(note, "")}
    return None


def duplicate_message(dup: dict) -> str:
    n = dup["name"]
    return {"tracked": f"{n} is already tracked. If its link is wrong, fix it from the Needs you page.",
            "stopped": f"You stopped tracking {n}. It stays off until you change that in your company sheet.",
            "manual": f"{n} is on your manual-only list (apply by email or contact page), so it is not added.",
            "removed": f"{n} was removed from your sheet on purpose" + (f" ({dup['detail']})" if dup.get("detail") else "") + ", so it is not added."
            }.get(dup["kind"], f"{n} is already known.")


def preview_company(db: Database, settings, criteria, name: str, url: str, *, http=None, fetcher_for=None,
                    timeout: float = 90.0, now: datetime | None = None) -> dict:
    """Test a new company before saving anything: {'ok', 'found', 'passing', 'samples', 'name', 'url', 'ats',
    'duplicate', 'message'}. Goes through the same URL checks and fetcher as Fix link. Never writes, never raises."""
    out: dict = {"ok": False, "found": 0, "passing": 0, "samples": [], "name": "", "url": "", "ats": "", "duplicate": None,
                 "message": ""}
    try:
        nm = clean_name(name)
        if nm is None:
            out["message"] = f"Type the company name (2 to {ADD_NAME_MAX} characters)."
            return out
        out["name"] = nm
        clean = clean_url(url)
        if clean is None or not resolves_public(clean):
            out["message"] = "That does not look like a web address. Paste a link that starts with http:// or https://."
            return out
        out["url"] = clean
        dup = find_duplicate(db, settings, nm, clean)
        if dup:
            out["duplicate"] = dup
            out["message"] = duplicate_message(dup)
            return out
        from .discovery.detect import detect_from_url
        from .fetchers.registry import get_fetcher
        from .net import HttpClient
        from .pipeline.filter import evaluate
        from .pipeline.ingest import _call_with_timeout
        from .textutil import clean_title

        ats, cfg = detect_from_url(clean)
        out["ats"] = ats.value
        trial = Company(company_id=company_id_for(nm), name=nm, careers_url=clean, ats_type=ats, ats_config=dict(cfg))
        fetcher = (fetcher_for or get_fetcher)(trial.ats_type)
        if fetcher is None:
            out["message"] = "The app cannot read that kind of page yet."
            return out
        if http is None:
            h = settings.http
            http = HttpClient(timeout=h.timeout, retries=0, min_interval_per_host=h.min_interval_per_host)
        jobs = _call_with_timeout(lambda: fetcher.fetch(trial, http, search_terms=[]), timeout)
        now = now or datetime.now(timezone.utc)
        passing = [j for j in jobs if evaluate(j, criteria, now=now)[0] != Stage.FILTERED_OUT]
        out.update(ok=True, found=len(jobs), passing=len(passing), samples=[clean_title(j.title)[:90] for j in passing[:3]])
        out["message"] = f"Found {len(jobs)} {'opening' if len(jobs) == 1 else 'openings'}, {len(passing)} pass your rules."
    except Exception as e:  # noqa: BLE001
        log.info("company test failed: %s", type(e).__name__)
        out.update(ok=False, found=0, passing=0, samples=[])
        out["message"] = "The app could not read that page. Check the link and try again."
    return out


def _append_sheet_row(path: Path, values: dict[str, str], tag: str = "add") -> bool:
    with _guard(path.parent, f".{path.name}.guard"):  # one writer at a time: read, change, replace
        return _append_sheet_row_unlocked(path, values, tag)


def _append_sheet_row_unlocked(path: Path, values: dict[str, str], tag: str = "add") -> bool:
    """Add one row to the end of the company sheet (see _append_sheet_rows_unlocked)."""
    return _append_sheet_rows_unlocked(path, [values], tag)


def _append_sheet_rows(path: Path, rows: list[dict[str, str]], tag: str = "add") -> bool:
    with _guard(path.parent, f".{path.name}.guard"):
        return _append_sheet_rows_unlocked(path, rows, tag)


def _sheet_parts(path: Path):
    """(bom, text, records, head, eol) of a CSV company sheet, or None when it is not one this app can edit."""
    from .sheets.sync import _ALIASES

    if path.suffix.lower() != ".csv" or not path.is_file():
        return None
    raw = path.read_bytes()
    bom = raw.startswith(b"\xef\xbb\xbf")
    text = raw[3:].decode("utf-8") if bom else raw.decode("utf-8")
    recs = _records(text)
    if not recs or not recs[0][0]:
        return None
    head = [_ALIASES.get(_norm_header(h), "") for h in recs[0][0]]
    if "name" not in head or "careers_url" not in head:
        return None
    eol = next((r[len(r.rstrip("\r\n")):] for _, r in recs if r.rstrip("\r\n") != r), "\n")
    return bom, text, recs, head, eol


def _replace_sheet(path: Path, bom: bool, text: str, tag: str) -> None:
    """Keep one dated copy of the old file, then swap the new text in atomically."""
    bak = path.with_name(f"{path.name}.bak-before-{tag}-{datetime.now().strftime('%Y%m%d')}")
    if not bak.exists():
        shutil.copy2(path, bak)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write((b"\xef\xbb\xbf" if bom else b"") + text.encode("utf-8"))
        shutil.copymode(path, tmp)
        os.replace(tmp, path)
    except BaseException:
        _unlink(Path(tmp))
        raise


def _sheet_line(head: list[str], values: dict[str, str], eol: str) -> str:
    from .sheets.safety import escape_cell

    cells = []
    for canon in head:
        v = str(escape_cell(values.get(canon, "")) if canon else "")
        cells.append('"' + v.replace('"', '""') + '"' if any(c in v for c in ',"\r\n') else v)
    return ",".join(cells) + eol


def _append_sheet_rows_unlocked(path: Path, rows: list[dict[str, str]], tag: str = "add") -> bool:
    """Add rows to the end of the company sheet (CSV only) in ONE atomic write, byte for byte everywhere else: BOM, line
    endings and quoting of the existing rows stay as they were, and a copy is kept as ``<name>.bak-before-<tag>-<date>``.
    Each value dict is keyed by canonical field (name, careers_url, source, active, ...); columns the sheet has but the values
    lack stay empty. False when the file is not a CSV, is missing, or has no name or link column."""
    parts = _sheet_parts(path)
    if parts is None or not rows:
        return False
    bom, text, _recs, head, eol = parts
    if not text.endswith(("\n", "\r")):
        text += eol
    _replace_sheet(path, bom, text + "".join(_sheet_line(head, v, eol) for v in rows), tag)
    return True


def _remove_sheet_rows(path: Path, pairs: list[tuple[str, str]], tag: str = "undo-add") -> int:
    with _guard(path.parent, f".{path.name}.guard"):
        return _remove_sheet_rows_unlocked(path, pairs, tag)


def _remove_sheet_rows_unlocked(path: Path, pairs: list[tuple[str, str]], tag: str = "undo-add") -> int:
    """Delete the rows whose name AND careers link match one of ``pairs`` AND whose source is the app's own mark. Every other
    byte stays. Returns how many rows went; 0 (and no write, no backup) when none matched or the file is not editable."""
    from .sheets.safety import escape_cell

    parts = _sheet_parts(path)
    if parts is None:
        return 0
    bom, text, recs, head, _eol = parts
    want = {(str(escape_cell(n)), str(escape_cell(u))) for n, u in pairs}
    ni, ui = head.index("name"), head.index("careers_url")
    si = head.index("source") if "source" in head else -1
    kept, gone = [], 0
    for i, (row, raw) in enumerate(recs):
        hit = (i > 0 and len(row) > max(ni, ui) and (row[ni].strip(), row[ui].strip()) in want
               and (si < 0 or (len(row) > si and row[si].strip() == ADD_SOURCE)))
        if hit:
            gone += 1
        else:
            kept.append(raw)
    if not gone:
        return 0
    _replace_sheet(path, bom, "".join(kept), tag)
    return gone


def _norm_header(h: str) -> str:
    return re.sub(r"[^a-z0-9]", "", h.lower())


def add_company(db: Database, settings, name: str, url: str) -> tuple[bool, str, str, bool]:
    """Save a new company: one row in the company sheet (when it is a CSV) and the companies table, active, never fetched.
    (ok, message, company_id, sheet_updated). Refuses a duplicate, a bad name and a bad or private link."""
    with _guard(settings.data_dir, "company-add.guard"):  # two adds at once: the second sees the first and is refused
        return _add_company(db, settings, name, url)


def _add_company(db: Database, settings, name: str, url: str) -> tuple[bool, str, str, bool]:
    nm = clean_name(name)
    if nm is None:
        return False, f"Type the company name (2 to {ADD_NAME_MAX} characters).", "", False
    clean = clean_url(url)
    if clean is None or not resolves_public(clean):
        return False, "That does not look like a web address. Paste a link that starts with http:// or https://.", "", False
    dup = find_duplicate(db, settings, nm, clean)
    if dup:
        return False, duplicate_message(dup), dup["company_id"], False
    from .discovery.detect import detect_from_url

    ats, cfg = detect_from_url(clean)
    cid = company_id_for(nm)
    sheet = False
    try:
        sheet = _append_sheet_row(settings.path(settings.paths.companies_source),
                                  {"name": nm, "careers_url": clean, "source": ADD_SOURCE, "active": "yes"})
    except Exception as e:  # noqa: BLE001 - the database copy is still worth saving
        log.warning("could not add to the company sheet: %s", type(e).__name__)
    db.upsert_company(Company(company_id=cid, name=nm, careers_url=clean, ats_type=ats, ats_config=dict(cfg),
                              source=ADD_SOURCE, active=True))
    return True, "Saved.", cid, sheet


def add_companies_bulk(db: Database, settings, items: list[tuple[str, str, str]]) -> list[dict]:
    """Save many tested companies at once. ``items`` is [(suggestion key, name, link)]. Everything is re-checked under the add
    lock (name, link, private-address guard, duplicates, also between the items), then ONE atomic sheet append (one backup)
    and the database rows. Returns one dict per item: {key, ok, cid, name, url, message}. Never raises."""
    out: list[dict] = []
    try:
        with _guard(settings.data_dir, "company-add.guard"):
            good: list[tuple[str, str, str, str]] = []
            seen: list[tuple[str, str]] = []
            for key, name, url in items:
                nm, clean = clean_name(name), clean_url(url)
                r = {"key": key, "ok": False, "cid": "", "name": nm or name, "url": clean or "", "message": "", "duplicate": False}
                out.append(r)
                if nm is None or clean is None or not resolves_public(clean):
                    r["message"] = "That link could not be used."
                    continue
                from .sheets.dedupe import board_key, name_key

                bk, ats_board = board_key(clean)
                if any(name_key(nm) == k or (ats_board and bk and bk == b) for k, b in seen) or \
                        any(company_id_for(nm) == g[1] for g in good):
                    r.update(duplicate=True, message=f"{nm} is already in this batch.")
                    continue
                dup = find_duplicate(db, settings, nm, clean)
                if dup:
                    r.update(duplicate=True, message=duplicate_message(dup))
                    continue
                seen.append((name_key(nm), bk if ats_board else ""))
                good.append((key, company_id_for(nm), nm, clean))
                r.update(ok=True, cid=company_id_for(nm))
            if not good:
                return out
            sheet = False
            try:
                sheet = _append_sheet_rows(settings.path(settings.paths.companies_source),
                                           [{"name": nm, "careers_url": u, "source": ADD_SOURCE, "active": "yes"} for _k, _c, nm, u in good])
            except Exception as e:  # noqa: BLE001 - the database copy is still worth saving
                log.warning("could not add to the company sheet: %s", type(e).__name__)
            from .discovery.detect import detect_from_url

            for _k, cid, nm, u in good:
                ats, cfg = detect_from_url(u)
                db.upsert_company(Company(company_id=cid, name=nm, careers_url=u, ats_type=ats, ats_config=dict(cfg),
                                          source=ADD_SOURCE, active=True))
            for r in out:
                if r["ok"]:
                    r["sheet"] = sheet
    except Exception as e:  # noqa: BLE001
        log.warning("bulk add failed: %s", type(e).__name__)
        for r in out:
            if r.get("ok"):
                r.update(ok=False, message="The app could not save this one. Nothing was changed for it.")
    return out


def remove_added_companies(db: Database, settings, items: list[tuple[str, str, str]]) -> dict:
    """The batch Undo: ``items`` is [(company_id, name, link)] as saved by add_companies_bulk. Takes the rows out of the sheet
    (one locked atomic edit, one backup) and the never-fetched companies out of the database. Returns counts."""
    res = {"removed": 0, "kept": 0, "sheet_rows": 0}
    with _guard(settings.data_dir, "company-add.guard"):
        try:
            res["sheet_rows"] = _remove_sheet_rows(settings.path(settings.paths.companies_source), [(n, u) for _c, n, u in items])
        except Exception as e:  # noqa: BLE001
            log.warning("could not edit the company sheet: %s", type(e).__name__)
        for cid, _n, _u in items:
            if db.delete_unused_company(cid):
                res["removed"] += 1
            else:
                res["kept"] += 1
    return res


def now_utc() -> datetime:
    return datetime.now(timezone.utc)


def prune_probes(probes: dict, now: float | None = None) -> None:
    """Forget link-test results older than an hour."""
    now = time.time() if now is None else now
    for k in [k for k, v in list(probes.items()) if now - float(v.get("at", now)) > PROBE_KEEP_SECONDS]:
        probes.pop(k, None)
