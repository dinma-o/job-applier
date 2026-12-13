"""OpenAI-compatible provider (Groq, OpenRouter, LM Studio, llama.cpp server...)."""

from __future__ import annotations

import logging
from typing import Any

from ... import config
from ...config import ProviderSettings
from ..base import LLMRequest, LLMResponse
from . import _http

log = logging.getLogger(__name__)


class OpenAICompatProvider:
    name = "openai_compat"

    def __init__(self, settings: ProviderSettings, http: Any | None = None):
        self.model = settings.model
        self.base_url = settings.base_url.rstrip("/")
        self.api_key_env = settings.api_key_env
        self.is_local = _http.is_local_url(self.base_url)
        self._http = http or _http.default_http(settings.timeout, self.base_url)

    def complete(self, req: LLMRequest) -> LLMResponse:
        key = config.secret(self.api_key_env)
        payload: dict[str, Any] = {
            "model": self.model,
            "messages": [
                {"role": "system", "content": req.system},
                *({"role": m.role, "content": m.content} for m in req.messages),
            ],
            "max_tokens": req.max_tokens,
        }
        # Local servers (LM Studio) need no key, so the header is conditional.
        headers = {"Authorization": f"Bearer {key}"} if key else {}
        hint = f"{self.name} endpoint not reachable at {self.base_url}; check base_url and that the server is running."
        resp = self._post(payload, headers, req, hint)
        _http.check_status(resp, provider=self.name, model=self.model, env_name=self.api_key_env, key=key)
        data = resp.json()
        choice = (data.get("choices") or [{}])[0]
        message = choice.get("message") or {}
        usage = data.get("usage") or {}
        return LLMResponse(
            # Some local servers with reasoning models (e.g. LM Studio + Qwen3.5)
            # leave content empty and put the answer in reasoning_content.
            text=message.get("content") or message.get("reasoning_content") or "",
            model=self.model,
            input_tokens=usage.get("prompt_tokens"),
            output_tokens=usage.get("completion_tokens"),
            stop_reason=choice.get("finish_reason") or "",
        )

    def _post(self, payload: dict[str, Any], headers: dict[str, str], req: LLMRequest, hint: str):
        # response_format preference for JSON output: strict json_schema, then
        # json_object, then nothing (the schema always travels in the system
        # prompt anyway). Not every OpenAI-style server accepts every mode;
        # LM Studio, for example, rejects json_object. A server that rejects the
        # format with HTTP 400 is retried with the next fallback.
        attempts: list[dict[str, Any] | None] = [None]
        if req.json_schema:
            attempts = [
                {"type": "json_schema", "json_schema": {"name": "result", "schema": req.json_schema}},
                {"type": "json_object"},
                None,
            ]
        resp = None
        for fmt in attempts:
            body = dict(payload)
            if fmt is not None:
                body["response_format"] = fmt
            resp = _http.post_json(
                self._http, f"{self.base_url}/chat/completions", body, headers,
                provider=self.name, unreachable_hint=hint,
            )
            if resp.status != 400 or fmt is None:
                break
        return resp
