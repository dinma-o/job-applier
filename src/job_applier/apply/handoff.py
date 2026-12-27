"""Hand-off: keep the browser open at a human step and wait for the owner (stage 1: no web page, no server).

A job that meets a sign-in wall, CAPTCHA, consent boxes or owner-only questions is recorded here as ``waiting``
while the caller keeps the page open. The wait ends when the blocking condition clears (``check``), a resume
or skip signal arrives (files ``data/handoff/<job-id>.resume`` / ``.skip``, written by ``signal_resume`` and
``signal_skip``), or ``wait_minutes`` runs out. Nothing here touches the browser or submits anything.
State lives in ``data/handoff/handoff.sqlite`` (mode 0600), apart from the apply queue, so reading the queue
(``./run review``) never contends with a waiting job.
"""

from __future__ import annotations

import logging
import re
import sqlite3
import subprocess
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable

log = logging.getLogger("job_applier")

POLL_SECONDS = 2.0
# Keychain sign-in kinds (A112). Each is a needs-you "kind" the UI shows; the queue still files them as login/consent.
SIGN_IN_KINDS = frozenset({"sign_in_needed", "sign_in_failed"})
ACCOUNT_KINDS = frozenset({"create_account_confirm", "consent_boxes", "email_code"})
HANDOFF_REASONS = frozenset({"login", "captcha", "consent", "needs_input", "form_errors", "verify"}) | SIGN_IN_KINDS | ACCOUNT_KINDS  # human steps worth waiting for; verify = emailed link/code (D44 reversed); form_errors = the site rejected the step (A116)
EXTEND_CAP_HOURS = 6  # a heartbeat never keeps one wait open longer than this in total
STATUSES = ("waiting", "resumed", "expired", "skipped")
_SAFE = re.compile(r"[^A-Za-z0-9_.-]")


def default_data_dir() -> Path:
    from ..config import project_root
    return project_root() / "data"


def _dir(data_dir: Path | str | None) -> Path:
    d = Path(data_dir) if data_dir is not None else default_data_dir()
    d = d / "handoff"
    d.mkdir(parents=True, exist_ok=True)
    try:
        d.chmod(0o700)
    except OSError:
        pass
    return d


def _safe(job_id: str) -> str:
    return _SAFE.sub("_", str(job_id))[:120] or "job"


def _signal_path(data_dir, job_id: str, kind: str) -> Path:
    return _dir(data_dir) / f"{_safe(job_id)}.{kind}"


def _connect(data_dir) -> sqlite3.Connection:
    path = _dir(data_dir) / "handoff.sqlite"
    fresh = not path.exists()
    if fresh:
        path.touch(mode=0o600)
    conn = sqlite3.connect(path, timeout=5)
    conn.row_factory = sqlite3.Row
    conn.execute(
        "CREATE TABLE IF NOT EXISTS handoff (id INTEGER PRIMARY KEY AUTOINCREMENT, job_id TEXT NOT NULL, "
        "company TEXT NOT NULL DEFAULT '', reason TEXT NOT NULL, page_kind TEXT NOT NULL DEFAULT '', "
        "started_at TEXT NOT NULL, expires_at TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'waiting')")
    if "host" not in {r[1] for r in conn.execute("PRAGMA table_info(handoff)")}:
        conn.execute("ALTER TABLE handoff ADD COLUMN host TEXT NOT NULL DEFAULT ''")
    try:
        path.chmod(0o600)
    except OSError:
        pass
    return conn


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _iso(t: datetime) -> str:
    return t.replace(microsecond=0).isoformat()


def signal_resume(job_id: str, data_dir: Path | str | None = None) -> Path:
    """Tell a waiting job to carry on now (the owner finished the step)."""
    p = _signal_path(data_dir, job_id, "resume")
    p.touch(mode=0o600)
    return p


def signal_skip(job_id: str, data_dir: Path | str | None = None) -> Path:
    """Tell a waiting job to give up: it is parked as needs_human and the browser closes."""
    p = _signal_path(data_dir, job_id, "skip")
    p.touch(mode=0o600)
    return p


class HandoffError(Exception):
    """The owner's action does not fit the step the job is waiting at. The text is safe to show."""


def _waiting_row(job_id: str, kinds: frozenset, data_dir) -> dict:
    for w in list_waiting(data_dir):
        if w["id"] == job_id and w["reason"] in kinds and w["host"]:
            return w
    raise HandoffError("This job is not waiting for a sign-in right now.")


