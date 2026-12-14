"""Scoring recovery and calibration: invalid-JSON retries, unscored outcome, MET evidence checks."""

from __future__ import annotations

import json
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path

from job_applier.db import Database
from job_applier.llm.base import LLMBadOutput
from job_applier.llm.cache import LLMCache
from job_applier.llm.client import LLMClient
from job_applier.llm.providers.fake import FakeProvider
from job_applier.llm.ratelimit import RateLimiter
from job_applier.models import Company, Criteria, ReqStatus, Stage, Tier
from job_applier.scoring import prompts, scorer
from job_applier.scoring.tier import compute_tier
from tests.test_scoring import assess, load_profile, make_job, req

GOOD = {
    "requirements": [
        {"requirement": "C# services", "required": True, "status": "met",
         "evidence_bullet_ids": ["northwind-1"], "evidence": "e", "dealbreaker": False},
    ],
    "summary": "s", "red_flags": [],
}
MISSING_REQS = {"summary": "s", "red_flags": []}  # the production failure shape


class RecoveryBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        d = Path(self.tmp.name)
        self.cache = LLMCache(d / "cache.sqlite")
        self.budget = d / "budget.json"
        self.profile = load_profile()

    def client(self, replies, rpd=1000):
        it = iter(replies)
        self.provider = FakeProvider(responder=lambda r: json.dumps(next(it)))
        limiter = RateLimiter(1000, rpd, self.budget)
        return LLMClient(self.provider, self.cache, limiter, Path(self.tmp.name) / "u.jsonl", sleep=lambda s: None)

    def spent(self):
        return json.loads(self.budget.read_text())["count"] if self.budget.exists() else 0

    def score(self, llm, job=None):
        return scorer.score_job(llm, job or make_job(), None, self.profile, Criteria(), max_input_chars=10000)


class RetryTests(RecoveryBase):
    def test_one_bad_reply_then_good(self):
        r = self.score(self.client([MISSING_REQS, GOOD]))
        self.assertEqual(r.tier, Tier.FIT)
        self.assertEqual(len(self.provider.calls), 2)
        fb = self.provider.calls[1].messages[-1].content
        self.assertIn("failed validation", fb)
        self.assertIn("$.requirements", fb)
        self.assertIn("full JSON", fb)

    def test_two_retries_allowed_then_success(self):
        self.score(self.client([MISSING_REQS, MISSING_REQS, GOOD]))
        self.assertEqual(len(self.provider.calls), 3)
        self.assertEqual(self.spent(), 3)  # every retry spends budget

    def test_retries_capped_at_two(self):
        with self.assertRaises(LLMBadOutput):
            self.score(self.client([MISSING_REQS] * 10))
        self.assertEqual(len(self.provider.calls), 3)
        self.assertEqual(self.spent(), 3)

    def test_invalid_reply_never_cached(self):
        c = self.client([MISSING_REQS] * 3 + [GOOD])
        with self.assertRaises(LLMBadOutput):
            self.score(c)
        self.score(c)  # nothing invalid was cached, so the model is asked again
        self.assertEqual(len(self.provider.calls), 4)
        self.score(c)  # the valid reply is cached
        self.assertEqual(len(self.provider.calls), 4)

    def test_budget_cut_off_during_retries_stops_run(self):
        c = self.client([MISSING_REQS] * 10, rpd=2)
        db = Database(":memory:")
        self.addCleanup(db.close)
        db.upsert_company(Company(company_id="acme", name="Acme", priority="A"))
        for i in range(3):
            j = make_job(job_id=f"acme:greenhouse:{i}")
            db.upsert_seen_jobs([j], now="2026-01-01T00:00:00+00:00")
            db.set_stage(j.job_id, Stage.PASSED_FILTER)
        rep = scorer.score_pending(db, c, self.profile, Criteria(), max_input_chars=10000)
        self.assertEqual(len(self.provider.calls), 2)
        self.assertIn("budget", rep.stopped_reason)
        self.assertEqual(rep.scored, 0)


class UnscoredOutcomeTests(RecoveryBase):
    def test_exhausted_retries_leave_job_pending_and_next_run_scores_it(self):
        db = Database(":memory:")
        self.addCleanup(db.close)
        db.upsert_company(Company(company_id="acme", name="Acme", priority="A"))
        j = make_job()
        db.upsert_seen_jobs([j], now="2026-01-01T00:00:00+00:00")
        db.set_stage(j.job_id, Stage.PASSED_FILTER)
        rep = scorer.score_pending(db, self.client([MISSING_REQS] * 3), self.profile, Criteria(), max_input_chars=10000)
        self.assertEqual(rep.scored, 0)
        self.assertEqual(rep.unscored, [j.job_id])
        self.assertIn("unscored, will retry next run", rep.failed[0][1])
        self.assertEqual(db.get_job(j.job_id).stage, Stage.PASSED_FILTER)
        rep2 = scorer.score_pending(db, self.client([GOOD]), self.profile, Criteria(), max_input_chars=10000)
        self.assertEqual(rep2.scored, 1)
        self.assertEqual(db.get_job(j.job_id).stage, Stage.SCORED)


class CalibrationTests(RecoveryBase):
    def no_react_profile(self):
        skills = {k: [s for s in v if s != "React"] for k, v in self.profile.skills.items()}
        return replace(self.profile, skills=skills)

    def test_fabricated_evidence_id_downgraded(self):
        a = assess(req("Kubernetes operators", ids=["ghost-99"]))
        out, notes = scorer.sanitize_assessment(a, self.no_react_profile())
        self.assertEqual(out.requirements[0].status, ReqStatus.GAP)
        self.assertEqual(out.requirements[0].evidence_bullet_ids, [])
        self.assertTrue(any("ghost-99" in n for n in notes))
        self.assertTrue(any("downgraded" in n for n in notes))

    def test_met_with_no_ids_is_partial_when_skill_listed(self):
        out, _ = scorer.sanitize_assessment(assess(req("Docker", ids=[])), self.profile)
        self.assertEqual(out.requirements[0].status, ReqStatus.PARTIAL)

    def test_unevidenced_required_react_lowers_percentage_and_tier(self):
        profile = self.no_react_profile()
        crit = Criteria(fit_threshold=0.8, stretch_threshold=0.5)
        core = [req(t, ids=["northwind-1"]) for t in ("C# services", "REST APIs", "PostgreSQL")]

        def tier_of(*items):
            out, _ = scorer.sanitize_assessment(assess(*items), profile)
            return compute_tier(out, crit)

        before = compute_tier(assess(*core, req("React front-end")), crit)  # old behaviour: trusted MET
        after = tier_of(*core, req("React front-end", ids=[]))  # model claims MET, no evidence
        self.assertEqual((before[0], before[1]), (Tier.FIT, 1.0))
        self.assertAlmostEqual(after[1], 0.75)  # 3 met + 1 gap
        self.assertEqual(after[0], Tier.STRETCH)
        self.assertEqual(after[4], 1)  # counted as a gap


class PromptTests(unittest.TestCase):
    def test_version_bumped_and_rules_present(self):
        self.assertEqual(prompts.SCORE_VERSION, "score-v2")
        s = prompts._SCORE_SYSTEM
        self.assertIn("REQUIRES at least one real bullet ID", s)
        self.assertIn("front-end framework", s)
        self.assertIn("nice-to-have", s)


if __name__ == "__main__":
    unittest.main()
