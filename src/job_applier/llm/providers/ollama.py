"""Ollama provider: local models via POST {base_url}/api/chat (free, private)."""

from __future__ import annotations

import logging
from typing import Any

from ...config import ProviderSettings
from ..base import LLMRequest, LLMResponse
from . import _http

log = logging.getLogger(__name__)


class OllamaProvider:
    name = "ollama"

    def __init__(self, settings: ProviderSettings, http: Any | None = None):
        self.model = settings.model
        self.base_url = (settings.base_url or "http://localhost:11434").rstrip("/")
        self.is_local = _http.is_local_url(self.base_url)
        self._http = http or _http.default_http(settings.timeout, self.base_url)

    def complete(self, req: LLMRequest) -> LLMResponse:
        payload: dict[str, Any] = {
            "model": self.model,
            "messages": [
                {"role": "system", "content": req.system},
                *({"role": m.role, "content": m.content} for m in req.messages),
            ],
            "stream": False,
            "options": {"num_predict": req.max_tokens},
        }
        if req.json_schema:
            payload["format"] = req.json_schema
        hint = (
            f"Ollama not reachable at {self.base_url}. Install Ollama, run `ollama serve`, "
            f"and `ollama pull {self.model}` (or switch [llm] provider)."
        )
        resp = _http.post_json(
            self._http, f"{self.base_url}/api/chat", payload, {}, provider=self.name, unreachable_hint=hint
        )
        _http.check_status(resp, provider=self.name, model=self.model)
        data = resp.json()
        return LLMResponse(
            text=(data.get("message") or {}).get("content") or "",
            model=self.model,
            input_tokens=data.get("prompt_eval_count"),
            output_tokens=data.get("eval_count"),
            stop_reason=data.get("done_reason") or "",
        )
