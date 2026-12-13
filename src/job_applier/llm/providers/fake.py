"""FakeProvider: offline placeholder LLM for demos and tests.

WARNING: its output is NOT real. It never reads the job or resume; scores or
documents made with it mean nothing. It exists so the whole pipeline can run
with no model, no network and no key.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any

from ...config import ProviderSettings
from ..base import LLMRequest, LLMResponse

PLACEHOLDER = "[FAKE] placeholder"


def sample_from_schema(schema: dict[str, Any]) -> Any:
    """Deterministic value that satisfies a (simple) JSON schema."""
    if "enum" in schema:
        return schema["enum"][0]
    kind = schema.get("type")
    if kind == "object":
        return {k: sample_from_schema(v) for k, v in schema.get("properties", {}).items()}
    if kind == "array":
        return [sample_from_schema(schema.get("items", {}))]
    if kind == "string":
        return PLACEHOLDER
    if kind == "boolean":
        return False
    if kind in ("integer", "number"):
        return 0
    return None


class FakeProvider:
    name = "fake"
    is_local = True

    def __init__(
        self,
        settings: ProviderSettings | None = None,
        responder: Callable[[LLMRequest], str] | None = None,
    ):
        self.model = (settings.model if settings and settings.model else "fake-1")
        self._responder = responder or self._default_responder
        self.calls: list[LLMRequest] = []

    @staticmethod
    def _default_responder(req: LLMRequest) -> str:
        if req.json_schema:
            return json.dumps(sample_from_schema(req.json_schema))
        return "[FAKE] placeholder text"

    def complete(self, req: LLMRequest) -> LLMResponse:
        self.calls.append(req)
        text = self._responder(req)
        return LLMResponse(text=text, model=self.model, input_tokens=0, output_tokens=0, stop_reason="stop")
