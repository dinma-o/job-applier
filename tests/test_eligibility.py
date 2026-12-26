"""Experience limit and the choice of jobs to apply to (FIT and STRETCH, no per-employer cap)."""

from __future__ import annotations

import dataclasses
import unittest

from job_applier.autoapply import select_jobs
from job_applier.config import Settings
from job_applier.db import Database
from job_applier.models import Company, Criteria, Job, ScoreAssessment, ScoreResult, Stage, Tier
from job_applier.pipeline.filter import check_description, required_years


class RequiredYearsTests(unittest.TestCase):
    def test_obvious_requirements(self):
        for text, years in (
            ("You have 8+ years of experience building services", 8),
            ("Minimum 5 years of professional experience in Java", 5),
            ("3-5 years of relevant experience", 3),
            ("at least 4 years' experience with distributed systems", 4),
            ("1 year of experience with Python", 1),
            ("0-2 years of experience", 0),
            ("New grads welcome. No experience required.", 0),
            ("", 0),
        ):
            with self.subTest(text=text):
                self.assertEqual(required_years(text).effective, years)

    def test_largest_requirement_wins(self):
        self.assertEqual(required_years("2+ years of experience with Python. 6+ years of experience leading teams.").effective, 6)

    def test_optional_and_company_years_are_ignored(self):
        for text in (
            "5+ years of experience is a plus",
            "Preferred: 7+ years of experience with Kubernetes",
            "10+ years of experience preferred",
            "We have over 20 years of experience in the industry",
            "Our company brings 30 years of experience to logistics",
        ):
            with self.subTest(text=text):
                self.assertEqual(required_years(text).effective, 0)

    def test_required_beside_preferred(self):
        self.assertEqual(required_years("2 years of experience required; 5+ years of experience preferred").effective, 2)


class CheckDescriptionTests(unittest.TestCase):
    def job(self, text):
        return Job("j", "c", "greenhouse", "1", "Engineer", description_text=text)

    def test_limit_rejects_too_senior_but_allows_a_stretch(self):
        crit = Criteria(max_required_years=3)
        ok, reason = check_description(self.job("8+ years of experience required"), crit)
        self.assertFalse(ok)
        self.assertIn("8+ years", reason)
        self.assertTrue(check_description(self.job("3 years of experience with APIs"), crit)[0])  # a reach is fine
        self.assertFalse(check_description(self.job("4 years of experience with APIs"), crit)[0])

    def test_zero_turns_it_off(self):
        self.assertTrue(check_description(self.job("12+ years of experience"), Criteria())[0])

    def test_no_description_passes(self):
        self.assertTrue(check_description(self.job(""), Criteria(max_required_years=3))[0])


class SelectJobsTests(unittest.TestCase):
    def setUp(self):
        self.db = Database(":memory:")
        self.addCleanup(self.db.close)
        self.settings = Settings.__new__(Settings)  # only .auto is read
        from job_applier.config import AutoSettings
        self.settings.auto = AutoSettings()

    def add(self, n, tier, pct, text="Build services. 1 year of experience.", company="acme"):
        job = Job(Job.make_id(company, "greenhouse", str(n)), company, "greenhouse", str(n), f"Engineer {n}",
                  description_text=text)
        self.db.upsert_company(Company(company_id=company, name=company))
        self.db.upsert_seen_jobs([job])
        self.db.set_stage(job.job_id, Stage.PASSED_FILTER)
        self.db.save_score(ScoreResult(job.job_id, ScoreAssessment([], "", []), tier, pct, 1, 0, 0, "m", "v", "h"))
        return job

    def pick(self, **kw):
        return [s.job.title for s in select_jobs(self.db, self.settings, min_match=0.8, limit=50, **kw)]

    def test_fit_first_then_stretch_and_skip_is_never_chosen(self):
        self.add(1, Tier.STRETCH, 0.7)
        self.add(2, Tier.FIT, 0.85)
        self.add(3, Tier.SKIP, 0.9)
        self.add(4, Tier.FIT, 0.95)
        self.assertEqual(self.pick(), ["Engineer 4", "Engineer 2", "Engineer 1"])

    def test_no_cap_per_employer(self):
        for n in range(1, 6):
            self.add(n, Tier.FIT, 0.9, company="stripe")
        self.assertEqual(len(self.pick()), 5)

    def test_stretch_can_be_turned_off_and_has_its_own_minimum(self):
        self.add(1, Tier.STRETCH, 0.55)
        self.add(2, Tier.STRETCH, 0.4)
        self.assertEqual(self.pick(), ["Engineer 1"])
        self.settings.auto = dataclasses.replace(self.settings.auto, include_stretch=False)
        self.assertEqual(self.pick(), [])

    def test_too_senior_postings_are_left_out(self):
        self.add(1, Tier.STRETCH, 0.7, text="8+ years of experience required")
        self.add(2, Tier.STRETCH, 0.7, text="2 years of experience")
        self.assertEqual(self.pick(max_years=3), ["Engineer 2"])
        self.assertEqual(len(self.pick()), 2)  # limit off


if __name__ == "__main__":
    unittest.main()
