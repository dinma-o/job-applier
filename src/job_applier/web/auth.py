"""Pairing, device sessions, CSRF tokens and the audit log (no network, no secrets in logs).

A pairing code (6 digits, 10 minutes, single use) comes from ``./run web pair`` or the Mac's own /pair/new page.
Entering it on a new device creates a random 32-byte token; only its SHA-256 hash is stored in
``data/web_devices.json`` (mode 0600). The browser keeps the token in the ``ja_session`` cookie.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import secrets
import tempfile
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable

COOKIE = "ja_session"
SESSION_DAYS = 14  # idle lifetime: renewed every time the device is used
MAX_SESSION_DAYS = 90  # absolute limit since pairing, however often it is used
CODE_MINUTES = 10
MAX_ATTEMPTS = 5
ATTEMPT_WINDOW = 600  # seconds
LOCKOUT = 600  # seconds
_RENEW_EVERY = 60  # seconds between last_seen writes per device


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(t: datetime) -> str:
    return t.replace(microsecond=0).isoformat()


def _hash(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def _write_private(path: Path, text: str) -> None:
    """Atomic write, mode 0600."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".web-", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def device_label(user_agent: str) -> str:
    """A short, harmless description such as 'iPhone Safari' (never the raw header)."""
    ua = user_agent or ""
    device = next((n for k, n in (("iPhone", "iPhone"), ("iPad", "iPad"), ("Android", "Android"),
                                  ("Macintosh", "Mac"), ("Windows", "Windows"), ("Linux", "Linux")) if k in ua), "device")
    browser = next((n for k, n in (("Edg/", "Edge"), ("Firefox", "Firefox"), ("Chrome", "Chrome"), ("CriOS", "Chrome"),
                                   ("Safari", "Safari")) if k in ua), "browser")
    return f"{device} {browser}"


# ------------------------------------------------------------------ pairing codes


class Pairing:
    """One active pairing code in ``data/web_pairing.json`` (hash only), shared by the CLI and the server."""

    def __init__(self, data_dir: Path | str, *, now: Callable[[], datetime] = _now):
        self.path = Path(data_dir) / "web_pairing.json"
        self.now = now

    def new_code(self) -> str:
        code = f"{secrets.randbelow(10**6):06d}"
        exp = self.now() + timedelta(minutes=CODE_MINUTES)
        _write_private(self.path, json.dumps({"code_hash": _hash(code), "expires": _iso(exp)}))
        return code

    def consume(self, code: str) -> bool:
        """True and the code is destroyed when it matches and has not expired."""
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            exp = datetime.fromisoformat(data["expires"])
            good = data["code_hash"]
        except (OSError, ValueError, KeyError, TypeError):
            return False
        if self.now() >= exp:
            self._drop()
            return False
        if not hmac.compare_digest(_hash(re.sub(r"\D", "", code or "")), good):
            return False
        self._drop()  # single use
        return True

    def _drop(self) -> None:
        try:
            self.path.unlink()
        except OSError:
            pass


class PairLimiter:
    """5 wrong codes in 10 minutes lock pairing for 10 minutes. Global: behind Tailscale every client looks the same."""

    def __init__(self, *, clock: Callable[[], float] = time.monotonic, max_attempts: int = MAX_ATTEMPTS,
                 window: float = ATTEMPT_WINDOW, lockout: float = LOCKOUT):
        self.clock, self.max, self.window, self.lockout = clock, max_attempts, window, lockout
        self._fails: list[float] = []
        self._locked_until = 0.0
        self._lock = threading.Lock()

    def locked(self) -> bool:
        with self._lock:
            return self.clock() < self._locked_until

    def seconds_left(self) -> int:
        with self._lock:
            return max(0, int(self._locked_until - self.clock()) + 1) if self.clock() < self._locked_until else 0

    def fail(self) -> None:
        with self._lock:
            t = self.clock()
            self._fails = [x for x in self._fails if t - x < self.window] + [t]
            if len(self._fails) >= self.max:
                self._locked_until = t + self.lockout
                self._fails = []

    def success(self) -> None:
        with self._lock:
            self._fails = []


# ------------------------------------------------------------------ devices


@dataclass
class Device:
    id: str
    label: str
    created_at: str
    last_seen: str
    csrf: str = ""