def save_login(job_id: str, email: str, password: str, data_dir: Path | str | None = None, *, vault=None) -> str:
    """The owner typed the login for the host the job is waiting at (sign_in_needed / sign_in_failed). It goes to
    the Keychain through the vault (the password travels on stdin, never argv), the parked page is told to carry
    on, and the browser flow signs in with it. The host comes from the waiting row, never from the caller, so a
    lookalike host cannot be injected. The password is not logged and not part of any message. Returns the host."""
    from .vault import Vault, VaultError
    row = _waiting_row(job_id, SIGN_IN_KINDS, data_dir)
    if not isinstance(password, str) or not password or len(password) > 256 or any(ord(c) < 32 for c in password):
        raise HandoffError("Enter the password for this site.")
    v = vault or Vault(Path(data_dir) if data_dir is not None else default_data_dir())
    try:
        v.save_credential(row["host"], (email or "").strip(), password)
    except VaultError:
        raise HandoffError("That login could not be saved. Check the email address and try again.") from None
    signal_resume(job_id, data_dir)
    return row["host"]


def allow_account(job_id: str, data_dir: Path | str | None = None, *, vault=None) -> str:
    """The owner said yes to "Create an account on <host>?": consent is recorded for that exact host and the page
    carries on to the create form. Returns the host."""
    from .vault import Vault
    row = _waiting_row(job_id, SIGN_IN_KINDS | {"create_account_confirm"}, data_dir)
    v = vault or Vault(Path(data_dir) if data_dir is not None else default_data_dir())
    v.record_consent(row["host"])
    signal_resume(job_id, data_dir)
    return row["host"]


def heartbeat(job_id: str, data_dir: Path | str | None = None, minutes: float = 30.0, now: datetime | None = None) -> bool:
    """The owner is on the hand-off page: push the expiry of the job's waiting row to ``minutes`` from now (never
    earlier than it was, never past EXTEND_CAP_HOURS after the wait began). True if a waiting row was extended."""
    now = now or _utcnow()
    conn = _connect(data_dir)
    try:
        row = conn.execute("SELECT id, started_at, expires_at FROM handoff WHERE job_id = ? AND status = 'waiting' "
                           "ORDER BY id DESC LIMIT 1", (job_id,)).fetchone()
        if row is None:
            return False
        cur = datetime.fromisoformat(row["expires_at"])
        cap = datetime.fromisoformat(row["started_at"]) + timedelta(hours=EXTEND_CAP_HOURS)
        new = min(max(cur, now + timedelta(minutes=minutes)), max(cap, cur))
        if new > cur:
            conn.execute("UPDATE handoff SET expires_at = ? WHERE id = ?", (_iso(new), row["id"]))
            conn.commit()
        return True
    finally:
        conn.close()


def _steps_path(data_dir, job_id: str) -> Path:
    return _dir(data_dir) / f"{_safe(job_id)}.steps.json"


def save_steps(job_id: str, steps: list[dict], current: str = "", total: int = 0, data_dir: Path | str | None = None) -> None:
    """The application's progress for the pages: [{name, state: done|current|todo}]. Names are page headings (labels), never values."""
    import json
    clean = [{"name": str(s.get("name", ""))[:60], "state": s.get("state") if s.get("state") in ("done", "current", "todo") else "todo"}
             for s in steps[:40]]
    p = _steps_path(data_dir, job_id)
    p.write_text(json.dumps({"steps": clean, "current": str(current)[:60], "total": int(total or len(clean))}), encoding="utf-8")
    try:
        p.chmod(0o600)
    except OSError:
        pass


def load_steps(job_id: str, data_dir: Path | str | None = None) -> dict:
    import json
    try:
        d = json.loads(_steps_path(data_dir, job_id).read_text(encoding="utf-8"))
        return d if isinstance(d, dict) and isinstance(d.get("steps"), list) else {}
    except (OSError, ValueError):
        return {}


def expire_waiting(job_ids: list[str], data_dir: Path | str | None = None) -> int:
    """End 'waiting' rows whose browser page no longer exists (the app that held it was restarted). Returns how many."""
    if not job_ids:
        return 0
    conn = _connect(data_dir)
    try:
        cur = conn.execute(f"UPDATE handoff SET status = 'expired' WHERE status = 'waiting' AND job_id IN ({','.join('?' * len(job_ids))})",
                           list(job_ids))
        conn.commit()
        return cur.rowcount
    finally:
        conn.close()


def list_waiting(data_dir: Path | str | None = None, now: datetime | None = None) -> list[dict]:
    """Waiting items: id (job id), company, reason, page_kind, minutes_left. Expired rows are not listed."""
    now = now or _utcnow()
    out = []
    conn = _connect(data_dir)
    try:
        for r in conn.execute("SELECT * FROM handoff WHERE status = 'waiting' ORDER BY started_at, id"):
            left = (datetime.fromisoformat(r["expires_at"]) - now).total_seconds() / 60
            if left <= 0:
                continue
            out.append({"id": r["job_id"], "company": r["company"], "reason": r["reason"],
                        "page_kind": r["page_kind"], "host": r["host"], "minutes_left": round(left, 1),
                        "minutes_waiting": round(max(0.0, (now - datetime.fromisoformat(r["started_at"])).total_seconds() / 60), 1)})
    finally:
        conn.close()
    return out


