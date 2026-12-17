"""Build providers and ready-to-use LLMClients from settings.

Holds the privacy gate: a provider whose data leaves this machine is refused
unless ``[llm] allow_cloud_providers = true``. Cache and rate limiter are shared
per data directory so every task counts against the same daily budget.
"""

from __future__ import annotations

import logging
from pathlib import Path

from ..config import ProviderSettings, Settings
from .base import LLMProvider, LLMUnavailable
from .cache import LLMCache
from .client import LLMClient
from .ratelimit import RateLimiter

log = logging.getLogger(__name__)

PROVIDER_NAMES = ("fake", "ollama", "openai_compat", "gemini", "anthropic")

_shared: dict[tuple, tuple[LLMCache, RateLimiter]] = {}


def reset_shared_state() -> None:
    """Forget memoized cache/limiter objects (tests)."""
    _shared.clear()


def build_provider(settings: Settings, name: str) -> LLMProvider:
    if name not in PROVIDER_NAMES:
        raise LLMUnavailable(f"Unknown LLM provider {name!r}. Valid names: {', '.join(PROVIDER_NAMES)}.")
    ps = settings.llm.providers.get(name)
    if name == "fake":
        from .providers.fake import FakeProvider

        return FakeProvider(ps)
    if ps is None or not ps.model or ps.model.startswith("REPLACE"):
        raise LLMUnavailable(f"set [llm.{name}] model in config/settings.toml")
    return _construct(name, ps)


def _construct(name: str, ps: ProviderSettings) -> LLMProvider:
    # Imports are local so the Anthropic provider module is only loaded on demand.
    if name == "ollama":
        from .providers.ollama import OllamaProvider

        return OllamaProvider(ps)
    if name == "openai_compat":
        from .providers.openai_compat import OpenAICompatProvider

        return OpenAICompatProvider(ps)
    if name == "gemini":
        from .providers.gemini import GeminiProvider

        return GeminiProvider(ps)
    from .providers.anthropic_sdk import AnthropicProvider

    return AnthropicProvider(ps)


def provider_name_for(settings: Settings, task: str) -> str:
    """Longest-prefix match on '.' boundaries ("packet.bullets" matches "packet")."""
    best: str | None = None
    for prefix in settings.llm.task_providers:
        if task == prefix or task.startswith(prefix + "."):
            if best is None or len(prefix) > len(best):
                best = prefix
    return settings.llm.task_providers[best] if best is not None else settings.llm.provider


def build_llm(settings: Settings, task: str, *, override_provider: str | None = None) -> LLMClient:
    name = override_provider or provider_name_for(settings, task)
    provider = build_provider(settings, name)
    if not provider.is_local and not settings.llm.allow_cloud_providers:
        raise LLMUnavailable(
            f"Provider '{name}' sends your resume to a cloud service. "
            "Set [llm] allow_cloud_providers = true in config/settings.toml to allow it."
        )
    cache, limiter = _shared_state(settings, local=provider.is_local)
    return LLMClient(
        provider, cache, limiter, settings.data_dir / "llm_usage.jsonl",
        max_retry_seconds=settings.llm.max_retry_seconds,
    )


# Local models (fake, Ollama, LM Studio on localhost) have no provider quota and
# cost nothing, so the [llm.limits] caps, which exist for cloud free tiers, must
# not throttle them. They get an unthrottled limiter with its own counter file.
LOCAL_DAILY_CAP = 1_000_000


def _shared_state(settings: Settings, *, local: bool) -> tuple[LLMCache, RateLimiter]:
    data_dir = Path(settings.data_dir).resolve()
    if local:
        rpm, rpd, budget_file = 0, LOCAL_DAILY_CAP, "llm_budget_local.json"
    else:
        rpm, rpd, budget_file = settings.llm.requests_per_minute, settings.llm.requests_per_day, "llm_budget.json"
    key = (str(data_dir), rpm, rpd, budget_file)
    if key not in _shared:
        _shared[key] = (
            _shared_cache(data_dir),
            RateLimiter(rpm, rpd, data_dir / budget_file),
        )
    return _shared[key]


def _shared_cache(data_dir: Path) -> LLMCache:
    """One cache object per data dir, shared by local and cloud clients."""
    for (dir_key, *_), (cache, _limiter) in _shared.items():
        if dir_key == str(data_dir):
            return cache
    return LLMCache(data_dir / "llm_cache.sqlite")
