"""A minimal web-grounded search: "what is this company's official careers page?"

``LLMClient`` has no tool support, so this is a small separate call to Gemini with Google Search grounding
(``tools: [{"google_search": {}}]``). It sits behind the same local request budget (``RateLimiter``) as every other
model call, retries 429/5xx only within ``max_retry_seconds``, and sends NOTHING but the fixed question below with
the company name filled in. No profile, resume, email or job text ever reaches it.
"""

from __future__ import annotations

import logging
import re
import time
from collections.abc import Callable
from typing import Any

from .. import config
from .base import LLMBadOutput, LLMRateLimited, LLMUnavailable
from .providers import _http
from .ratelimit import RateLimiter

log = logging.getLogger(__name__)

SYSTEM = "Answer with the official careers page URL only, one URL per line. No other text."
QUERY = "Official careers page URL for the company {name} (company domain or its ATS host, not job aggregators)"
_URL = re.compile(r"https?://[^\s<>\"')\],]+")
_DOMAIN = re.compile(r"^(?:[a-z0-9-]+\.)+[a-z]{2,}$", re.I)


def build_query(company_name: str) -> str:
    """The only text that is ever sent, besides the fixed system line."""
    return QUERY.format(name=" ".join(company_name.split())[:120])


class GroundedSearch:
    def __init__(self, provider_settings, limiter: RateLimiter, *, http: Any | None = None,
                 max_retry_seconds: float = 60.0, sleep: Callable[[float], None] = time.sleep,
                 clock: Callable[[], float] = time.monotonic) -> None:
        self.model = provider_settings.model
        self.base_url = (provider_settings.base_url or "https://generativelanguage.googleapis.com/v1beta").rstrip("/")
        self.api_key_env = provider_settings.api_key_env or "GEMINI_API_KEY"
        self._http = http or _http.default_http(provider_settings.timeout, self.base_url)
        self.limiter, self.max_retry_seconds = limiter, max_retry_seconds
        self._sleep, self._clock = sleep, clock

    def __call__(self, company_name: str) -> list[dict]:
        key = config.secret(self.api_key_env)
        if not key:
            raise LLMUnavailable(f"set ${self.api_key_env}")
        payload = {
            "systemInstruction": {"parts": [{"text": SYSTEM}]},
            "contents": [{"role": "user", "parts": [{"text": build_query(company_name)}]}],
            "tools": [{"google_search": {}}],
            "generationConfig": {"maxOutputTokens": 512},
        }
        started, attempt = self._clock(), 0
        while True:
            self.limiter.acquire()  # every real call spends budget; raises LLMBudgetExceeded when the day is used up
            try:
                resp = _http.post_json(self._http, f"{self.base_url}/models/{self.model}:generateContent", payload,
                                       {"x-goog-api-key": key}, provider="gemini",
                                       unreachable_hint="Gemini API not reachable; check your network connection.")
                _http.check_status(resp, provider="gemini", model=self.model, env_name=self.api_key_env, key=key)
                return self.parse(resp.json())
            except LLMRateLimited as e:
                attempt += 1
                delay = min((e.retry_after or 10) * attempt, 60)
                if attempt > 4 or (self._clock() - started) + delay > self.max_retry_seconds:
                    raise
                self._sleep(delay)
            except ValueError as e:
                raise LLMBadOutput("grounded search: reply was not JSON") from e

    @staticmethod
    def parse(data: Any) -> list[dict]:
        """[{url, title}] from the model's text and the grounding sources. Duplicates dropped, order kept."""
        cand = ((data or {}).get("candidates") or [{}])[0] if isinstance(data, dict) else {}
        parts = (cand.get("content") or {}).get("parts") or []
        text = "".join(p.get("text", "") for p in parts if isinstance(p, dict))
        out: list[dict] = []
        seen: set[str] = set()

        def add(url: str, title: str) -> None:
            url = url.rstrip(".;")
            if url and url not in seen:
                seen.add(url)
                out.append({"url": url, "title": title})

        for m in _URL.finditer(text):
            add(m.group(0), "")
        chunks = (cand.get("groundingMetadata") or {}).get("groundingChunks") or []
        for ch in chunks:
            web = ch.get("web") if isinstance(ch, dict) else None
            title = str((web or {}).get("title", "")).strip()
            if _DOMAIN.match(title):  # grounding links are redirects; the title is the site's domain
                add(f"https://{title.lower()}", title)
        return out


def make_search(settings) -> Callable[[str], list[dict]] | None:
    """The real search, or None when the configured provider is not Gemini or cloud models are not allowed."""
    from .factory import _shared_state, provider_name_for

    if provider_name_for(settings, "boards.search") != "gemini" or not settings.llm.allow_cloud_providers:
        return None
    ps = settings.llm.providers.get("gemini")
    if ps is None or not ps.model:
        return None
    _cache, limiter = _shared_state(settings, local=False)
    return GroundedSearch(ps, limiter, max_retry_seconds=settings.boards.max_retry_seconds)
