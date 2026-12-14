"""Provider-neutral LLM contracts.

Swapping models means changing ``[llm] provider`` in config/settings.toml. Every
provider implements ``LLMProvider.complete``; nothing outside ``llm/`` knows which
one is in use.

Two layers:

* ``LLMProvider``   - one HTTP call to one backend (Ollama, Gemini, Claude ...).
* ``JsonLLM``       - what the rest of the app uses: caching, rate limiting,
                      JSON validation and repair, usage logging
                      (implemented by ``llm.client.LLMClient``).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Literal, Protocol, TypeVar

T = TypeVar("T")


# --------------------------------------------------------------------------- types


@dataclass
class LLMMessage:
    role: Literal["user", "assistant"]
    content: str


@dataclass
class LLMRequest:
    system: str
    messages: list[LLMMessage]
    # When set, the provider should constrain output to this JSON schema (or at
    # least to JSON) using whatever native feature it has.
    json_schema: dict[str, Any] | None = None
    max_tokens: int = 4096


@dataclass
class LLMResponse:
    text: str
    model: str
    input_tokens: int | None = None
    output_tokens: int | None = None
    stop_reason: str = ""
    meta: dict[str, Any] = field(default_factory=dict)


# -------------------------------------------------------------------------- errors


class LLMError(Exception):
    """Base class. Message must never include API keys or full prompts."""


class LLMUnavailable(LLMError):
    """Backend not reachable or not configured (missing key, server down, SDK not installed)."""


class LLMRateLimited(LLMError):
    def __init__(self, message: str, retry_after: float | None = None):
        super().__init__(message)
        self.retry_after = retry_after


class LLMRefusal(LLMError):
    """The model declined to answer (e.g. Claude stop_reason == "refusal")."""


class LLMBadOutput(LLMError):
    """Output could not be parsed/validated even after a repair attempt."""


class LLMBudgetExceeded(LLMError):
    """Local daily request budget used up. Resume tomorrow."""


# ----------------------------------------------------------------------- protocols


class LLMProvider(Protocol):
    name: str  # "ollama", "gemini", "anthropic", "openai_compat", "fake"
    model: str
    is_local: bool  # False means data (incl. the resume) leaves this machine

    def complete(self, req: LLMRequest) -> LLMResponse: ...


class JsonLLM(Protocol):
    """High-level interface used by scoring, packet and apply modules."""

    @property
    def model_label(self) -> str:
        """e.g. "ollama:llama3.2", recorded with every result."""
        ...

    def call_json(
        self,
        *,
        task: str,  # short name for logs and cache: "score", "packet.bullets" ...
        prompt_version: str,  # bump when the prompt changes -> invalidates cache
        system: str,
        user: str,
        result_type: type[T],  # LLM-safe dataclass (see models.py header)
        cache_parts: list[str],  # extra cache-key parts, e.g. [job_id, profile_hash]
        max_tokens: int = 4096,
        max_repairs: int | None = None,  # repair rounds after invalid JSON; None = the client's default
    ) -> T: ...

    def call_text(
        self,
        *,
        task: str,
        prompt_version: str,
        system: str,
        user: str,
        cache_parts: list[str],
        max_tokens: int = 2048,
    ) -> str: ...
