"""Google Gemini provider (REST generateContent).

Request shape follows Google's public REST docs; re-verify against current docs
before relying on it. The API key goes in the ``x-goog-api-key`` header, never the
query string, so it cannot land in URLs or logs.
"""

from __future__ import annotations

import logging
from typing import Any

from ... import config
from ...config import ProviderSettings
from ..base import LLMRefusal, LLMRequest, LLMResponse, LLMUnavailable
from . import _http

log = logging.getLogger(__name__)


class GeminiProvider:
    name = "gemini"
    is_local = False

    def __init__(self, settings: ProviderSettings, http: Any | None = None):
        self.model = settings.model
        self.base_url = (settings.base_url or "https://generativelanguage.googleapis.com/v1beta").rstrip("/")
        self.api_key_env = settings.api_key_env or "GEMINI_API_KEY"
        self._http = http or _http.default_http(settings.timeout, self.base_url)

    def complete(self, req: LLMRequest) -> LLMResponse:
        key = config.secret(self.api_key_env)
        if not key:
            raise LLMUnavailable(f"set ${self.api_key_env}")
        gen_config: dict[str, Any] = {"maxOutputTokens": req.max_tokens}
        if req.json_schema:
            # No responseSchema: Gemini accepts only an OpenAPI subset and rejects
            # additionalProperties; the schema is in the system prompt instead.
            gen_config["responseMimeType"] = "application/json"
        payload = {
            "systemInstruction": {"parts": [{"text": req.system}]},
            "contents": [
                {"role": "model" if m.role == "assistant" else "user", "parts": [{"text": m.content}]}
                for m in req.messages
            ],
            "generationConfig": gen_config,
        }
        hint = "Gemini API not reachable; check your network connection."
        resp = _http.post_json(
            self._http, f"{self.base_url}/models/{self.model}:generateContent", payload,
            {"x-goog-api-key": key}, provider=self.name, unreachable_hint=hint,
        )
        _http.check_status(resp, provider=self.name, model=self.model, env_name=self.api_key_env, key=key)
        return self._parse(resp.json())

    def _parse(self, data: dict[str, Any]) -> LLMResponse:
        block = (data.get("promptFeedback") or {}).get("blockReason")
        if block:
            raise LLMRefusal(f"gemini blocked the prompt: {block}")
        cand = (data.get("candidates") or [{}])[0]
        finish = cand.get("finishReason") or ""
        if finish == "SAFETY":
            raise LLMRefusal("gemini declined the request (finishReason SAFETY)")
        parts = (cand.get("content") or {}).get("parts") or []
        usage = data.get("usageMetadata") or {}
        return LLMResponse(
            text="".join(p.get("text", "") for p in parts),
            model=self.model,
            input_tokens=usage.get("promptTokenCount"),
            output_tokens=usage.get("candidatesTokenCount"),
            stop_reason=finish,
        )
