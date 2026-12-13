"""Helpers shared by the ATS fetchers: config validation and JSON fetching.

Everything an adapter puts into a URL comes from ``company.ats_config`` (user
data, possibly from a spreadsheet), so it is validated here before use. A bad
value raises ``FetchError`` instead of producing a request to an unexpected URL.
"""

from __future__ import annotations

import re
from typing import Any

from ..models import Company
from ..net import HttpClient, HttpError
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


def as_str(value: Any) -> str:
    """Coerce an untrusted JSON scalar to a stripped string ('' for None/containers)."""
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return str(value)
    return ""
