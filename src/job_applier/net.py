"""The only module allowed to make HTTP requests (stdlib urllib, no installs).

Safety rules enforced here so no other module has to remember them:

* Only http/https URLs. file://, ftp:// etc. are rejected.
* Private, loopback and link-local addresses are rejected unless the client was
  built with ``allow_private=True`` (only local LLM providers such as Ollama do
  that). Every redirect hop is re-checked, so a public page cannot bounce us to
  localhost.
* Response bodies are capped (``max_bytes``) so a huge or hostile page cannot
  exhaust memory.
* A minimum delay between requests to the same host keeps us polite.
* A generic User-Agent; never send personal details in headers.
"""

from __future__ import annotations

import ipaddress
import json
import logging
import socket
import ssl
import threading
import time
import email.utils
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from typing import Any

log = logging.getLogger(__name__)

USER_AGENT = "job-applier/0.1 (personal job search tool)"
DEFAULT_MAX_BYTES = 20 * 1024 * 1024  # Lever boards can be ~6 MB
RETRY_STATUSES = {429, 500, 502, 503, 504}


class HttpError(Exception):
    """Network failure, blocked URL, or body too large."""


class BlockedUrlError(HttpError):
    pass


@dataclass
class HttpResponse:
    status: int
    url: str  # final URL after redirects
    headers: dict[str, str]
    body: bytes = field(repr=False)

    @property
    def ok(self) -> bool:
        return 200 <= self.status < 300

    def text(self) -> str:
        charset = "utf-8"
        ctype = self.headers.get("content-type", "")
        if "charset=" in ctype:
            charset = ctype.split("charset=")[-1].split(";")[0].strip() or "utf-8"
        return self.body.decode(charset, errors="replace")

    def json(self) -> Any:
        return json.loads(self.body)

    def raise_for_status(self) -> HttpResponse:
        if not self.ok:
            raise HttpError(f"HTTP {self.status} for {self.url}")
        return self


def clean_url(url: str) -> str:
    """Make a scraped link requestable: drop control characters and percent-encode spaces.

    Real pages contain hrefs like ``/careers/our-people/bio/jaqueline san jose/``; urllib rejects those
    outright, which used to fail a whole company over one stray link."""
    url = "".join(ch for ch in url.strip() if ch >= " " and ch != "\x7f")
    return url.replace(" ", "%20")


def check_url(url: str, *, allow_private: bool = False) -> None:
    """Raise BlockedUrlError unless ``url`` is safe to request."""
    parts = urllib.parse.urlsplit(url)
    if parts.scheme not in ("http", "https"):
        raise BlockedUrlError(f"scheme not allowed: {parts.scheme!r} in {url!r}")
    host = parts.hostname
    if not host:
        raise BlockedUrlError(f"no host in {url!r}")
    if allow_private:
        return
    try:
        infos = socket.getaddrinfo(host, parts.port or 443, proto=socket.IPPROTO_TCP)
    except socket.gaierror as e:
        raise HttpError(f"DNS lookup failed for {host}: {e}") from e
    for info in infos:
        ip = ipaddress.ip_address(info[4][0])
        if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved or ip.is_multicast:
            raise BlockedUrlError(f"{host} resolves to non-public address {ip}")


