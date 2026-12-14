"""Tests for the shared core: validation, db, net URL checks, textutil, config."""

from __future__ import annotations

import os
import tempfile
import tomllib
import unittest
from dataclasses import dataclass
from pathlib import Path
from unittest import mock

from job_applier import config, net, textutil
from job_applier.db import Database
from job_applier.models import (
    AppStatus,
    Application,
    AtsType,
    Company,
    Job,
    Profile,
    ReqStatus,
    Remote,
    ScoreAssessment,
    ScoreResult,
    Stage,
    Tier,
)
from job_applier.validation import ValidationError, extract_json, from_dict, schema_of, to_jsonable

ROOT = Path(__file__).resolve().parents[1]


def _job(n: int, company: str = "acme") -> Job:
    return Job(Job.make_id(company, "greenhouse", str(n)), company, "greenhouse", str(n), f"Engineer {n}")


class ValidationTests(unittest.TestCase):
    def test_round_trip_score_assessment(self):
        raw = {
            "requirements": [
                {"requirement": "Python", "required": True, "status": "MET",
                 "evidence_bullet_ids": ["a-1"], "evidence": "x", "dealbreaker": False}
            ],
            "summary": "ok",
            "red_flags": [],
            "unexpected_key": "ignored",
        }
        a = from_dict(ScoreAssessment, raw)
        self.assertEqual(a.requirements[0].status, ReqStatus.MET)  # case-insensitive enum
        self.assertEqual(from_dict(ScoreAssessment, to_jsonable(a)), a)

    def test_errors_carry_a_path(self):
        with self.assertRaisesRegex(ValidationError, r"requirements\[0\]\.required"):
            from_dict(ScoreAssessment, {"requirements": [{"requirement": "x", "required": "maybe",
                       "status": "met", "evidence_bullet_ids": [], "evidence": "", "dealbreaker": False}],
                       "summary": "", "red_flags": []})
        with self.assertRaisesRegex(ValidationError, "missing required field"):
            from_dict(ScoreAssessment, {"summary": "", "red_flags": []})

    def test_bool_is_not_an_int(self):
        @dataclass
        class N:
            n: int

        with self.assertRaises(ValidationError):
            from_dict(N, {"n": True})
        self.assertEqual(from_dict(N, {"n": 3.0}).n, 3)

    def test_schema_is_strict(self):
        s = schema_of(ScoreAssessment)
        self.assertFalse(s["additionalProperties"])
        self.assertEqual(set(s["required"]), {"requirements", "summary", "red_flags"})
        item = s["properties"]["requirements"]["items"]
        self.assertEqual(item["properties"]["status"]["enum"], ["met", "partial", "gap"])

    def test_schema_rejects_unsafe_types(self):
        @dataclass
        class Bad:
            d: dict[str, str]

        with self.assertRaises(TypeError):
            schema_of(Bad)

    def test_extract_json_from_prose(self):
        self.assertEqual(extract_json('Here you go:\n```json\n{"a": [1, 2]}\n```'), {"a": [1, 2]})
        with self.assertRaises(ValidationError):
            extract_json("no json here")


