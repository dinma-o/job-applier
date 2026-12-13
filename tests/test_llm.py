"""Tests for the LLM layer. No network, no anthropic SDK."""

from __future__ import annotations

import builtins
import json
import os
import subprocess
import sys
import tempfile
import unittest
from datetime import date
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from job_applier import net
from job_applier.config import LLMSettings, ProviderSettings, Settings
from job_applier.llm import factory
from job_applier.llm.base import (
    LLMBadOutput,
    LLMBudgetExceeded,
    LLMError,
    LLMMessage,
    LLMRateLimited,
    LLMRefusal,
    LLMRequest,
    LLMResponse,
    LLMUnavailable,
)
from job_applier.llm.cache import LLMCache
from job_applier.llm.client import LLMClient
from job_applier.llm.providers.anthropic_sdk import AnthropicProvider
from job_applier.llm.providers.fake import FakeProvider
from job_applier.llm.providers.gemini import GeminiProvider
from job_applier.llm.providers.ollama import OllamaProvider
from job_applier.llm.providers.openai_compat import OpenAICompatProvider
from job_applier.llm.ratelimit import RateLimiter
from job_applier.models import ScoreAssessment
from job_applier.validation import from_dict, schema_of

ROOT = Path(__file__).resolve().parents[1]

SCHEMA = {"type": "object", "properties": {"a": {"type": "string"}}}
SECRET = "sk-super-secret-value"


def req(schema=SCHEMA, messages=None) -> LLMRequest:
    return LLMRequest(system="SYS", messages=messages or [LLMMessage("user", "hi")], json_schema=schema, max_tokens=99)


def resp(status=200, body=None, headers=None) -> net.HttpResponse:
    return net.HttpResponse(status=status, url="u", headers=headers or {}, body=json.dumps(body or {}).encode())


class FakeHttp:
    def __init__(self, response=None, error=None):
        self.response, self.error = response, error
        self.url = self.payload = self.headers = None

    def post_json(self, url, payload, headers=None, **kw):
        self.url, self.payload, self.headers = url, payload, headers or {}
        if self.error:
            raise self.error
        return self.response


class OllamaTests(unittest.TestCase):
    def provider(self, http):
        return OllamaProvider(ProviderSettings(model="m", base_url="http://localhost:11434/"), http=http)

    def test_request_and_response(self):
        http = FakeHttp(resp(body={"message": {"content": "{}"}, "prompt_eval_count": 3, "eval_count": 4, "done_reason": "stop"}))
        out = self.provider(http).complete(req())
        self.assertEqual(http.url, "http://localhost:11434/api/chat")
        self.assertEqual(http.payload["messages"][0], {"role": "system", "content": "SYS"})
        self.assertEqual(http.payload["format"], SCHEMA)
        self.assertFalse(http.payload["stream"])
        self.assertEqual(http.payload["options"], {"num_predict": 99})
        self.assertEqual((out.text, out.input_tokens, out.output_tokens, out.stop_reason), ("{}", 3, 4, "stop"))

    def test_format_omitted_without_schema(self):
        http = FakeHttp(resp(body={"message": {"content": "x"}}))
        self.provider(http).complete(req(schema=None))
        self.assertNotIn("format", http.payload)

    def test_is_local(self):
        self.assertTrue(self.provider(FakeHttp()).is_local)
        self.assertFalse(OllamaProvider(ProviderSettings(model="m", base_url="http://example.com"), http=FakeHttp()).is_local)

    def test_connection_error_hint(self):
        with self.assertRaises(LLMUnavailable) as cm:
            self.provider(FakeHttp(error=net.HttpError("refused"))).complete(req())
        self.assertIn("ollama serve", str(cm.exception))
        self.assertIn("ollama pull m", str(cm.exception))


