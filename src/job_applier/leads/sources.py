"""Fetch one public raw Markdown/JSON URL. One request per source, an allowlisted host, a size cap, no personal data."""

from __future__ import annotations

import logging
from typing import Callable
from urllib.parse import urlsplit

log = logging.getLogger(__name__)

ALLOWED_HOSTS = frozenset({"raw.githubusercontent.com", "api.github.com"})
MAX_BYTES = 2 * 1024 * 1024
USER_AGENT = "job-applier/0.1 (personal job search tool)"  # generic: no name, no email


def source_allowed(url: str) -> bool:
    """https, an allowlisted host, no user name, no odd port."""
    try:
        p = urlsplit((url or "").strip())
        return (p.scheme == "https" and (p.hostname or "").lower() in ALLOWED_HOSTS
                and not p.username and p.port in (None, 443))
    except ValueError:
        return False


def source_label(url: str) -> str:
    """A short public label such as 'Owner/repo' (the first two path parts); never anything private."""
    try:
        parts = [x for x in urlsplit(url).path.split("/") if x]
    except ValueError:
        return ""
    if urlsplit(url).hostname == "api.github.com" and parts[:1] == ["repos"]:
        parts = parts[1:]
    return "/".join(parts[:2])[:80]


def default_fetch(url: str) -> str:
    """The real GET: a GET only, no cookies, no headers beyond the generic User-Agent, 2 MB cap, no retries."""
    from ..net import HttpClient

    client = HttpClient(timeout=20.0, retries=0, max_bytes=MAX_BYTES, user_agent=USER_AGENT)
    return client.get(url).raise_for_status().text()


def fetch_source(url: str, *, fetch: Callable[[str], str] | None = None) -> str | None:
    """The text of one allowed source, or None (not allowed, failed or too big). One request, never retried."""
    if not source_allowed(url):
        log.warning("leads: a source was skipped (host not allowed)")
        return None
    try:
        text = (fetch or default_fetch)(url)
    except Exception as e:  # noqa: BLE001 - a dead repo is a quiet log line, never an error for the owner
        log.warning("leads: a source could not be read (%s)", type(e).__name__)
        return None
    if not isinstance(text, str) or len(text.encode("utf-8", "ignore")) > MAX_BYTES:
        log.warning("leads: a source was skipped (empty or over %d bytes)", MAX_BYTES)
        return None
    return text