class DatabaseTests(unittest.TestCase):
    def setUp(self):
        self.db = Database(":memory:")
        self.addCleanup(self.db.close)
        self.db.upsert_company(Company("acme", "Acme", ats_type=AtsType.GREENHOUSE, ats_config={"token": "acme"}))

    def test_company_round_trip(self):
        c = self.db.get_company("acme")
        self.assertEqual(c.ats_type, AtsType.GREENHOUSE)
        self.assertEqual(c.ats_config, {"token": "acme"})

    def test_upsert_keeps_pipeline_fields(self):
        self.db.upsert_seen_jobs([_job(1)])
        self.db.set_stage(_job(1).job_id, Stage.SHORTLISTED)
        changed = _job(1)
        changed.title = "Renamed"
        new, existing = self.db.upsert_seen_jobs([changed])
        self.assertEqual((new, existing), ([], [changed.job_id]))
        state = self.db.get_job(changed.job_id)
        self.assertEqual(state.job.title, "Renamed")
        self.assertEqual(state.stage, Stage.SHORTLISTED)

    def test_close_after_missed_runs_and_reopen(self):
        self.db.upsert_seen_jobs([_job(1), _job(2)])
        seen = {_job(2).job_id}
        self.assertEqual(self.db.mark_missing("acme", seen, close_after=2), [])
        self.assertEqual(self.db.mark_missing("acme", seen, close_after=2), [_job(1).job_id])
        self.assertFalse(self.db.get_job(_job(1).job_id).is_open)
        self.db.upsert_seen_jobs([_job(1)])  # it came back
        state = self.db.get_job(_job(1).job_id)
        self.assertTrue(state.is_open)
        self.assertEqual(state.missed_runs, 0)

    def test_save_score_never_overrides_user_decision(self):
        self.db.upsert_seen_jobs([_job(1), _job(2)])
        self.db.set_stage(_job(1).job_id, Stage.PASSED_FILTER)
        self.db.set_stage(_job(2).job_id, Stage.SKIPPED)
        for n in (1, 2):
            self.db.save_score(ScoreResult(_job(n).job_id, ScoreAssessment([], "", []), Tier.FIT, 0.9,
                                           1, 0, 0, "fake:fake-1", "v1", "h"))
        self.assertEqual(self.db.get_job(_job(1).job_id).stage, Stage.SCORED)
        self.assertEqual(self.db.get_job(_job(2).job_id).stage, Stage.SKIPPED)
        self.assertEqual(self.db.get_job(_job(2).job_id).tier, Tier.FIT)

    def test_list_jobs_filters(self):
        self.db.upsert_seen_jobs([_job(1), _job(2)])
        self.db.set_stage(_job(2).job_id, Stage.FILTERED_OUT, filter_reason="title")
        self.assertEqual([s.job.job_id for s in self.db.list_jobs(stages=[Stage.NEW])], [_job(1).job_id])
        self.assertEqual(self.db.get_job(_job(2).job_id).filter_reason, "title")

    def test_fetch_runs_and_applications(self):
        self.db.record_fetch_run("acme", started_at="2026-01-01T00:00:00+00:00", ok=True, job_count=7)
        self.db.record_fetch_run("acme", started_at="2026-01-02T00:00:00+00:00", ok=False, error="boom")
        self.assertEqual(self.db.last_successful_job_count("acme"), 7)
        self.assertEqual(len(self.db.recent_fetch_failures("2026-01-01")), 1)
        app = Application("acme:greenhouse:1", "acme:greenhouse:1", "Acme", "Engineer", status=AppStatus.SCREEN)
        self.db.upsert_application(app)
        self.assertEqual(self.db.get_application(app.application_id).status, AppStatus.SCREEN)

    def test_sql_injection_is_inert(self):
        evil = _job(3)
        evil.title = "x'); DROP TABLE jobs; --"
        self.db.upsert_seen_jobs([evil])
        self.assertEqual(self.db.get_job(evil.job_id).job.title, evil.title)


class NetTests(unittest.TestCase):
    def test_blocks_bad_schemes_and_private_hosts(self):
        for url in ("file:///etc/passwd", "ftp://example.com/x", "javascript:alert(1)"):
            with self.assertRaises(net.BlockedUrlError):
                net.check_url(url)
        fake_info = [(None, None, None, None, ("10.0.0.5", 443))]
        with mock.patch("socket.getaddrinfo", return_value=fake_info):
            with self.assertRaises(net.BlockedUrlError):
                net.check_url("https://intranet.example.com/")
            net.check_url("https://intranet.example.com/", allow_private=True)  # local LLMs only

    def test_public_host_allowed(self):
        with mock.patch("socket.getaddrinfo", return_value=[(None, None, None, None, ("93.184.216.34", 443))]):
            net.check_url("https://example.com/careers")

    def test_redirect_handler_rechecks_target(self):
        handler = net._SafeRedirectHandler(allow_private=False)
        with self.assertRaises(net.BlockedUrlError):
            handler.redirect_request(None, None, 302, "Found", {}, "file:///etc/passwd")

    def test_body_cap(self):
        class Body:
            def read(self, n):
                return b"x" * n

        with self.assertRaises(net.HttpError):
            net._read_capped(Body(), 10, "https://example.com")


