"""Network-outage guard: tell "the Mac is offline" apart from "this company's board is broken".

A run made while offline used to record hundreds of company failures, mark boards unresolved and start "repairing"
working companies. Everything here is about never letting an outage look like a company problem:

* ``is_outage_error`` / ``is_connection_error`` classify an error message (DNS failure, no network, browser offline).
* ``check_connectivity`` / ``wait_for_network`` look before a run starts (DNS + one HTTPS request to a few
  well-known hosts the tool uses anyway). Both take injectable functions, so tests never touch the network.
* ``write_run_status`` / ``read_run_status`` keep one small note ("Last run skipped: no internet connection") that
  the dashboard shows. No notification is ever sent for it.
"""

from __future__ import annotations

import json
import logging
import os
import socket
import tempfile
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Iterable
from datetime import datetime, timezone
from pathlib import Path

log = logging.getLogger(__name__)

# Hosts the tool talks to anyway (public ATS APIs): a neutral, harmless way to ask "is the internet up?".
PROBE_HOSTS = ("boards-api.greenhouse.io", "api.lever.co", "api.ashbyhq.com")

# Messages that can only mean "this machine has no working network" (lower case).
OUTAGE_MARKERS = (
    "dns lookup failed",
    "err_internet_disconnected",
    "err_name_not_resolved",
    "err_network_changed",
    "err_network_access_denied",
    "err_address_unreachable",
    "network is unreachable",
    "no route to host",
    "nodename nor servname",
    "name or service not known",
    "temporary failure in name resolution",
    "internet connection appears to be offline",
    "getaddrinfo failed",
    "failed to resolve",
)
# The subset that is only DNS resolution: for ONE company with the network otherwise up it means a dead domain.
DNS_MARKERS = (
    "dns lookup failed",
    "err_name_not_resolved",
    "nodename nor servname",
    "name or service not known",
    "temporary failure in name resolution",
    "getaddrinfo failed",
    "failed to resolve",
)
DEAD_DOMAIN_NOTE = "its site does not resolve in DNS (dead domain?), while other sites were reachable"
# Connection-level failures that are only suspicious in bulk (one refused host is a company problem).
CONNECTION_MARKERS = OUTAGE_MARKERS + (
    "connection refused",
    "err_connection_refused",
    "err_connection_reset",
    "err_connection_closed",
    "err_connection_failed",
    "err_connection_timed_out",
)

# What counts towards the "the network is down" burst test: only errors that mean no route/DNS/refused. A reset,
# a closed connection or a connection TIMEOUT is how a slow or busy site behaves, so it never counts (A109).
HARD_CONNECTION_MARKERS = OUTAGE_MARKERS + ("connection refused", "err_connection_refused")

STATUS_FILE = "run_status.json"
SKIPPED_NOTE = "Last run skipped: no internet connection"


def is_outage_error(text: str | None) -> bool:
    t = (text or "").lower()
    return any(m in t for m in OUTAGE_MARKERS)


def is_dns_only_error(text: str | None) -> bool:
    t = (text or "").lower()
    return any(m in t for m in DNS_MARKERS)


def is_connection_error(text: str | None) -> bool:
    t = (text or "").lower()
    return any(m in t for m in CONNECTION_MARKERS)


def is_hard_connection_error(text: str | None) -> bool:
    t = (text or "").lower()
    return any(m in t for m in HARD_CONNECTION_MARKERS)


def outage_sql(column: str = "error") -> tuple[str, list[str]]:
    """(``col NOT LIKE ? AND ...``, params): SQL that keeps only rows whose error is not an outage message."""
    clause = " AND ".join(f"lower({column}) NOT LIKE ?" for _ in OUTAGE_MARKERS)
    return clause, [f"%{m}%" for m in OUTAGE_MARKERS]


# ----------------------------------------------------------------------------- connectivity


def probe_host(host: str, timeout: float = 8.0) -> bool:
    """DNS lookup then one HTTPS HEAD. Any HTTP answer (even 403/404) proves the network works."""
    try:
        socket.getaddrinfo(host, 443, proto=socket.IPPROTO_TCP)
    except OSError:
        return False
    req = urllib.request.Request(f"https://{host}/", method="HEAD", headers={"User-Agent": "job-applier-netcheck"})
    try:
        with urllib.request.urlopen(req, timeout=timeout):
            return True
    except urllib.error.HTTPError:
        return True
    except (urllib.error.URLError, OSError, TimeoutError, ValueError):
        return False


def check_connectivity(probe: Callable[[str], bool] = probe_host, hosts: Iterable[str] = PROBE_HOSTS) -> bool:
    """True when at least one of the neutral hosts answers."""
    for h in hosts:
        try:
            if probe(h):
                return True
        except Exception:  # noqa: BLE001 - a broken probe means "not proven online"
            continue
    return False


def wait_for_network(minutes: float, *, probe: Callable[[str], bool] = probe_host, hosts: Iterable[str] = PROBE_HOSTS,
                     sleep: Callable[[float], None] = time.sleep, interval: float = 60.0,
                     say: Callable[[str], None] = print) -> bool:
    """Check now; if offline retry every ``interval`` seconds for up to ``minutes``. True as soon as it is online."""
    hosts = tuple(hosts)
    if check_connectivity(probe, hosts):
        return True
    if minutes <= 0:
        return False
    tries = max(1, int(minutes * 60 // interval))
    say(f"No internet connection; waiting up to {minutes:g} minutes (checking every {int(interval)} s)")
    for i in range(tries):
        sleep(interval)
        if check_connectivity(probe, hosts):
            say(f"Internet connection is back after about {int((i + 1) * interval // 60)} minute(s)")
            return True
    return False


# ----------------------------------------------------------------------------- sleep detection

SLEEP_GAP_SECONDS = 60.0  # a wall-clock jump this much bigger than the monotonic one means the Mac slept


class SleepMeter:
    """Tells how long the machine slept. On macOS ``time.monotonic`` does not advance while the Mac sleeps but the
    wall clock does, so the gap between the two is the sleep. ``poll()`` returns the seconds slept since the last
    call (0 when none) and adds them to ``total``. Both clocks are injectable for tests. Thread-safe."""

    def __init__(self, *, wall: Callable[[], float] = time.time, mono: Callable[[], float] = time.monotonic,
                 threshold: float = SLEEP_GAP_SECONDS) -> None:
        import threading

        self._wall, self._mono, self.threshold = wall, mono, threshold
        self._lock = threading.Lock()
        self._w0, self._m0 = wall(), mono()
        self.total = 0.0

    def poll(self) -> float:
        with self._lock:
            w, m = self._wall(), self._mono()
            gap = (w - self._w0) - (m - self._m0)
            self._w0, self._m0 = w, m
            if gap > self.threshold:
                self.total += gap
                return gap
            return 0.0


# ----------------------------------------------------------------------------- run status note


def _now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def write_run_status(data_dir: Path | str, state: str, note: str = "", *, at: str | None = None) -> None:
    """Atomic, mode 0600; never raises. ``state`` is 'skipped', 'aborted' or 'ok'."""
    try:
        d = Path(data_dir)
        d.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=d, prefix=".run_status-", suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump({"state": state, "note": note, "at": at or _now()}, f)
            os.chmod(tmp, 0o600)
            os.replace(tmp, d / STATUS_FILE)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise
    except OSError as e:
        log.warning("could not write %s: %s", STATUS_FILE, type(e).__name__)


def read_run_status(data_dir: Path | str) -> dict:
    try:
        raw = json.loads((Path(data_dir) / STATUS_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return raw if isinstance(raw, dict) else {}