class OpenAICompatTests(unittest.TestCase):
    def make(self, http, env="OAI_KEY", base="https://api.example.com/v1"):
        return OpenAICompatProvider(ProviderSettings(model="m", base_url=base, api_key_env=env), http=http)

    def test_with_key(self):
        http = FakeHttp(resp(body={"choices": [{"message": {"content": "hi"}, "finish_reason": "stop"}], "usage": {"prompt_tokens": 1, "completion_tokens": 2}}))
        with mock.patch.dict("os.environ", {"OAI_KEY": SECRET}):
            out = self.make(http).complete(req())
        self.assertEqual(http.url, "https://api.example.com/v1/chat/completions")
        self.assertEqual(http.headers["Authorization"], f"Bearer {SECRET}")
        self.assertEqual(
            http.payload["response_format"],
            {"type": "json_schema", "json_schema": {"name": "result", "schema": SCHEMA}},
        )
        self.assertEqual(http.payload["max_tokens"], 99)
        self.assertEqual((out.text, out.input_tokens, out.output_tokens, out.stop_reason), ("hi", 1, 2, "stop"))

    def test_no_authorization_without_key(self):
        http = FakeHttp(resp(body={"choices": [{"message": {"content": "hi"}}]}))
        with mock.patch.dict("os.environ", {}, clear=True):
            self.make(http, base="http://localhost:1234/v1").complete(req(schema=None))
        self.assertNotIn("Authorization", http.headers)
        self.assertNotIn("response_format", http.payload)

    def test_is_local(self):
        self.assertTrue(self.make(FakeHttp(), base="http://127.0.0.1:1234/v1").is_local)
        self.assertFalse(self.make(FakeHttp()).is_local)


class GeminiTests(unittest.TestCase):
    def make(self, http):
        return GeminiProvider(ProviderSettings(model="gm", base_url="https://g.example/v1beta", api_key_env="GEM_KEY"), http=http)

    def ok_body(self):
        return {"candidates": [{"content": {"parts": [{"text": "a"}, {"text": "b"}]}, "finishReason": "STOP"}],
                "usageMetadata": {"promptTokenCount": 5, "candidatesTokenCount": 6}}

    def test_key_in_header_not_url(self):
        http = FakeHttp(resp(body=self.ok_body()))
        msgs = [LLMMessage("user", "q"), LLMMessage("assistant", "a"), LLMMessage("user", "q2")]
        with mock.patch.dict("os.environ", {"GEM_KEY": SECRET}):
            out = self.make(http).complete(req(messages=msgs))
        self.assertEqual(http.url, "https://g.example/v1beta/models/gm:generateContent")
        self.assertNotIn(SECRET, http.url)
        self.assertEqual(http.headers["x-goog-api-key"], SECRET)
        self.assertEqual(http.payload["systemInstruction"], {"parts": [{"text": "SYS"}]})
        self.assertEqual([c["role"] for c in http.payload["contents"]], ["user", "model", "user"])
        self.assertEqual(http.payload["generationConfig"], {"maxOutputTokens": 99, "responseMimeType": "application/json"})
        self.assertNotIn("responseSchema", http.payload["generationConfig"])
        self.assertEqual((out.text, out.input_tokens, out.output_tokens, out.stop_reason), ("ab", 5, 6, "STOP"))

    def test_missing_key(self):
        with mock.patch.dict("os.environ", {}, clear=True):
            with self.assertRaises(LLMUnavailable) as cm:
                self.make(FakeHttp()).complete(req())
        self.assertIn("$GEM_KEY", str(cm.exception))

    def test_refusals(self):
        with mock.patch.dict("os.environ", {"GEM_KEY": SECRET}):
            with self.assertRaises(LLMRefusal):
                self.make(FakeHttp(resp(body={"promptFeedback": {"blockReason": "OTHER"}}))).complete(req())
            with self.assertRaises(LLMRefusal):
                self.make(FakeHttp(resp(body={"candidates": [{"finishReason": "SAFETY"}]}))).complete(req())

    def test_error_message_never_echoes_key(self):
        body = {"error": {"message": f"bad key {SECRET}"}}
        with mock.patch.dict("os.environ", {"GEM_KEY": SECRET}):
            with self.assertRaises(LLMError) as cm:
                self.make(FakeHttp(resp(500, body))).complete(req())
        self.assertNotIn(SECRET, str(cm.exception))


