"""LLMClient: the JsonLLM implementation used by the rest of the app.

Wraps one ``LLMProvider`` with: result cache, local rate/daily budget, JSON schema
instructions, validation with one repair round, 429 backoff and a usage log.

Privacy: the usage log and exceptions contain task names, token counts and error
types only, never prompt or response text. Error messages for bad output carry the
validator's path message (e.g. ``$.summary: missing required field``), not output.
"""

from __future__ import annotations

import json
import logging
import time
from collections.abc import Callable
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, TypeVar

from ..validation import ValidationError, extract_json, from_dict, schema_of
from .base import (
    LLMBadOutput,
    LLMMessage,
    LLMProvider,
    LLMRateLimited,
    LLMRequest,
    LLMResponse,
)
from .cache import LLMCache
from .ratelimit import RateLimiter

log = logging.getLogger(__name__)
T = TypeVar("T")

DEFAULT_MAX_RETRY_SECONDS = 90.0  # total time one provider call may spend backing off from 429s
MAX_INPUT_CHARS = 400_000  # sanity guard against sending a whole board by mistake
TRUNCATED_REASONS = {"max_tokens", "length", "max_output_tokens"}
SCHEMA_INSTRUCTION = (
    "\n\nRespond with ONLY a JSON object that matches this JSON schema "
    "(no prose, no code fences):\n"
)


