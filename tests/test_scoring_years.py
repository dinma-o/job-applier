"""A requirement of a few years of experience is a reach, not a dealbreaker (D63)."""

from __future__ import annotations

import unittest
from dataclasses import replace

from job_applier.models import Criteria, ReqStatus, RequirementAssessment, ScoreAssessment, Tier
from job_applier.scoring.scorer import sanitize_assessment
from job_applier.scoring.tier import compute_tier

from tests.test_scoring import load_profile, req as base_req


PROFILE = load_profile()


def req(text, status=ReqStatus.GAP, dealbreaker=True):
    return base_req(text, status=status, dealbreaker=dealbreaker)


class YearsLimitTests(unittest.TestCase):
    def test_within_limit_is_not_a_dealbreaker(self):
        a = ScoreAssessment([req("2+ years of industry software engineering experience"),
                             req("Python", ReqStatus.PARTIAL, False)], "", [])
        clean, notes = sanitize_assessment(a, PROFILE, max_years=3)
        self.assertFalse(clean.requirements[0].dealbreaker)
        self.assertEqual(clean.requirements[0].status, ReqStatus.PARTIAL)
        self.assertTrue(any("not a dealbreaker" in n for n in notes))
        tier, *_ = compute_tier(clean, Criteria())
        self.assertNotEqual(tier, Tier.SKIP)

    def test_range_uses_the_minimum(self):  # A88: "2-6 years" counts as 2, "4-6" as 4
        a = ScoreAssessment([req("2-6 years of experience in a technical role")], "", [])
        clean, _ = sanitize_assessment(a, PROFILE, max_years=3)
        self.assertFalse(clean.requirements[0].dealbreaker)
        a = ScoreAssessment([req("4-6 years of experience in a technical role")], "", [])
        clean, _ = sanitize_assessment(a, PROFILE, max_years=3)
        self.assertTrue(clean.requirements[0].dealbreaker)
        a = ScoreAssessment([req("1-3 years of experience in a technical role")], "", [])
        clean, _ = sanitize_assessment(a, PROFILE, max_years=3)
        self.assertFalse(clean.requirements[0].dealbreaker)

    def test_above_the_limit_stays_a_dealbreaker(self):
        a = ScoreAssessment([req("5+ years of experience with distributed systems")], "", [])
        clean, _ = sanitize_assessment(a, PROFILE, max_years=3)
        self.assertTrue(clean.requirements[0].dealbreaker)
        self.assertEqual(clean.requirements[0].status, ReqStatus.GAP)

    def test_other_dealbreakers_are_untouched(self):
        a = ScoreAssessment([req("Native German speaker")], "", [])
        clean, _ = sanitize_assessment(a, PROFILE, max_years=3)
        self.assertTrue(clean.requirements[0].dealbreaker)

    def test_limit_off_changes_nothing(self):
        a = ScoreAssessment([req("2+ years of industry experience")], "", [])
        clean, _ = sanitize_assessment(a, PROFILE, max_years=0)
        self.assertTrue(clean.requirements[0].dealbreaker)


if __name__ == "__main__":
    unittest.main()