class ErrorMappingTests(unittest.TestCase):
    def call(self, response=None, error=None):
        p = OpenAICompatProvider(ProviderSettings(model="m", base_url="https://x.example/v1", api_key_env="K"), http=FakeHttp(response, error))
        with mock.patch.dict("os.environ", {"K": SECRET}):
            return p.complete(req())

    def test_429_retry_after(self):
        with self.assertRaises(LLMRateLimited) as cm:
            self.call(resp(429, headers={"retry-after": "7"}))
        self.assertEqual(cm.exception.retry_after, 7.0)

    def test_429_non_numeric(self):
        with self.assertRaises(LLMRateLimited) as cm:
            self.call(resp(429, headers={"retry-after": "Wed, 21 Oct"}))
        self.assertIsNone(cm.exception.retry_after)

    def test_auth(self):
        for status in (401, 403):
            with self.assertRaises(LLMUnavailable) as cm:
                self.call(resp(status))
            self.assertIn("$K", str(cm.exception))
            self.assertNotIn(SECRET, str(cm.exception))

    def test_404(self):
        with self.assertRaises(LLMUnavailable) as cm:
            self.call(resp(404))
        self.assertIn("model or endpoint not found: m", str(cm.exception))

    def test_500_truncates_message(self):
        with self.assertRaises(LLMError) as cm:
            self.call(resp(500, {"error": {"message": "x" * 500}}))
        self.assertLess(len(str(cm.exception)), 260)
        self.assertIn("HTTP 500", str(cm.exception))

    def test_400_no_body_dump(self):
        with self.assertRaises(LLMError) as cm:
            self.call(resp(400, {"some": "prompt echo text"}))
        self.assertEqual(str(cm.exception), "openai_compat HTTP 400")

    def test_5xx_is_retryable_not_fatal(self):
        for status in (500, 502, 503, 504):
            with self.assertRaises(LLMRateLimited):
                self.call(resp(status, {"error": {"message": "high demand"}}))

    def test_http_error(self):
        with self.assertRaises(LLMUnavailable):
            self.call(error=net.HttpError("DNS failed"))


class FakeAnthropicClient:
    def __init__(self, response=None, error=None):
        self.response, self.error, self.kwargs = response, error, None
        self.beta = SimpleNamespace(messages=SimpleNamespace(create=self._create))

    def _create(self, **kw):
        self.kwargs = kw
        if self.error:
            raise self.error
        return self.response


def a_resp(text_blocks=("{}",), stop="end_turn", details=None):
    return SimpleNamespace(
        content=[SimpleNamespace(type="text", text=t) for t in text_blocks] + [SimpleNamespace(type="thinking", text="IGNORED")],
        usage=SimpleNamespace(input_tokens=11, output_tokens=22),
        stop_reason=stop,
        stop_details=details,
    )


