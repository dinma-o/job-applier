"""Shared HTTP helpers for the REST providers (error mapping, local-host check).

Kept in one place so every provider maps failures identically and none of them
can leak a key or a response body into an exception message.
"""

from __future__ import annotations

import logging
import urllib.parse
from typing import Any

from ... import net
from ..base import LLMError, LLMRateLimited, LLMUnavailable

log = logging.getLogger(__name__)

LOCAL_HOSTS = {"localhost", "127.0.0.1", "::1"}
MAX_ERROR_MESSAGE = 200


def is_local_url(url: str) -> bool:
    return (urllib.parse.urlsplit(url).hostname or "") in LOCAL_HOSTS


def default_http(timeout: float, base_url: str) -> net.HttpClient:
    """Private addresses are allowed only for localhost base URLs."""
    return net.HttpClient(timeout=timeout, retries=0, allow_private=is_local_url(base_url))


def post_json(
    http: Any,
    url: str,
    payload: Any,
    headers: dict[str, str],
    *,
    provider: str,
    unreachable_hint: str,
) -> net.HttpResponse:
    try:
        return http.post_json(url, payload, headers=headers)
    except net.HttpError:
        # Do not include the exception text: it may contain the URL.
        raise LLMUnavailable(unreachable_hint) from None


def _error_message(resp: net.HttpResponse, key: str | None) -> str:
    """The provider's own error *message field*, truncated, never echoing the key."""
    try:
        data = resp.json()
        err = data.get("error") if isinstance(data, dict) else None
        msg = err.get("message") if isinstance(err, dict) else err
    except (ValueError, AttributeError):
        return ""
    if not isinstance(msg, str):
        return ""
    if key and key in msg:
        return ""
    return msg[:MAX_ERROR_MESSAGE]


def check_status(
    resp: net.HttpResponse, *, provider: str, model: str, env_name: str = "", key: str | None = None
) -> None:
    """Raise the right LLMError for a non-2xx response."""
    if resp.ok:
        return
    status = resp.status
    if status == 429:
        retry_after: float | None = None
        raw = resp.headers.get("retry-after", "")
        if raw.strip().isdigit():
            retry_after = float(raw.strip())
        raise LLMRateLimited(f"{provider} rate limited (HTTP 429)", retry_after)
    if status in (500, 502, 503, 504):
        # Transient server-side trouble ("high demand"): let the client back off and retry.
        raise LLMRateLimited(f"{provider} temporarily unavailable (HTTP {status})", 5.0)
    if status in (401, 403):
        where = f" in ${env_name}" if env_name else ""
        raise LLMUnavailable(f"authentication failed for {provider}; check the key{where}")
    if status == 404:
        raise LLMUnavailable(f"model or endpoint not found: {model}")
    detail = _error_message(resp, key)
    raise LLMError(f"{provider} HTTP {status}" + (f": {detail}" if detail else ""))
