"""Fixes from live end-to-end runs: LLM retry cap, cover fallback, manual reasons, location/student/consent mapping.
Fake data only; no real model or network."""

from __future__ import annotations

import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

from job_applier.apply.fields import FormField, FormSnapshot
from job_applier.apply.mapper import build_plan
from job_applier.llm.base import LLMRateLimited, LLMRequest, LLMResponse
from job_applier.llm.cache import LLMCache
from job_applier.llm.client import LLMClient
from job_applier.llm.ratelimit import RateLimiter
from job_applier.models import Company, Experience, Job, Profile
from job_applier.packet.critique import improve_packet


class AlwaysLimited:
    name, model, is_local = "fake", "m", True

    def __init__(self):
        self.calls = 0

    def complete(self, req: LLMRequest) -> LLMResponse:
        self.calls += 1
        raise LLMRateLimited("429", 30)


class RetryCapTests(unittest.TestCase):
    def test_total_retry_time_is_capped(self):
        with tempfile.TemporaryDirectory() as d:
            now = [0.0]
            slept: list[float] = []

            def sleep(s):
                slept.append(s)
                now[0] += s

            prov = AlwaysLimited()
            client = LLMClient(prov, LLMCache(Path(d) / "c.sqlite"), RateLimiter(0, 1000, Path(d) / "b.json"),
                               Path(d) / "u.jsonl", max_rate_limit_retries=50, sleep=sleep,
                               clock=lambda: now[0], max_retry_seconds=90)
            with self.assertRaises(LLMRateLimited):
                client.call_text(task="packet.cover", prompt_version="1", system="s", user="u", cache_parts=[])
            self.assertLessEqual(sum(slept), 90)
            self.assertLess(prov.calls, 10)

    def test_improve_loop_survives_rate_limit(self):
        from job_applier.packet.critique import Critique
        calls = []

        def gen(fb):
            calls.append(fb)
            if fb:
                raise LLMRateLimited("429")
            return Path("/tmp/x/packet.json")

        path, hist = improve_packet(
            generate=gen, critique=lambda p: Critique(score=3, problems=["p"], feedback="fix it"),
            max_rounds=2, min_score=8)
        self.assertEqual(path, Path("/tmp/x/packet.json"))
        self.assertEqual(len(hist), 1)


def _profile(fixed=None, end="2099-04", org="Example University") -> Profile:
    return Profile(
        name="Alex Rivera", email="alex.rivera@example.com", phone="+1-555-0100", location="Toronto, ON, Canada",
        experiences=[Experience(id="uni", kind="education", title="BSc", org=org, start="2023-09", end=end),
                     Experience(id="w", kind="work", title="Dev", org="Initech", start="2024-01", end="2024-08")],
        fixed_answers=fixed or {})


def _one(label, kind="text", options=None, *, location="Ottawa, ON", fixed=None, end="2099-04", company="Acme"):
    job = Job(job_id="a:l:1", company_id="acme", source="lever", source_job_id="1", title="Intern",
              location=location, description_text="x")
    f = FormField(selector="#q", kind=kind, label=label, options=options or [], required=True)
    plan = build_plan(FormSnapshot("https://x.test", "Apply", [f]), job=job, company=Company("acme", company),
                      profile=_profile(fixed, end=end), bank=[], llm=None)
    return (plan.fills + plan.manual)[0]


YN = ["Yes", "No"]


class ManualReasonTests(unittest.TestCase):
    def test_every_manual_has_reason(self):
        cases = [
            _one("Resume", "file"),
            _one("I agree to the privacy policy", "checkbox", ["I agree"]),
            _one("What is your GPA?"),
            _one("Why do you want to work here?", "textarea"),
            _one("Which of these describes your favourite colour?", "select", ["Red", "Blue"]),
            _one("Gender", "select", ["Male", "Female"]),
        ]
        for fill in cases:
            self.assertEqual(fill.source, "manual", fill.label)
            self.assertTrue(fill.note.strip(), fill.label)
        self.assertTrue(cases[1].note.startswith("consent: your own tick"))
        self.assertIn("self-ID: decline only", cases[5].note)
        self.assertIn("no profile fact", cases[2].note)
        self.assertIn("needs_model", cases[3].note)


class LocationTests(unittest.TestCase):
    OPTS = ["Toronto, ON", "Ottawa, ON", "Vancouver, BC"]

    def test_matches_job_location(self):
        f = _one("Which location are you applying for?", "select", self.OPTS, location="Ottawa, ON")
        self.assertEqual((f.source, f.value, f.needs_review), ("profile", "Ottawa, ON", True))

    def test_city_only_option(self):
        f = _one("Office locations of interest", "select", ["Toronto", "Ottawa (Kanata)", "Remote"],
                 location="Ottawa, ON")
        self.assertEqual(f.value, "Ottawa (Kanata)")

    def test_miss_and_tie_are_manual(self):
        f = _one("Which location are you applying for?", "select", self.OPTS, location="Calgary, AB")
        self.assertEqual(f.source, "manual")
        self.assertIn("location list: no match", f.note)
        f = _one("Which office are you applying to?", "select", ["Ottawa North", "Ottawa South"], location="Ottawa, ON")
        self.assertEqual(f.source, "manual")
        self.assertIn("location list: no match", f.note)


class StudentConsentTests(unittest.TestCase):
    def test_student_future_end_is_yes(self):
        f = _one("Are you currently a student?", "radio", YN)
        self.assertEqual((f.value, f.needs_review), ("Yes", True))
        f = _one("Are you currently enrolled in a post-secondary program?", "radio", YN)
        self.assertEqual(f.value, "Yes")

    def test_student_past_end_is_no(self):
        f = _one("Are you currently a student?", "radio", YN, end="2020-04")
        self.assertEqual(f.value, "No")

    def test_employed_by_company(self):
        f = _one("Have you ever been employed by Acme?", "radio", YN)
        self.assertEqual((f.value, f.needs_review), ("No", True))
        f = _one("Have you ever been employed by Initech?", "radio", YN, company="Initech")
        self.assertEqual((f.value, f.needs_review), ("Yes", True))

    def test_marketing_and_recording_consent_manual(self):
        f = _one("Would you like to receive updates via WhatsApp or SMS?", "radio", YN)
        self.assertEqual(f.source, "manual")
        self.assertIn("marketing consent: your own choice", f.note)
        f = _one("I consent to the interview being recorded by BrightHire", "checkbox", ["I consent"])
        self.assertEqual(f.source, "manual")
        self.assertIn("consent: your own tick", f.note)


class ReviewFlagTests(unittest.TestCase):
    def test_relocation_textarea_is_flagged(self):
        f = _one("Are you open to relocation? Please explain", "textarea", fixed={"willing_to_relocate": "Yes"})
        self.assertEqual(f.value, "Yes")
        self.assertTrue(f.needs_review)


if __name__ == "__main__":
    unittest.main()