class AnthropicTests(unittest.TestCase):
    def make(self, client, effort="low"):
        return AnthropicProvider(ProviderSettings(model="claude-opus-5-5", effort=effort, api_key_env="A_KEY"), client=client)

    def test_params(self):
        client = FakeAnthropicClient(a_resp(("{", "}"), stop="max_tokens"))
        out = self.make(client).complete(req())
        kw = client.kwargs
        for forbidden in ("temperature", "top_p", "top_k", "thinking"):
            self.assertNotIn(forbidden, kw)
        self.assertEqual(kw["output_config"], {"effort": "low", "format": {"type": "json_schema", "schema": SCHEMA}})
        self.assertEqual(kw["betas"], ["server-side-fallback-2026-07-01"])
        self.assertEqual(kw["fallbacks"], "default")
        self.assertEqual(kw["model"], "claude-opus-5-5")
        self.assertEqual(kw["system"], "SYS")
        self.assertEqual(kw["messages"], [{"role": "user", "content": "hi"}])
        self.assertEqual(kw["max_tokens"], 99)
        self.assertEqual((out.text, out.input_tokens, out.output_tokens, out.stop_reason), ("{}", 11, 22, "max_tokens"))

    def test_no_effort_no_schema(self):
        client = FakeAnthropicClient(a_resp())
        self.make(client, effort="").complete(req(schema=None))
        self.assertEqual(client.kwargs["output_config"], {})

    def test_refusal(self):
        client = FakeAnthropicClient(a_resp(stop="refusal", details=SimpleNamespace(category="cyber")))
        with self.assertRaises(LLMRefusal) as cm:
            self.make(client).complete(req())
        self.assertIn("cyber", str(cm.exception))

    def test_error_mapping_injected_client(self):
        def make_err(name, **attrs):
            cls = type(name, (Exception,), {})
            return cls("body with prompt text"), attrs

        cases = [
            ("RateLimitError", LLMRateLimited, {"response": SimpleNamespace(headers={"retry-after": "5"})}),
            ("AuthenticationError", LLMUnavailable, {}),
            ("PermissionDeniedError", LLMUnavailable, {}),
            ("NotFoundError", LLMUnavailable, {}),
            ("BadRequestError", LLMError, {}),
            ("APIConnectionError", LLMUnavailable, {}),
        ]
        for name, expected, attrs in cases:
            err, _ = make_err(name)
            for k, v in attrs.items():
                setattr(err, k, v)
            with self.assertRaises(expected) as cm:
                self.make(FakeAnthropicClient(error=err)).complete(req())
            self.assertNotIn("prompt text", str(cm.exception))
            if name == "RateLimitError":
                self.assertEqual(cm.exception.retry_after, 5.0)
        status_err = type("APIStatusError", (Exception,), {})("x")
        status_err.status_code = 529
        with self.assertRaises(LLMError) as cm:
            self.make(FakeAnthropicClient(error=status_err)).complete(req())
        self.assertIn("529", str(cm.exception))

    def test_sdk_missing(self):
        real_import = builtins.__import__

        def fake_import(name, *a, **kw):
            if name == "anthropic":
                raise ImportError("no anthropic")
            return real_import(name, *a, **kw)

        with mock.patch.object(builtins, "__import__", fake_import):
            with self.assertRaises(LLMUnavailable) as cm:
                AnthropicProvider(ProviderSettings(model="m"))
        self.assertIn("pip install anthropic", str(cm.exception))

    def test_sdk_missing_via_sys_modules(self):
        with mock.patch.dict(sys.modules, {"anthropic": None}):
            with self.assertRaises(LLMUnavailable):
                AnthropicProvider(ProviderSettings(model="m"))

    def test_importing_modules_does_not_import_sdk(self):
        # Fresh interpreter: other tests (or an installed SDK) may have loaded it in this one.
        code = ("import sys, job_applier.cli, job_applier.llm.factory as f; "
                "assert 'anthropic' not in sys.modules")
        r = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True,
                           env={**os.environ, "PYTHONPATH": str(ROOT / "src")})
        self.assertEqual(r.returncode, 0, r.stderr)


class FakeProviderTests(unittest.TestCase):
    def test_schema_valid_score_assessment(self):
        p = FakeProvider()
        out = p.complete(LLMRequest("s", [LLMMessage("user", "u")], json_schema=schema_of(ScoreAssessment)))
        obj = from_dict(ScoreAssessment, json.loads(out.text))
        self.assertEqual(len(obj.requirements), 1)
        self.assertEqual(obj.summary, "[FAKE] placeholder")
        self.assertEqual(len(p.calls), 1)

    def test_text_and_custom_responder(self):
        self.assertTrue(FakeProvider().complete(LLMRequest("s", [])).text.startswith("[FAKE]"))
        p = FakeProvider(responder=lambda r: "custom")
        self.assertEqual(p.complete(LLMRequest("s", [])).text, "custom")
        self.assertTrue(p.is_local)


class RateLimiterTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "budget.json"
        self.now = 1000.0
        self.sleeps: list[float] = []
        self.day = "2026-01-01"

    def sleep(self, s):
        self.sleeps.append(s)
        self.now += s

    def limiter(self, rpm=2, rpd=100):
        return RateLimiter(rpm, rpd, self.path, clock=lambda: self.now, sleep=self.sleep, today=lambda: self.day)

    def test_window_sleep(self):
        lim = self.limiter()
        lim.acquire()
        self.now += 10
        lim.acquire()
        self.now += 10
        lim.acquire()  # oldest at t=1000, now 1020 -> wait 40
        self.assertEqual(self.sleeps, [40.0])

    def test_no_sleep_when_window_clear(self):
        lim = self.limiter()
        lim.acquire(); lim.acquire()
        self.now += 61
        lim.acquire()
        self.assertEqual(self.sleeps, [])

    def test_daily_budget_persists_and_rolls_over(self):
        lim = self.limiter(rpm=100, rpd=2)
        lim.acquire(); lim.acquire()
        self.assertEqual(json.loads(self.path.read_text()), {"date": "2026-01-01", "count": 2})
        again = self.limiter(rpm=100, rpd=2)  # new process, same file
        with self.assertRaises(LLMBudgetExceeded) as cm:
            again.acquire()
        self.assertIn("daily LLM budget of 2 requests", str(cm.exception))
        self.day = "2026-01-02"
        again.acquire()
        self.assertEqual(json.loads(self.path.read_text())["count"], 1)

    def test_default_today_is_iso(self):
        RateLimiter(1, 1, self.path).acquire()
        self.assertEqual(json.loads(self.path.read_text())["date"], date.today().isoformat())


class ClientTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        d = Path(self.tmp.name)
        self.cache = LLMCache(d / "cache.sqlite")
        self.sleeps: list[float] = []
        self.limiter = RateLimiter(1000, 1000, d / "budget.json")
        self.usage = d / "usage.jsonl"

    def client(self, provider, **kw):
        return LLMClient(provider, self.cache, self.limiter, self.usage, sleep=self.sleeps.append, **kw)

    def kwargs(self, **over):
        base = dict(task="score", prompt_version="v1", system="SYSTEM-TEXT", user="USER-TEXT", result_type=ScoreAssessment, cache_parts=["j1"])
        base.update(over)
        return base

    def budget_count(self):
        return json.loads((Path(self.tmp.name) / "budget.json").read_text())["count"]

    def usage_lines(self):
        return [json.loads(l) for l in self.usage.read_text().splitlines()]

    def test_system_prompt_and_label(self):
        p = FakeProvider()
        c = self.client(p)
        c.call_json(**self.kwargs())
        self.assertIn("Respond with ONLY a JSON object", p.calls[0].system)
        self.assertTrue(p.calls[0].system.startswith("SYSTEM-TEXT"))
        self.assertEqual(p.calls[0].json_schema, schema_of(ScoreAssessment))
        self.assertEqual(c.model_label, "fake:fake-1")

    def test_cache_hit_skips_provider_and_budget(self):
        p = FakeProvider()
        c = self.client(p)
        first = c.call_json(**self.kwargs())
        second = c.call_json(**self.kwargs())
        self.assertEqual(first, second)
        self.assertEqual(len(p.calls), 1)
        self.assertEqual(self.budget_count(), 1)
        self.assertTrue(self.usage_lines()[-1]["cached"])
        c.call_json(**self.kwargs(cache_parts=["j2"]))
        self.assertEqual(len(p.calls), 2)

    def test_invalid_cache_entry_ignored(self):
        p = FakeProvider()
        c = self.client(p)
        c.call_json(**self.kwargs())
        key = self.cache.make_key(
            "json", "score", "v1", "fake", "fake-1", "SYSTEM-TEXT", "USER-TEXT",
            json.dumps(schema_of(ScoreAssessment), sort_keys=True), "j1",
        )
        self.assertIsNotNone(self.cache.get(key))
        self.cache.put(key, "garbage", task="score", model="x")
        c.call_json(**self.kwargs())
        self.assertEqual(len(p.calls), 2)

    def test_repair_round_succeeds(self):
        good = json.dumps({"requirements": [], "summary": "s", "red_flags": []})
        replies = iter(["not json at all", good])
        p = FakeProvider(responder=lambda r: next(replies))
        out = self.client(p).call_json(**self.kwargs())
        self.assertEqual(out.summary, "s")
        self.assertEqual(len(p.calls), 2)
        msgs = p.calls[1].messages
        self.assertEqual([m.role for m in msgs], ["user", "assistant", "user"])
        self.assertIn("Your previous reply was not valid", msgs[2].content)
        self.assertEqual(self.budget_count(), 2)

    def test_double_failure_hides_raw_output(self):
        leak = "SECRET-RESUME-FRAGMENT"
        p = FakeProvider(responder=lambda r: json.dumps({"summary": leak}))
        with self.assertRaises(LLMBadOutput) as cm:
            self.client(p).call_json(**self.kwargs())
        self.assertNotIn(leak, str(cm.exception))
        self.assertIn("score: model output failed validation", str(cm.exception))
        self.assertEqual(len(p.calls), 2)
        key = self.cache.make_key("json", "score", "v1", "fake", "fake-1", "SYSTEM-TEXT", "USER-TEXT",
                                  json.dumps(schema_of(ScoreAssessment), sort_keys=True), "j1")
        self.assertIsNone(self.cache.get(key))

    def test_rate_limit_retry_uses_sleep(self):
        calls = {"n": 0}

        class Flaky(FakeProvider):
            def complete(self, r):
                calls["n"] += 1
                if calls["n"] < 3:
                    raise LLMRateLimited("slow", retry_after=500 if calls["n"] == 1 else None)
                return super().complete(r)

        self.client(Flaky()).call_json(**self.kwargs())
        self.assertEqual(self.sleeps, [60, 20])  # delay grows with each attempt

    def test_rate_limit_gives_up(self):
        class Always(FakeProvider):
            def complete(self, r):
                raise LLMRateLimited("slow", retry_after=1)

        with self.assertRaises(LLMRateLimited):
            self.client(Always(), max_rate_limit_retries=2).call_json(**self.kwargs())
        self.assertEqual(self.sleeps, [1, 2])

    def test_other_errors_propagate(self):
        for exc in (LLMRefusal("r"), LLMUnavailable("u")):
            p = FakeProvider(responder=lambda r, e=exc: (_ for _ in ()).throw(e))
            with self.assertRaises(type(exc)):
                self.client(p).call_json(**self.kwargs())

    def test_budget_exceeded_propagates(self):
        d = Path(self.tmp.name)
        lim = RateLimiter(10, 0, d / "b2.json")
        c = LLMClient(FakeProvider(), self.cache, lim, self.usage)
        with self.assertRaises(LLMBudgetExceeded):
            c.call_json(**self.kwargs())

    def test_usage_log_has_no_prompt_text(self):
        p = FakeProvider(responder=lambda r: json.dumps({"requirements": [], "summary": "RESPONSE-TEXT", "red_flags": []}))
        c = self.client(p)
        c.call_json(**self.kwargs())
        c.call_json(**self.kwargs())
        raw = self.usage.read_text()
        for needle in ("SYSTEM-TEXT", "USER-TEXT", "RESPONSE-TEXT"):
            self.assertNotIn(needle, raw)
        lines = self.usage_lines()
        self.assertEqual(len(lines), 2)
        self.assertEqual(set(lines[0]), {"ts", "task", "provider", "model", "input_tokens", "output_tokens", "ok", "cached", "error_type"})
        self.assertFalse(lines[0]["cached"])
        self.assertTrue(lines[1]["cached"])

    def test_call_text(self):
        p = FakeProvider()
        c = self.client(p)
        a = c.call_text(task="packet", prompt_version="v1", system="s", user="u", cache_parts=[])
        b = c.call_text(task="packet", prompt_version="v1", system="s", user="u", cache_parts=[])
        self.assertEqual(a, "[FAKE] placeholder text")
        self.assertEqual(a, b)
        self.assertEqual(len(p.calls), 1)
        self.assertIsNone(p.calls[0].json_schema)
        self.assertEqual(p.calls[0].system, "s")

    def test_call_text_empty_reply(self):
        p = FakeProvider(responder=lambda r: "   ")
        with self.assertRaises(LLMBadOutput):
            self.client(p).call_text(task="packet", prompt_version="v1", system="s", user="u", cache_parts=[])

    def test_size_guard(self):
        with self.assertRaises(ValueError):
            self.client(FakeProvider()).call_text(task="t", prompt_version="v", system="s", user="x" * 400_001, cache_parts=[])

    def test_cache_clear(self):
        self.cache.put("k1", "v", task="a", model="m")
        self.cache.put("k2", "v", task="b", model="m")
        self.assertEqual(self.cache.clear("a"), 1)
        self.assertIsNone(self.cache.get("k1"))
        self.assertEqual(self.cache.clear(), 1)