def _row_expiry(conn, row_id: int, fallback: datetime) -> datetime:
    try:
        r = conn.execute("SELECT expires_at FROM handoff WHERE id = ?", (row_id,)).fetchone()
        return datetime.fromisoformat(r["expires_at"]) if r else fallback
    except Exception:  # noqa: BLE001
        return fallback


def _consume(path: Path) -> bool:
    if path.exists():
        try:
            path.unlink()
        except OSError:
            pass
        return True
    return False


def _caffeinate(seconds: int, runner: Callable[..., object]):
    try:
        return runner(["caffeinate", "-di", "-t", str(max(1, int(seconds)))])
    except Exception as e:  # noqa: BLE001 - staying awake is best effort
        log.warning("could not start caffeinate: %s", type(e).__name__)
        return None


def _stop(proc) -> None:
    if proc is None:
        return
    try:
        proc.terminate()
        try:
            proc.wait(timeout=3)
        except Exception:  # noqa: BLE001
            proc.kill()
            proc.wait(timeout=3)
    except Exception:  # noqa: BLE001
        pass


@dataclass
class Handoff:
    """Settings and injected collaborators for the waits of one run. Jobs run one after another, so one wait at a time."""

    data_dir: Path
    wait_minutes: int = 30
    notify: Callable[[str, str], object] | None = None  # (company, reason) -> alert; called once per wait
    company: str = ""
    job_id: str = ""
    now: Callable[[], datetime] = _utcnow
    sleep: Callable[[float], None] = time.sleep
    runner: Callable[..., object] = subprocess.Popen  # starts caffeinate; tests inject a fake
    poll: float = POLL_SECONDS
    page: object = None  # set by the browser while a wait is open (web app live view)
    host: str = ""  # exact employer host of a sign-in / account step (never an email or password)
    message: str = ""  # the internal text of the step; for the log and the plain-words mapping only
    fields: list = field(default_factory=list)  # the questions still open on the page: id, label, kind, options... (A116)
    answers: dict | None = None  # the owner's answers from the app, {field id: text or True}; the browser fills them in
    skip_learn: set = field(default_factory=set)  # normalised labels the owner chose not to remember
    steps: list = field(default_factory=list)  # [{name, state}] the application's progress

    def wait(self, reason: str, check: Callable[[], bool], *, page_kind: str = "") -> str:
        """Block until ``check()`` is true (cleared), a signal arrives (resumed/skipped) or time runs out (expired).

        Returns "cleared" | "resumed" | "skipped" | "expired". The row ends as resumed (cleared or resumed),
        skipped or expired; caffeinate is always terminated; Ctrl-C propagates after the row is closed."""
        start = self.now()
        expires = start + timedelta(minutes=self.wait_minutes)
        resume, skip = (_signal_path(self.data_dir, self.job_id, k) for k in ("resume", "skip"))
        _consume(resume), _consume(skip)  # a stale signal from an earlier attempt must not end this wait
        conn = _connect(self.data_dir)
        cur = conn.execute(
            "INSERT INTO handoff (job_id, company, reason, page_kind, started_at, expires_at, status, host) "
            "VALUES (?, ?, ?, ?, ?, ?, 'waiting', ?)",
            (self.job_id, self.company, reason, page_kind, _iso(start), _iso(expires), self.host))
        conn.commit()
        row = cur.lastrowid
        caf = _caffeinate(max(self.wait_minutes * 60 + 60, EXTEND_CAP_HOURS * 3600), self.runner)
        outcome, final = "skipped", "skipped"  # what an interrupt records
        try:
            if self.notify is not None:
                try:
                    self.notify(self.company, reason)
                except Exception as e:  # noqa: BLE001 - an alert never breaks the wait
                    log.warning("hand-off alert failed: %s", type(e).__name__)
            while True:
                if _consume(skip):
                    outcome = final = "skipped"
                    break
                if _consume(resume):
                    outcome, final = "resumed", "resumed"
                    break
                try:
                    if check():
                        outcome, final = "cleared", "resumed"
                        break
                except Exception:  # noqa: BLE001 - a page mid-navigation is "not yet"
                    pass
                expires = _row_expiry(conn, row, expires)  # a heartbeat from the hand-off page may have extended it
                if self.now() >= expires:
                    outcome = final = "expired"
                    break
                self.sleep(self.poll)
            return outcome
        finally:
            _stop(caf)
            try:
                conn.execute("UPDATE handoff SET status = ? WHERE id = ?", (final, row))
                conn.commit()
            finally:
                conn.close()
