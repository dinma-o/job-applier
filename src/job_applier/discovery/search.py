"""Optional web-search fallback for finding a company's careers page.

Search is only used when a careers link is dead and free probing (ATS slug
guesses, /careers paths) found nothing. The default provider is ``NoSearch``;
Brave is used only when ``settings.search.provider == "brave"`` and a key exists.
The API key is read via ``config.secret`` and only ever sent as a request header,
never logged or placed in exceptions.
"""

from __future__ import annotations

import logging
from typing import Protocol

from ..config import Settings, secret
from ..net import HttpClient, HttpError

log = logging.getLogger(__name__)

BRAVE_ENDPOINT = "https://api.search.brave.com/res/v1/web/search"


class SearchProvider(Protocol):
    name: str

    def search(self, query: str, *, limit: int = 5) -> list[str]:
        """Return result URLs, best first. Never raises for network problems."""
        ...


class NoSearch:
    name = "none"

    def search(self, query: str, *, limit: int = 5) -> list[str]:
        return []


class BraveSearch:
    """Brave Search API client.

    The endpoint, the ``X-Subscription-Token`` header and the ``web.results[].url``
    response shape come from Brave's public documentation and have NOT been
    exercised here (no key); re-verify them before relying on this provider.
    """

    name = "brave"

    def __init__(self, api_key: str, http: HttpClient):
        self._api_key = api_key
        self._http = http

    def __repr__(self) -> str:  # keep the key out of any log of this object
        return "BraveSearch()"

    def search(self, query: str, *, limit: int = 5) -> list[str]:
        count = max(1, min(int(limit), 20))
        try:
            resp = self._http.get(
                BRAVE_ENDPOINT,
                params={"q": query, "count": str(count)},
                headers={"X-Subscription-Token": self._api_key, "Accept": "application/json"},
            )
            if not resp.ok:
                log.warning("Brave search returned HTTP %s", resp.status)
                return []
            data = resp.json()
        except (HttpError, ValueError) as e:
            log.warning("Brave search failed: %s", type(e).__name__)
            return []
        results = data.get("web", {}).get("results", []) if isinstance(data, dict) else []
        urls = [r["url"] for r in results if isinstance(r, dict) and isinstance(r.get("url"), str)]
        return urls[:count]


def build_search(settings: Settings, http: HttpClient) -> SearchProvider:
    provider = settings.search.provider.strip().lower()
    if provider == "brave":
        key = secret(settings.search.api_key_env)
        if not key:
            log.warning(
                "search.provider is 'brave' but env var %s is not set; web search disabled",
                settings.search.api_key_env,
            )
            return NoSearch()
        return BraveSearch(key, http)
    if provider not in ("", "none"):
        log.warning("unknown search provider %r; web search disabled", provider)
    return NoSearch()