class LLMClient:
    def __init__(
        self,
        provider: LLMProvider,
        cache: LLMCache,
        limiter: RateLimiter,
        usage_log_path: Path,
        *,
        max_rate_limit_retries: int = 6,
        max_repairs: int = 1,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
        max_retry_seconds: float = DEFAULT_MAX_RETRY_SECONDS,
    ):
        self.provider = provider
        self.cache = cache
        self.limiter = limiter
        self.usage_log_path = Path(usage_log_path)
        self.max_rate_limit_retries = max_rate_limit_retries
        self.max_repairs = max_repairs  # default repair rounds after invalid JSON
        self._sleep = sleep
        self._clock = clock
        self.max_retry_seconds = max_retry_seconds

    @property
    def model_label(self) -> str:
        return f"{self.provider.name}:{self.provider.model}"

    # ------------------------------------------------------------------ JSON

    def call_json(
        self,
        *,
        task: str,
        prompt_version: str,
        system: str,
        user: str,
        result_type: type[T],
        cache_parts: list[str],
        max_tokens: int = 4096,
        max_repairs: int | None = None,
    ) -> T:
        self._guard_size(system, user)
        schema = schema_of(result_type)
        full_system = system + SCHEMA_INSTRUCTION + json.dumps(schema)
        key = self.cache.make_key(
            "json", task, prompt_version, self.provider.name, self.provider.model,
            system, user, json.dumps(schema, sort_keys=True), *cache_parts,
        )
        cached = self.cache.get(key)
        if cached is not None:
            try:
                obj = from_dict(result_type, extract_json(cached))
            except ValidationError:
                log.info("%s: cached entry no longer validates; ignoring it", task)
            else:
                self._log_usage(task, None, ok=True, cached=True)
                return obj

        messages = [LLMMessage("user", user)]
        resp = self._call_provider(task, full_system, messages, schema, max_tokens)
        repairs_left = max(0, self.max_repairs if max_repairs is None else max_repairs)
        while True:
            try:
                obj = from_dict(result_type, extract_json(resp.text))
                self._log_usage(task, resp, ok=True)
                break
            except ValidationError as err:
                self._log_usage(task, resp, ok=False, error_type="ValidationError")
                if repairs_left <= 0:
                    raise LLMBadOutput(f"{task}: model output failed validation: {err}") from None
                repairs_left -= 1  # every repair is a real provider call: it spends budget
                messages = [
                    *messages,
                    LLMMessage("assistant", resp.text),
                    LLMMessage(
                        "user",
                        f"Your previous reply was not valid: it failed validation: "
                        f"{self._describe(err, resp)}. Reply with the full JSON object "
                        "(every required field) and nothing else.",
                    ),
                ]
                resp = self._call_provider(task, full_system, messages, schema, max_tokens)
        # Only a reply that validated is cached; invalid ones never reach this line.
        self.cache.put(key, resp.text, task=task, model=self.model_label)
        return obj

    # ------------------------------------------------------------------ text

    def call_text(
        self,
        *,
        task: str,
        prompt_version: str,
        system: str,
        user: str,
        cache_parts: list[str],
        max_tokens: int = 2048,
    ) -> str:
        self._guard_size(system, user)
        key = self.cache.make_key(
            "text", task, prompt_version, self.provider.name, self.provider.model,
            system, user, *cache_parts,
        )
        cached = self.cache.get(key)
        if cached:
            self._log_usage(task, None, ok=True, cached=True)
            return cached
        resp = self._call_provider(task, system, [LLMMessage("user", user)], None, max_tokens)
        text = resp.text.strip()
        if not text:
            self._log_usage(task, resp, ok=False, error_type="EmptyReply")
            raise LLMBadOutput(f"{task}: model returned an empty reply")
        self._log_usage(task, resp, ok=True)
        self.cache.put(key, text, task=task, model=self.model_label)
        return text

    # -------------------------------------------------------------- internals

    @staticmethod
    def _guard_size(system: str, user: str) -> None:
        if len(system) + len(user) > MAX_INPUT_CHARS:
            raise ValueError(
                f"LLM input too large ({len(system) + len(user)} chars > {MAX_INPUT_CHARS}); "
                "this looks like a bug (whole board or file sent?)"
            )

    @staticmethod
    def _describe(err: ValidationError, resp: LLMResponse) -> str:
        msg = str(err)
        if resp.stop_reason.lower() in TRUNCATED_REASONS:
            msg += " (the reply was cut off; keep it shorter)"
        return msg

    def _call_provider(
        self,
        task: str,
        system: str,
        messages: list[LLMMessage],
        schema: dict[str, Any] | None,
        max_tokens: int,
    ) -> LLMResponse:
        """One budgeted provider call with 429 backoff. Logs failures; caller logs success."""
        req = LLMRequest(system=system, messages=messages, json_schema=schema, max_tokens=max_tokens)
        attempt = 0
        started = self._clock()
        while True:
            self.limiter.acquire()  # only real provider calls consume budget
            try:
                return self.provider.complete(req)
            except LLMRateLimited as e:
                if attempt >= self.max_rate_limit_retries:
                    self._log_usage(task, None, ok=False, error_type="LLMRateLimited")
                    raise
                attempt += 1
                delay = min((e.retry_after or 10) * attempt, 60)
                # Hard cap on the TOTAL time spent backing off, so a throttled provider
                # can never hang the run (an unbounded wait once blocked autoapply).
                spent = self._clock() - started
                if spent + delay > self.max_retry_seconds:
                    self._log_usage(task, None, ok=False, error_type="LLMRateLimited")
                    raise LLMRateLimited(
                        f"{task}: still rate limited after {spent:.0f}s of retries "
                        f"(limit {self.max_retry_seconds:.0f}s)", e.retry_after
                    ) from None
                log.info("%s: rate limited by provider; retrying in %.0fs", task, delay)
                self._sleep(delay)
            except Exception as e:
                self._log_usage(task, None, ok=False, error_type=type(e).__name__)
                raise

    def _log_usage(
        self,
        task: str,
        resp: LLMResponse | None,
        *,
        ok: bool,
        cached: bool = False,
        error_type: str | None = None,
    ) -> None:
        record = {
            "ts": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "task": task,
            "provider": self.provider.name,
            "model": self.provider.model,
            "input_tokens": resp.input_tokens if resp else None,
            "output_tokens": resp.output_tokens if resp else None,
            "ok": ok,
            "cached": cached,
            "error_type": error_type,
        }
        try:
            self.usage_log_path.parent.mkdir(parents=True, exist_ok=True)
            with self.usage_log_path.open("a", encoding="utf-8") as f:
                f.write(json.dumps(record) + "\n")
        except OSError as e:  # logging must never break the pipeline
            log.warning("could not write usage log: %s", type(e).__name__)
