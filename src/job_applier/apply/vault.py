"""Per-employer credential vault, session reuse and account-creation consent.

The browser uses this only for hosts the owner consented to (``./run
account-consent``); callers must check ``create_account_allowed`` first.

Credentials (macOS Keychain, via the ``security`` CLI)
------------------------------------------------------
Generic-password item, service ``job-applier:<host>``, account = login email.

Exposure trade-off for the password. ``security add-generic-password -w
<pw>`` puts the secret in argv, visible to every local process via ``ps``.
``-w`` with no value prompts on /dev/tty, so stdin piping does not work
either. The least-exposed option is ``security -i``, which reads *commands*
from stdin: the argv is just ``["security", "-i"]`` and the command line
(with the password hex-encoded via ``-X``, so no quoting issues) travels over
a pipe. Residual exposure: the secret is briefly in this process's memory
and in the pipe, and ``get`` reads it back from ``security``'s stdout.
argv is never logged and never contains a secret.

Sessions (browser storage state)
--------------------------------
Stored as JSON in ``data/sessions/<host>.json``, mode 0600, directory 0700.
They are NOT encrypted at rest. The Python stdlib has no authenticated
cipher (AES/ChaCha) and homemade crypto is worse than none, so protection is
file permissions plus FileVault full-disk encryption. No expiry is imposed
here; a session is deleted only by ``mark_rejected`` or ``delete_session``.

Domain scoping: a record is only found for the exact normalised host it was
saved under (no stdlib public-suffix list, so no parent/child inference).
"""

from __future__ import annotations

import ipaddress
import json
import logging
import os
import re
import secrets
import string
import subprocess
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit

log = logging.getLogger(__name__)

SERVICE_PREFIX = "job-applier:"
SECURITY_BIN = "/usr/bin/security"
_NOT_FOUND = 44  # errSecItemNotFound exit status
MIN_PASSWORD_LENGTH = 20
DEFAULT_SYMBOLS = "!@#%^*-_+=?"
_HOST_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)+$")
_EMAIL_RE = re.compile(r"^[A-Za-z0-9._%+\-]{1,64}@[A-Za-z0-9.\-]{1,255}$")
# Visually ambiguous characters are dropped; they cause typos when read aloud.
_LOWER = "abcdefghijkmnopqrstuvwxyz"
_UPPER = "ABCDEFGHJKLMNPQRSTUVWXYZ"
_DIGITS = "23456789"

# runner(argv, stdin_text) -> (returncode, stdout)
Runner = Callable[[list[str], str | None], tuple[int, str]]


class VaultError(Exception):
    pass


class ConsentRequired(VaultError):
    pass


class DomainError(VaultError):
    pass


def _default_runner(argv: list[str], stdin: str | None) -> tuple[int, str]:
    proc = subprocess.run(  # noqa: S603 - fixed binary, no shell
        argv, input=stdin, capture_output=True, text=True, timeout=30, check=False
    )
    return proc.returncode, proc.stdout


def normalize_domain(value: str) -> str:
    """Return the exact lowercase host for a hostname or https URL, else raise."""
    raw = (value or "").strip()
    if "://" in raw:
        parts = urlsplit(raw)
        if parts.scheme != "https" or parts.username or parts.password:
            raise DomainError("only plain https URLs are accepted")
        raw = parts.hostname or ""
    host = raw.lower().rstrip(".")
    try:
        ipaddress.ip_address(host)
        raise DomainError("IP addresses are not valid employer domains")
    except ValueError:
        pass
    if not _HOST_RE.fullmatch(host) or len(host) > 253:
        raise DomainError(f"not a valid hostname: {value[:80]!r}")
    return host


