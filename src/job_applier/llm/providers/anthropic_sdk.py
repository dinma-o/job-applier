"""Claude provider using the official Anthropic Python SDK.

SDK usage per Anthropic's Python SDK docs (Nov 2026): structured outputs via
``output_config.format``, server-side refusal fallbacks via the beta endpoint.
Verify after installing the SDK; it was not available when this was written.

The SDK is imported lazily inside ``__init__`` so importing any other module never
needs it. Install with: pip install anthropic

Deliberately NOT sent: temperature/top_p/top_k (current models reject them) and a
``thinking`` parameter (Opus 5.5 rejects disabling it); ``effort`` is the control.
"""

from __future__ import annotations

import logging
from typing import Any

from ... import config
from ...config import ProviderSettings
from ..base import LLMError, LLMRateLimited, LLMRefusal, LLMRequest, LLMResponse, LLMUnavailable

log = logging.getLogger(__name__)

BETAS = ["server-side-fallback-2026-07-01"]


class AnthropicProvider:
    name = "anthropic"
    is_local = False

    def __init__(self, settings: ProviderSettings, client: Any | None = None):
        self.model = settings.model or "claude-opus-5-5"
        self.effort = settings.effort
        self.api_key_env = settings.api_key_env or "ANTHROPIC_API_KEY"
        self._sdk: Any = None
        if client is not None:
            self._client = client
            return
        try:
            import anthropic  # pip install anthropic
        except ImportError:
            raise LLMUnavailable("The Claude provider needs the Anthropic SDK: pip install anthropic") from None
        self._sdk = anthropic
        key = config.secret(self.api_key_env)
        # Without an env key the SDK resolves ANTHROPIC_API_KEY / auth profiles itself.
        self._client = (
            anthropic.Anthropic(api_key=key, timeout=settings.timeout)
            if key
            else anthropic.Anthropic(timeout=settings.timeout)
        )

    def complete(self, req: LLMRequest) -> LLMResponse:
        output_config: dict[str, Any] = {}
        if self.effort:
            output_config["effort"] = self.effort
        if req.json_schema:
            output_config["format"] = {"type": "json_schema", "schema": req.json_schema}
        try:
            response = self._client.beta.messages.create(
                model=self.model,
                max_tokens=req.max_tokens,
                system=req.system,
                messages=[{"role": m.role, "content": m.content} for m in req.messages],
                output_config=output_config,
                betas=BETAS,
                fallbacks="default",
            )
        except Exception as e:
            raise self._map_error(e) from None
        return self._parse(response)

    def _parse(self, response: Any) -> LLMResponse:
        if response.stop_reason == "refusal":
            details = getattr(response, "stop_details", None)
            category = getattr(details, "category", None) if details else None
            raise LLMRefusal(f"claude declined the request (category: {category})")
        text = "".join(b.text for b in response.content if b.type == "text")
        return LLMResponse(
            text=text,
            model=self.model,
            input_tokens=response.usage.input_tokens,
            output_tokens=response.usage.output_tokens,
            stop_reason=response.stop_reason or "",
        )

    def _map_error(self, e: Exception) -> Exception:
        """Most specific first. Messages never include the SDK's text (may echo request data)."""
        a = self._sdk
        if a is None:  # injected client: classify by class name so tests need no SDK
            return self._map_by_name(e)
        if isinstance(e, a.RateLimitError):
            return LLMRateLimited("anthropic rate limited", _retry_after(e))
        if isinstance(e, (a.AuthenticationError, a.PermissionDeniedError)):
            return LLMUnavailable(f"authentication failed for anthropic; check the key in ${self.api_key_env}")
        if isinstance(e, a.NotFoundError):
            return LLMUnavailable(f"model not found: {self.model}")
        if isinstance(e, a.BadRequestError):
            return LLMError("anthropic rejected the request (HTTP 400)")
        if isinstance(e, a.APIStatusError):
            return LLMError(f"anthropic HTTP {e.status_code}")
        if isinstance(e, a.APIConnectionError):
            return LLMUnavailable("could not reach the Anthropic API; check your network")
        return e

    def _map_by_name(self, e: Exception) -> Exception:
        names = {c.__name__ for c in type(e).__mro__}
        if "RateLimitError" in names:
            return LLMRateLimited("anthropic rate limited", _retry_after(e))
        if names & {"AuthenticationError", "PermissionDeniedError"}:
            return LLMUnavailable(f"authentication failed for anthropic; check the key in ${self.api_key_env}")
        if "NotFoundError" in names:
            return LLMUnavailable(f"model not found: {self.model}")
        if "BadRequestError" in names:
            return LLMError("anthropic rejected the request (HTTP 400)")
        if "APIStatusError" in names:
            return LLMError(f"anthropic HTTP {getattr(e, 'status_code', '?')}")
        if "APIConnectionError" in names:
            return LLMUnavailable("could not reach the Anthropic API; check your network")
        return e


def _retry_after(e: Exception) -> float | None:
    raw = getattr(getattr(e, "response", None), "headers", {}).get("retry-after")
    return float(raw) if raw and str(raw).strip().isdigit() else None