class DeviceStore:
    """``data/web_devices.json``: token hashes only. Read on every request, so a revoke applies at once."""

    def __init__(self, data_dir: Path | str, *, now: Callable[[], datetime] = _now):
        self.path = Path(data_dir) / "web_devices.json"
        self.now = now
        self._lock = threading.Lock()
        self._last_write: dict[str, float] = {}

    def _load(self) -> list[dict]:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            return [d for d in data.get("devices", []) if isinstance(d, dict)]
        except (OSError, ValueError, AttributeError):
            return []

    def _save(self, devices: list[dict]) -> None:
        _write_private(self.path, json.dumps({"devices": devices}, indent=1))

    def add(self, label: str) -> tuple[str, str]:
        """New device: returns (device id, token). Only the hash is stored."""
        token = secrets.token_hex(32)
        dev_id = secrets.token_hex(3)
        with self._lock:
            devices = self._load()
            stamp = _iso(self.now())
            devices.append({"id": dev_id, "label": label[:60], "token_hash": _hash(token),
                            "created_at": stamp, "last_seen": stamp})
            self._save(devices)
        return dev_id, token

    def lookup(self, token: str) -> Device | None:
        """The device for a valid, unexpired token (and slide its expiry), else None."""
        if not token or not re.fullmatch(r"[0-9a-f]{64}", token):
            return None
        h = _hash(token)
        with self._lock:
            devices = self._load()
            for d in devices:
                if hmac.compare_digest(str(d.get("token_hash", "")), h):
                    try:
                        seen = datetime.fromisoformat(d["last_seen"])
                    except (KeyError, ValueError):
                        return None
                    if self.now() - seen > timedelta(days=SESSION_DAYS):
                        return None
                    if not d.get("created_at"):  # an old record: start its 90-day clock now, once
                        d["created_at"] = _iso(self.now())
                        self._save(devices)
                    try:
                        paired = datetime.fromisoformat(d["created_at"])
                    except ValueError:
                        return None
                    if self.now() - paired > timedelta(days=MAX_SESSION_DAYS):
                        return None
                    mono = time.monotonic()
                    if mono - self._last_write.get(d["id"], -1e9) >= _RENEW_EVERY:
                        d["last_seen"] = _iso(self.now())
                        self._save(devices)
                        self._last_write[d["id"]] = mono
                    return Device(d["id"], d.get("label", ""), d.get("created_at", ""), d["last_seen"],
                                  csrf=csrf_for(token))
        return None

    def list(self) -> list[Device]:
        return [Device(d.get("id", ""), d.get("label", ""), d.get("created_at", ""), d.get("last_seen", ""))
                for d in self._load()]

    def revoke(self, dev_id: str) -> bool:
        with self._lock:
            devices = self._load()
            keep = [d for d in devices if d.get("id") != dev_id]
            if len(keep) == len(devices):
                return False
            self._save(keep)
            return True

    def revoke_all(self) -> int:
        with self._lock:
            n = len(self._load())
            self._save([])
            self._last_write.clear()
            try:  # a code that was already shown must not pair a new device after "sign out everywhere"
                (self.path.parent / "web_pairing.json").unlink()
            except OSError:
                pass
            return n


def revoke_all_devices(data_dir: Path | str, who: str = "cli") -> int:
    """Sign out every paired device at once (the session cookies stop working on their next request) and log it."""
    n = DeviceStore(data_dir).revoke_all()
    AuditLog(data_dir).write(who, "revoke_all", str(n))
    return n


def csrf_for(token: str) -> str:
    """The per-session CSRF token: derived from the session token, embedded in every page."""
    return hmac.new(token.encode(), b"ja-csrf", hashlib.sha256).hexdigest()[:40]


def cookie_header(token: str, *, secure: bool) -> str:
    parts = [f"{COOKIE}={token}", "HttpOnly", "SameSite=Strict", "Path=/", f"Max-Age={SESSION_DAYS * 86400}"]
    if secure:
        parts.append("Secure")
    return "; ".join(parts)


def clear_cookie_header(*, secure: bool) -> str:
    parts = [f"{COOKIE}=", "HttpOnly", "SameSite=Strict", "Path=/", "Max-Age=0"]
    if secure:
        parts.append("Secure")
    return "; ".join(parts)


# ------------------------------------------------------------------ audit log

_ACTIONS = frozenset({"pair", "pair_fail", "pair_locked", "select", "select_forced", "unselect", "start", "continue", "marked_applied", "application_add", "save_login", "create_account", "skip", "submit",
                      "hold", "revoke", "cancel", "live_click", "live_type", "live_key", "check_start", "check_stop",
                      "check_fixlink", "check_exit", "recheck", "revoke_all", "stage",
                      "submit_refused", "reopen", "hide", "unhide", "rescue", "rescue_undo", "lead_dismiss", "company_add", "company_add_bulk", "company_add_bulk_undo", "links_add", "rule_add", "rule_undo", "form_link", "dismiss", "dismiss_undo", "answers", "mail_confirm", "mail_not", "mail_undo", "mail_sync"})
_SAFE = re.compile(r"[^A-Za-z0-9_.:-]")


class AuditLog:
    """``data/web_audit.log`` (0600): time, device id, action, job ref. Never a password, answer, email or token."""

    def __init__(self, data_dir: Path | str):
        self.path = Path(data_dir) / "web_audit.log"
        self._lock = threading.Lock()

    def write(self, device_id: str, action: str, ref: str = "") -> None:
        if action not in _ACTIONS:
            raise ValueError(f"unknown audit action {action!r}")
        line = f"{_iso(_now())} {_SAFE.sub('_', device_id or '-')[:16]} {action} {_SAFE.sub('_', ref or '-')[:40]}\n"
        with self._lock:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            fd = os.open(self.path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
            try:
                os.write(fd, line.encode())
            finally:
                os.close(fd)
            try:
                os.chmod(self.path, 0o600)
            except OSError:
                pass
