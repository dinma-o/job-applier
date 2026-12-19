"""Helpers shared by the ATS fetchers: config validation and JSON fetching.

Everything an adapter puts into a URL comes from ``company.ats_config`` (user
data, possibly from a spreadsheet), so it is validated here before use. A bad
value raises ``FetchError`` instead of producing a request to an unexpected URL.
"""

from __future__ import annotations

import contextlib
import random
import re
import threading
import time
from typing import Any, Callable

from ..models import Company
from ..net import HttpClient, HttpError, parse_retry_after
from .base import FetchError

# Board tokens, Workday tenants and sites: letters, digits, dot, underscore, hyphen.
TOKEN_RE = re.compile(r"^[A-Za-z0-9._-]{1,100}$")


def config_value(company: Company, key: str) -> str:
    """Return ``ats_config[key]`` if it is a safe URL path segment, else FetchError."""
    value = company.ats_config.get(key)
    if not isinstance(value, str) or not TOKEN_RE.fullmatch(value) or value in (".", ".."):
        raise FetchError(f"{company.company_id}: missing or invalid ats_config[{key!r}]")
    return value


def get_json(http: HttpClient, url: str, *, what: str, headers: dict[str, str] | None = None) -> Any:
    """GET ``url`` and parse JSON; any network, status or parse failure -> FetchError."""
    try:
        resp = http.get(url, headers=headers)
        resp.raise_for_status()
        return resp.json()
    except HttpError as e:
        raise FetchError(f"{what}: {e}") from e
    except ValueError as e:  # JSONDecodeError and UnicodeDecodeError
        raise FetchError(f"{what}: response is not valid JSON ({e})") from e


_ISO_DATE_RE = re.compile(r"^\s*(\d{4}-\d{2}-\d{2})")


def iso_date(value: Any) -> str:
    """The YYYY-MM-DD at the start of a date/time string, else '' (an application deadline is never guessed)."""
    m = _ISO_DATE_RE.match(value) if isinstance(value, str) else None
    return m.group(1) if m else ""


def as_str(value: Any) -> str:
    """Coerce an untrusted JSON scalar to a stripped string ('' for None/containers)."""
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return str(value)
    return ""


class RateLimitedError(FetchError):
    """HTTP 429 that survived the backoff. The message always contains ``HTTP 429``."""


class _Key:
    __slots__ = ("delay", "next_at", "limited", "serial", "fails", "tripped_until")

    def __init__(self) -> None:
        self.delay = 0.0  # spacing enforced between requests on this key
        self.next_at = 0.0  # earliest start time of the next request
        self.limited = False  # saw a 429 and has not fully recovered
        self.serial = threading.Lock()
        self.fails = 0  # rate-limited requests that exhausted their retries, in a row
        self.tripped_until = 0.0


class HostPacer:
    """Adaptive pacing for hosts that answer bursts with HTTP 429 (Workday).

    State is kept per host (``wd3.myworkdayjobs.com``) and per host+tenant. A 429 widens the spacing
    (``base`` -> x2 per hit, +0..25% jitter, capped at ``cap``) and pushes the next start out by it, or by
    ``Retry-After`` (capped at ``retry_after_cap``) when given. Each success narrows it by x0.7 until it
    drops under ``floor`` and the host counts as recovered. While a host is limited, requests to it run one
    at a time. ``sleep``, ``clock`` and ``rng`` are injectable so tests are deterministic and instant."""

    def __init__(self, *, sleep: Callable[[float], None] = time.sleep, clock: Callable[[], float] = time.monotonic,
                 rng: Callable[[], float] = random.random, base: float = 2.0, cap: float = 60.0,
                 retry_after_cap: float = 120.0, narrow: float = 0.7, floor: float = 0.25,
                 trip_after: int = 4, trip_cooldown: float = 120.0) -> None:
        self.sleep, self.clock, self.rng = sleep, clock, rng
        self.base, self.cap, self.retry_after_cap = base, cap, retry_after_cap
        self.narrow, self.floor = narrow, floor
        self.trip_after, self.trip_cooldown = trip_after, trip_cooldown
        self._lock = threading.Lock()
        self._keys: dict[str, _Key] = {}

    def _key(self, name: str) -> _Key:
        with self._lock:
            return self._keys.setdefault(name, _Key())

    def _both(self, host: str, tenant: str) -> tuple[_Key, _Key]:
        return self._key(host), self._key(f"{host}/{tenant}")

    def delay_for(self, host: str, tenant: str = "") -> float:
        h, t = self._both(host, tenant)
        return max(h.delay, t.delay)

    def is_limited(self, host: str) -> bool:
        return self._key(host).limited

    def is_tripped(self, host: str) -> bool:
        """True while a host keeps refusing even after backoff: skip optional requests until it cools."""
        return self.clock() < self._key(host).tripped_until

    @contextlib.contextmanager
    def slot(self, host: str, tenant: str = ""):
        h, t = self._both(host, tenant)
        serial = h.limited or t.limited
        if serial:
            h.serial.acquire()  # one in-flight request per rate-limited host
        try:
            with self._lock:
                now = self.clock()
                start = max(now, h.next_at, t.next_at)
                h.next_at, t.next_at = start + h.delay, start + t.delay
            if start > now:
                self.sleep(start - now)
            yield
        finally:
            if serial:
                h.serial.release()

    def rate_limited(self, host: str, tenant: str, retry_after: float | None) -> float:
        """Record a 429; returns how long the next request will have to wait."""
        h, t = self._both(host, tenant)
        with self._lock:
            now = self.clock()
            for k in (h, t):
                k.delay = min(self.cap, max(self.base, k.delay * 2) * (1 + 0.25 * self.rng()))
                k.limited = True
                k.next_at = max(k.next_at, now + k.delay)
                if retry_after is not None:
                    k.next_at = max(k.next_at, now + min(max(retry_after, 0.0), self.retry_after_cap))
            return max(h.next_at, t.next_at) - now

    def succeeded(self, host: str, tenant: str) -> None:
        with self._lock:
            for k in self._both_unlocked(host, tenant):
                k.delay *= self.narrow
                if k.delay < self.floor:
                    k.delay, k.limited = 0.0, False
            self._keys[host].fails = 0

    def _both_unlocked(self, host: str, tenant: str) -> list[_Key]:
        return [self._keys.setdefault(host, _Key()), self._keys.setdefault(f"{host}/{tenant}", _Key())]

    def gave_up(self, host: str) -> None:
        with self._lock:
            k = self._keys.setdefault(host, _Key())
            k.fails += 1
            if k.fails >= self.trip_after:
                k.tripped_until = self.clock() + self.trip_cooldown
                k.fails = 0

    def request(self, host: str, tenant: str, send: Callable[[], Any], *, retries: int, budget: float):
        """Run ``send()`` (returns a response with .status/.headers) through the pacer.

        A 429 is retried up to ``retries`` times, but never when the next wait would push the total past
        ``budget`` seconds. The last response is returned either way; HttpError from ``send`` propagates."""
        start = self.clock()
        attempt = 0
        while True:
            with self.slot(host, tenant):
                resp = send()
            if resp.status != 429:
                if resp.status < 500:
                    self.succeeded(host, tenant)
                return resp
            wait = self.rate_limited(host, tenant, parse_retry_after((resp.headers or {}).get("retry-after")))
            if attempt >= retries or (self.clock() - start) + wait > budget:
                self.gave_up(host)
                return resp
            attempt += 1