class FactoryTests(unittest.TestCase):
    def setUp(self):
        factory.reset_shared_state()
        self.addCleanup(factory.reset_shared_state)
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def settings(self, **llm):
        providers = llm.pop("providers", None)
        if providers is None:
            providers = {
                "fake": ProviderSettings(model="fake-1"),
                "ollama": ProviderSettings(model="llama", base_url="http://localhost:11434"),
                "gemini": ProviderSettings(model="gm", api_key_env="GEM_KEY"),
                "openai_compat": ProviderSettings(model="m", base_url="https://api.groq.com/openai/v1"),
            }
        return Settings(root=Path(self.tmp.name), llm=LLMSettings(providers=providers, **llm))

    def test_prefix_routing(self):
        s = self.settings(provider="fake", task_providers={"packet": "ollama", "packet.bullets": "gemini"})
        self.assertEqual(factory.provider_name_for(s, "packet.cover"), "ollama")
        self.assertEqual(factory.provider_name_for(s, "packet"), "ollama")
        self.assertEqual(factory.provider_name_for(s, "packet.bullets.x"), "gemini")
        self.assertEqual(factory.provider_name_for(s, "packets"), "fake")
        self.assertEqual(factory.provider_name_for(s, "score"), "fake")

    def test_override_wins(self):
        s = self.settings(provider="fake")
        self.assertEqual(factory.build_llm(s, "score", override_provider="ollama").model_label, "ollama:llama")

    def test_unknown_provider(self):
        with self.assertRaises(LLMUnavailable) as cm:
            factory.build_provider(self.settings(), "nope")
        self.assertIn("ollama", str(cm.exception))

    def test_placeholder_and_missing_model(self):
        s = self.settings(providers={"gemini": ProviderSettings(model="REPLACE_WITH_X"), "ollama": ProviderSettings()})
        for name in ("gemini", "ollama", "openai_compat"):
            with self.assertRaises(LLMUnavailable) as cm:
                factory.build_provider(s, name)
            self.assertIn(f"[llm.{name}] model", str(cm.exception))

    def test_privacy_gate(self):
        s = self.settings()
        for name in ("gemini", "openai_compat"):
            with self.assertRaises(LLMUnavailable) as cm:
                factory.build_llm(s, "score", override_provider=name)
            self.assertIn("allow_cloud_providers", str(cm.exception))
        with mock.patch.dict(sys.modules, {"anthropic": None}):
            s2 = self.settings(providers={"anthropic": ProviderSettings(model="claude-opus-5-5")})
            with self.assertRaises(LLMUnavailable):
                factory.build_llm(s2, "score", override_provider="anthropic")

    def test_privacy_gate_anthropic_with_injected_gate_order(self):
        # With the SDK stubbed, the privacy gate (not the SDK) must be what blocks it.
        fake_sdk = SimpleNamespace(Anthropic=lambda **kw: object())
        s = self.settings(providers={"anthropic": ProviderSettings(model="claude-opus-5-5")})
        with mock.patch.dict(sys.modules, {"anthropic": fake_sdk}):
            with self.assertRaises(LLMUnavailable) as cm:
                factory.build_llm(s, "score", override_provider="anthropic")
            self.assertIn("allow_cloud_providers", str(cm.exception))

    def test_allowed_when_enabled_and_local_ok(self):
        s = self.settings(allow_cloud_providers=True)
        self.assertEqual(factory.build_llm(s, "score", override_provider="gemini").model_label, "gemini:gm")
        self.assertEqual(factory.build_llm(self.settings(), "score", override_provider="ollama").model_label, "ollama:llama")

    def test_shared_state(self):
        s = self.settings()
        a, b = factory.build_llm(s, "x"), factory.build_llm(s, "y")
        self.assertIs(a.cache, b.cache)
        self.assertIs(a.limiter, b.limiter)
        self.assertEqual(a.usage_log_path.name, "llm_usage.jsonl")
        # Local providers (the default "fake" here) are not throttled by cloud limits.
        self.assertEqual(a.limiter.state_path.name, "llm_budget_local.json")
        self.assertEqual(a.limiter.rpm, 0)

    def test_cloud_providers_use_configured_limits_and_share_the_cache(self):
        s = self.settings(allow_cloud_providers=True)
        local = factory.build_llm(s, "x")
        cloud = factory.build_llm(s, "x", override_provider="gemini")
        self.assertEqual(cloud.limiter.state_path.name, "llm_budget.json")
        self.assertEqual(cloud.limiter.rpm, s.llm.requests_per_minute)
        self.assertEqual(cloud.limiter.rpd, s.llm.requests_per_day)
        self.assertIsNot(local.limiter, cloud.limiter)
        self.assertIs(local.cache, cloud.cache)


if __name__ == "__main__":
    unittest.main()