class TextUtilTests(unittest.TestCase):
    def test_html_to_text(self):
        html = "<p>Hello <b>world</b></p><script>steal()</script><ul><li>one</li><li>two</li></ul>"
        self.assertEqual(textutil.html_to_text(html), "Hello world\n\n- one\n- two")
        self.assertIn("Hello", textutil.html_to_text("&lt;p&gt;Hello&lt;/p&gt;"))  # double-escaped

    def test_slugify_is_path_safe(self):
        self.assertEqual(textutil.slugify("../../etc/passwd"), "etc-passwd")
        self.assertEqual(textutil.slugify("Café Ünïcode!"), "cafe-unicode")
        self.assertEqual(textutil.slugify("///"), "unnamed")

    def test_infer_remote(self):
        self.assertEqual(textutil.infer_remote("Remote - Canada"), Remote.REMOTE)
        self.assertEqual(textutil.infer_remote("Toronto (Hybrid)"), Remote.HYBRID)
        self.assertEqual(textutil.infer_remote("Toronto", "On-site role"), Remote.ONSITE)
        self.assertEqual(textutil.infer_remote("Toronto"), Remote.UNKNOWN)

    def test_truncate_flags_cut(self):
        self.assertEqual(textutil.truncate("short", 100), ("short", False))
        text, cut = textutil.truncate("line one\nline two\nline three", 15)
        self.assertTrue(cut)
        self.assertEqual(text, "line one")


class ConfigTests(unittest.TestCase):
    def test_repo_settings_load(self):
        s = config.load_settings(ROOT)
        self.assertIn(s.llm.provider, ("fake", "ollama", "openai_compat", "gemini", "anthropic"))
        self.assertIn("anthropic", s.llm.providers)
        crit = config.load_criteria(s)
        self.assertIn(Remote.REMOTE, crit.allowed_remote)

    def test_example_profile_is_valid(self):
        with open(ROOT / "config" / "profile.example.toml", "rb") as f:
            profile = from_dict(Profile, tomllib.load(f))
        ids = list(profile.bullet_index())
        self.assertEqual(len(ids), len(set(ids)), "bullet ids must be unique")
        self.assertEqual(len(profile.version_hash()), 16)

    def test_dotenv_never_overrides_real_env(self):
        with tempfile.TemporaryDirectory() as d:
            env = Path(d) / ".env"
            env.write_text("# comment\nJA_TEST_A=from_file\nJA_TEST_B='quoted'\n")
            with mock.patch.dict(os.environ, {"JA_TEST_A": "real"}, clear=False):
                config.load_dotenv(env)
                self.assertEqual(os.environ["JA_TEST_A"], "real")
                self.assertEqual(os.environ["JA_TEST_B"], "quoted")
                self.assertEqual(config.secret("JA_TEST_B"), "quoted")
                self.assertIsNone(config.secret(""))
            os.environ.pop("JA_TEST_B", None)


if __name__ == "__main__":
    unittest.main()


class DescriptionKeptTests(unittest.TestCase):
    """A listing-only re-fetch must not erase a description that was fetched earlier."""

    def setUp(self):
        self.db = Database(":memory:")
        self.addCleanup(self.db.close)
        self.db.upsert_company(Company(company_id="acme", name="Acme"))

    def test_empty_refetch_keeps_the_stored_text(self):
        job = _job(1)
        self.db.upsert_seen_jobs([job])
        self.db.set_description(job.job_id, "Real posting text") if hasattr(self.db, "set_description") else \
            self.db.upsert_seen_jobs([_with_text(job, "Real posting text")])
        self.db.upsert_seen_jobs([job])  # the next fetch returns no description
        self.assertEqual(self.db.get_job(job.job_id).job.description_text, "Real posting text")

    def test_a_new_description_replaces_the_old_one(self):
        job = _job(2)
        self.db.upsert_seen_jobs([_with_text(job, "old text")])
        self.db.upsert_seen_jobs([_with_text(job, "new text")])
        self.assertEqual(self.db.get_job(job.job_id).job.description_text, "new text")


def _with_text(job: Job, text: str) -> Job:
    from dataclasses import replace as _replace
    return _replace(job, description_text=text)