class _SafeRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Re-validate every redirect target with the same rules as the first URL."""

    def __init__(self, allow_private: bool):
        super().__init__()
        self.allow_private = allow_private

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        check_url(newurl, allow_private=self.allow_private)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


class HttpClient:
    def __init__(
        self,
        *,
        timeout: float = 20.0,
        retries: int = 2,
        backoff: float = 1.5,
        min_interval_per_host: float = 0.5,
        max_bytes: int = DEFAULT_MAX_BYTES,
        allow_private: bool = False,
        user_agent: str = USER_AGENT,
        retry_statuses: frozenset[int] | set[int] = frozenset(RETRY_STATUSES),
    ):
        self.retry_statuses = set(retry_statuses)
        self.timeout = timeout
        self.retries = retries
        self.backoff = backoff
        self.min_interval = min_interval_per_host
        self.max_bytes = max_bytes
        self.allow_private = allow_private
        self.user_agent = user_agent
        self._last_request: dict[str, float] = {}  # host -> when its latest request is (or was) allowed to start
        self._throttle_lock = threading.Lock()
        self._opener = urllib.request.build_opener(
            _SafeRedirectHandler(allow_private),
            urllib.request.HTTPSHandler(context=ssl.create_default_context()),
        )

    # -- public API ------------------------------------------------------------

    def without_429_retry(self) -> "HttpClient":
        """A view of this client that hands HTTP 429 straight back to the caller (which paces itself).

        Shares the per-host throttle state, so politeness spacing still applies across both views."""
        import copy
        view = copy.copy(self)
        view.retry_statuses = self.retry_statuses - {429}
        return view

    def get(
        self,
        url: str,
        *,
        params: dict[str, str] | None = None,
        headers: dict[str, str] | None = None,
        max_bytes: int | None = None,
    ) -> HttpResponse:
        if params:
            sep = "&" if urllib.parse.urlsplit(url).query else "?"
            url = f"{url}{sep}{urllib.parse.urlencode(params)}"
        return self._request("GET", url, None, headers or {}, max_bytes)

    def post_json(
        self,
        url: str,
        payload: Any,
        *,
        headers: dict[str, str] | None = None,
        max_bytes: int | None = None,
    ) -> HttpResponse:
        body = json.dumps(payload).encode()
        hdrs = {"Content-Type": "application/json", "Accept": "application/json", **(headers or {})}
        return self._request("POST", url, body, hdrs, max_bytes)

    # -- internals -------------------------------------------------------------

    def _request(
        self, method: str, url: str, body: bytes | None, headers: dict[str, str], max_bytes: int | None
    ) -> HttpResponse:
        url = clean_url(url)
        check_url(url, allow_private=self.allow_private)
        limit = max_bytes or self.max_bytes
        hdrs = {"User-Agent": self.user_agent, **headers}
        attempt = 0
        while True:
            self._throttle(url)
            req = urllib.request.Request(url, data=body, headers=hdrs, method=method)
            try:
                with self._opener.open(req, timeout=self.timeout) as resp:
                    return HttpResponse(
                        status=resp.status,
                        url=resp.geturl(),
                        headers=_header_dict(resp.headers),
                        body=_read_capped(resp, limit, url),
                    )
            except urllib.error.HTTPError as e:
                # 4xx/5xx still carry a useful response; retry only the transient ones.
                if e.code in self.retry_statuses and attempt < self.retries:
                    attempt += 1
                    self._sleep_before_retry(attempt, e.headers.get("Retry-After"))
                    continue
                return HttpResponse(
                    status=e.code,
                    url=e.geturl() or url,
                    headers=_header_dict(e.headers),
                    body=_read_capped(e, limit, url) if e.fp else b"",
                )
            except (urllib.error.URLError, TimeoutError, ConnectionError) as e:
                if isinstance(getattr(e, "reason", None), BlockedUrlError):
                    raise e.reason  # redirect to a blocked address
                if attempt < self.retries:
                    attempt += 1
                    self._sleep_before_retry(attempt, None)
                    continue
                raise HttpError(f"{method} {url} failed: {e}") from e

    def _throttle(self, url: str) -> None:
        """Space requests to one host at least ``min_interval`` apart, even across threads.

        Each caller reserves the next free slot under a lock, then sleeps outside it, so simultaneous
        callers queue up one interval apart instead of all firing together."""
        host = urllib.parse.urlsplit(url).hostname or ""
        with self._throttle_lock:
            now = time.monotonic()
            last = self._last_request.get(host)
            slot = now if last is None else max(now, last + self.min_interval)
            self._last_request[host] = slot
        wait = slot - now
        if wait > 0:
            time.sleep(wait)

    def _sleep_before_retry(self, attempt: int, retry_after: str | None) -> None:
        delay = self.backoff**attempt
        asked = _retry_after_seconds(retry_after)
        if asked is not None:
            delay = max(delay, min(asked, 60.0))
        log.debug("retrying in %.1fs (attempt %d)", delay, attempt)
        time.sleep(delay)


def _header_dict(msg) -> dict[str, str]:
    """Lower-cased header dict; repeated Set-Cookie headers are kept, joined by newlines (the rest: last wins)."""
    out: dict[str, str] = {}
    for k, v in (msg.items() if msg is not None else []):
        k = k.lower()
        out[k] = f"{out[k]}\n{v}" if k == "set-cookie" and k in out else v
    return out


def _retry_after_seconds(value: str | None) -> float | None:
    """``Retry-After`` is either a number of seconds or an HTTP date."""
    if not value:
        return None
    value = value.strip()
    if value.isdigit():
        return float(value)
    try:
        when = email.utils.parsedate_to_datetime(value)
    except (TypeError, ValueError):
        return None
    if when.tzinfo is None:
        return None
    return max(0.0, when.timestamp() - time.time())


parse_retry_after = _retry_after_seconds  # public name: seconds from a Retry-After header, or None


def _read_capped(resp: Any, limit: int, url: str) -> bytes:
    data = resp.read(limit + 1)
    if len(data) > limit:
        raise HttpError(f"response from {url} exceeds {limit} bytes")
    return data