def generate_password(length: int = 24, symbols: str = DEFAULT_SYMBOLS) -> str:
    """Random password with at least one lower, upper, digit and symbol."""
    if length < MIN_PASSWORD_LENGTH:
        raise ValueError(f"length must be at least {MIN_PASSWORD_LENGTH}")
    if not symbols or any(c not in string.punctuation for c in symbols):
        raise ValueError("symbols must be a non-empty set of ASCII punctuation")
    if any(c in symbols for c in "\"'\\`<>& "):
        raise ValueError("symbols may not include quotes, backslash, <, >, & or space")
    pools = [_LOWER, _UPPER, _DIGITS, symbols]
    chars = [secrets.choice(p) for p in pools]
    allchars = "".join(pools)
    chars += [secrets.choice(allchars) for _ in range(length - len(chars))]
    secrets.SystemRandom().shuffle(chars)
    return "".join(chars)


@dataclass(frozen=True)
class Credential:
    domain: str
    email: str
    password: str = field(repr=False)
    pending: bool = False


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class Vault:
    def __init__(self, data_dir: Path, runner: Runner | None = None) -> None:
        self.dir = Path(data_dir) / "sessions"
        self._run = runner or _default_runner
        self._index_path = self.dir / "vault-index.json"

    # ------------------------------------------------------------- index
    def _ensure_dir(self) -> None:
        self.dir.mkdir(parents=True, exist_ok=True)
        os.chmod(self.dir, 0o700)

    def _load(self) -> dict:
        try:
            data = json.loads(self._index_path.read_text(encoding="utf-8"))
        except (FileNotFoundError, json.JSONDecodeError):
            data = {}
        data.setdefault("accounts", {})
        data.setdefault("consent", {})
        return data

    def _save(self, data: dict) -> None:
        self._ensure_dir()
        self._write_private(self._index_path, json.dumps(data, indent=2, sort_keys=True))

    @staticmethod
    def _write_private(path: Path, text: str) -> None:
        tmp = path.with_suffix(path.suffix + ".tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)

    # ------------------------------------------------------- keychain
    @staticmethod
    def _service(host: str) -> str:
        return SERVICE_PREFIX + host

    def _keychain_add(self, host: str, email: str, password: str) -> None:
        if not password or any(ord(c) < 32 for c in password):
            raise VaultError("password is empty or has control characters")
        hexpw = password.encode("utf-8").hex()
        # host and email are validated to contain no spaces or quotes.
        cmd = f"add-generic-password -U -s {self._service(host)} -a {email} -X {hexpw}\n"
        rc, _ = self._run([SECURITY_BIN, "-i"], cmd)
        if rc != 0:
            raise VaultError(f"keychain write failed (exit {rc})")

    def _keychain_get(self, host: str, email: str) -> str | None:
        rc, out = self._run(
            [SECURITY_BIN, "find-generic-password", "-s", self._service(host), "-a", email, "-w"],
            None,
        )
        if rc == _NOT_FOUND:
            return None
        if rc != 0:
            raise VaultError(f"keychain read failed (exit {rc})")
        return out[:-1] if out.endswith("\n") else out

    def _keychain_delete(self, host: str, email: str) -> bool:
        rc, _ = self._run(
            [SECURITY_BIN, "delete-generic-password", "-s", self._service(host), "-a", email], None
        )
        if rc not in (0, _NOT_FOUND):
            raise VaultError(f"keychain delete failed (exit {rc})")
        return rc == 0

    # ------------------------------------------------------ credentials
    def save_credential(self, domain: str, email: str, password: str, *, pending: bool = False) -> None:
        host = normalize_domain(domain)
        if not _EMAIL_RE.fullmatch(email or ""):
            raise VaultError("invalid login email")
        data = self._load()
        old = data["accounts"].get(host)
        self._keychain_add(host, email, password)
        if old and old["email"] != email:
            self._keychain_delete(host, old["email"])
        data["accounts"][host] = {"email": email, "pending": bool(pending), "saved": _now()}
        self._save(data)

    def get_credential(self, domain: str) -> Credential | None:
        """Exact-host lookup only; lookalike or parent/child hosts return None."""
        host = normalize_domain(domain)
        rec = self._load()["accounts"].get(host)
        if not rec:
            return None
        pw = self._keychain_get(host, rec["email"])
        if pw is None:
            return None
        return Credential(host, rec["email"], pw, bool(rec.get("pending")))

    def delete_credential(self, domain: str) -> bool:
        host = normalize_domain(domain)
        data = self._load()
        rec = data["accounts"].pop(host, None)
        if not rec:
            return False
        self._keychain_delete(host, rec["email"])
        self._save(data)
        return True

    # --------------------------------------------------------- consent
    def record_consent(self, domain: str) -> None:
        """Call only after an explicit user confirmation for this employer."""
        host = normalize_domain(domain)
        data = self._load()
        data["consent"][host] = _now()
        self._save(data)

    def revoke_consent(self, domain: str) -> None:
        host = normalize_domain(domain)
        data = self._load()
        if data["consent"].pop(host, None) is not None:
            self._save(data)

    def create_account_allowed(self, domain: str) -> bool:
        return normalize_domain(domain) in self._load()["consent"]

    # -------------------------------------- account-creation workflow
    def create_pending_credential(
        self, domain: str, email: str, *, length: int = 24, symbols: str = DEFAULT_SYMBOLS
    ) -> str:
        """D44: generate and store a pending password BEFORE the account exists."""
        if not self.create_account_allowed(domain):
            raise ConsentRequired(f"no recorded user consent to create an account on {domain}")
        pw = generate_password(length, symbols)
        self.save_credential(domain, email, pw, pending=True)
        return pw

    def confirm_account(self, domain: str) -> None:
        host = normalize_domain(domain)
        data = self._load()
        rec = data["accounts"].get(host)
        if not rec:
            raise VaultError(f"no credential saved for {host}")
        rec["pending"] = False
        self._save(data)

    def discard_pending(self, domain: str) -> bool:
        """Remove a pending credential (account creation failed); confirmed ones stay."""
        host = normalize_domain(domain)
        rec = self._load()["accounts"].get(host)
        if rec and rec.get("pending"):
            return self.delete_credential(host)
        return False

    # -------------------------------------------------------- sessions
    def _session_path(self, host: str) -> Path:
        p = (self.dir / f"{host}.session.json").resolve()
        if p.parent != self.dir.resolve():
            raise DomainError("session path escapes the sessions directory")
        return p

    def save_session(self, domain: str, state: dict) -> Path:
        """Persist Playwright storage_state for one host (0600, unencrypted; see module doc)."""
        path = self._session_path(normalize_domain(domain))
        self._ensure_dir()
        self._write_private(path, json.dumps(state))
        return path

    def load_session(self, domain: str) -> dict | None:
        path = self._session_path(normalize_domain(domain))
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return None
        except json.JSONDecodeError:
            path.unlink(missing_ok=True)
            return None

    def delete_session(self, domain: str) -> bool:
        path = self._session_path(normalize_domain(domain))
        existed = path.exists()
        path.unlink(missing_ok=True)
        return existed

    def mark_rejected(self, domain: str) -> bool:
        """D45: the site refused the login. Drop the session AND the saved credential at once (no
        retries). Consent stays, so the owner can recreate the account. True if anything was removed."""
        host = normalize_domain(domain)
        had_session = self.delete_session(host)
        had_cred = self.delete_credential(host)
        return had_session or had_cred

    def forget(self, domain: str) -> bool:
        """Remove credential, session and consent for one exact host."""
        host = normalize_domain(domain)
        had_consent = host in self._load()["consent"]
        removed = self.mark_rejected(host)
        self.revoke_consent(host)
        return removed or had_consent

    # ---------------------------------------------------------- status
    def status(self) -> dict:
        """Names only; never passwords, emails' secrets or session contents."""
        data = self._load()
        sessions = sorted(
            p.name.removesuffix(".session.json") for p in self.dir.glob("*.session.json")
        ) if self.dir.exists() else []
        return {
            "credentials": [
                {"domain": d, "email": r["email"], "pending": bool(r.get("pending"))}
                for d, r in sorted(data["accounts"].items())
            ],
            "sessions": sessions,
            "consent": sorted(data["consent"]),
        }
