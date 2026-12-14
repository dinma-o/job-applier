"""`score --rescore`: re-score jobs scored under an older prompt version."""

from __future__ import annotations

import json
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path

from job_applier.db import Database
from job_applier.llm.cache import LLMCache
from job_applier.llm.client import LLMClient
from job_applier.llm.providers.fake import FakeProvider
from job_applier.llm.ratelimit import RateLimiter
from job_applier.models import Company, Criteria, Stage, Tier
from job_applier.scoring import prompts, scorer
from tests.test_scoring import load_profile, make_job

_REQ = {"required": True, "evidence": "e", "dealbreaker": False}
FIT = {"requirements": [
    {"requirement": "C# services", "status": "met", "evidence_bullet_ids": ["northwind-1"], **_REQ},
    {"requirement": "Docker", "status": "met", "evidence_bullet_ids": ["northwind-1"], **_REQ}],
    "summary": "s", "red_flags": []}
STRETCH = {"requirements": [
    {"requirement": "C# services", "status": "met", "evidence_bullet_ids": ["northwind-1"], **_REQ},
    {"requirement": "Go", "status": "gap", "evidence_bullet_ids": [], **_REQ}],
    "summary": "s", "red_flags": []}


class RescoreTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.d = Path(self.tmp.name)
        self.profile = load_profile()
        self.crit = Criteria()
        self.db = Database(":memory:")
        self.db.upsert_company(Company(company_id="acme", name="Acme", priority="A"))

    def llm(self, replies, rpd=1000, budget="b.json"):
        if isinstance(replies, dict):
            replies = [replies] * 50
        it = iter(replies)
        self.provider = FakeProvider(responder=lambda r: json.dumps(next(it)))
        return LLMClient(self.provider, LLMCache(self.d / "c.sqlite"), RateLimiter(1000, rpd, self.d / budget),
                         self.d / "u.jsonl", sleep=lambda s: None)

    def seed(self, n, *, version="score-v1", stage=None, tier=Tier.FIT, pct=0.9):
        job = make_job(job_id=f"acme:greenhouse:{n}")
        self.db.upsert_seen_jobs([job], now="2026-01-01T00:00:00+00:00")
        res = scorer.score_job(self.llm(FIT), job, None, self.profile, self.crit, max_input_chars=10000)
        res = replace(res, prompt_version=version, tier=tier, match_pct=pct)
        self.db.save_score(res)
        if stage:
            self.db.set_stage(job.job_id, stage)
        return job.job_id

    def run_rescore(self, llm, **kw):
        return scorer.rescore_stale(self.db, llm, self.profile, self.crit, max_input_chars=10000, **kw)

    def test_fit_becomes_stretch_and_reports_drop(self):
        jid = self.seed(1)
        r = self.run_rescore(self.llm(STRETCH))
        s = self.db.get_job(jid)
        self.assertEqual(s.tier, Tier.STRETCH)
        self.assertEqual(json.loads(s.score_json)["prompt_version"], prompts.SCORE_VERSION)
        self.assertEqual((r.rescored, len(r.tier_changed), len(r.dropped)), (1, 1, 1))
        d = r.dropped[0]
        self.assertEqual((d.old_tier, d.new_tier, d.old_pct, d.new_pct), ("fit", "stretch", 0.9, 0.5))

    def test_user_decisions_survive(self):
        skipped = self.seed(1, stage=Stage.SKIPPED)
        short = self.seed(2, stage=Stage.SHORTLISTED)
        self.run_rescore(self.llm(STRETCH))
        # skipped is not a rescore stage at all; shortlisted is re-scored but stays shortlisted
        self.assertEqual(self.db.get_job(skipped).stage, Stage.SKIPPED)
        self.assertEqual(json.loads(self.db.get_job(skipped).score_json)["prompt_version"], "score-v1")
        self.assertEqual(self.db.get_job(short).stage, Stage.SHORTLISTED)
        self.assertEqual(self.db.get_job(short).tier, Tier.STRETCH)

    def test_skipped_stage_kept_by_save_score(self):
        jid = self.seed(1, stage=Stage.SKIPPED)
        res = scorer.score_job(self.llm(STRETCH), make_job(job_id=jid), None, self.profile, self.crit,
                               max_input_chars=10000)
        self.db.save_score(res)
        self.assertEqual(self.db.get_job(jid).stage, Stage.SKIPPED)

    def test_dry_run_makes_no_calls(self):
        for n in (1, 2, 3):
            self.seed(n)
        llm = self.llm(FIT)
        before = len(self.provider.calls)
        r = self.run_rescore(llm, dry_run=True)
        self.assertEqual(len(self.provider.calls), before)
        self.assertEqual((r.candidates, r.selected, r.est_calls), (3, 3, (3, 9)))
        r = self.run_rescore(None, dry_run=True)
        self.assertEqual(r.selected, 3)

    def test_limit_honoured_best_first(self):
        a = self.seed(1, pct=0.6, tier=Tier.STRETCH)
        b = self.seed(2, pct=0.95)
        self.seed(3, pct=0.7)
        r = self.run_rescore(self.llm(FIT), limit=2)
        self.assertEqual((r.rescored, r.deferred), (2, 1))
        self.assertEqual(r.changes[0].job_id, b)
        self.assertEqual(json.loads(self.db.get_job(a).score_json)["prompt_version"], "score-v1")
        r = self.run_rescore(self.llm(FIT), max_per_run=1, limit=5)
        self.assertEqual(r.selected, 1)

    def test_current_version_and_skip_tier_not_rescored(self):
        self.seed(1, version=prompts.SCORE_VERSION)
        self.seed(2, tier=Tier.SKIP, pct=0.1)
        llm = self.llm(FIT)
        before = len(self.provider.calls)
        r = self.run_rescore(llm)
        self.assertEqual((r.candidates, len(self.provider.calls)), (0, before))

    def test_tier_filter(self):
        self.seed(1)
        self.seed(2, tier=Tier.STRETCH, pct=0.6)
        r = self.run_rescore(self.llm(FIT), tiers=("stretch",))
        self.assertEqual([c.old_tier for c in r.changes], ["stretch"])

    def test_one_failure_does_not_stop_the_rest(self):
        a, b, c = self.seed(1, pct=0.9), self.seed(2, pct=0.8), self.seed(3, pct=0.7)
        bad = {"summary": "s", "red_flags": []}
        # job a: 3 invalid replies (1 + 2 repairs) -> unscored; b and c succeed
        r = self.run_rescore(self.llm([bad, bad, bad, STRETCH, STRETCH]))
        self.assertEqual([f[0] for f in r.failed], [a])
        self.assertEqual(r.rescored, 2)
        self.assertEqual(json.loads(self.db.get_job(a).score_json)["prompt_version"], "score-v1")
        self.assertEqual(self.db.get_job(a).tier, Tier.FIT)  # old score kept

    def test_budget_exhaustion_stops(self):
        self.seed(1)
        self.seed(2)
        r = self.run_rescore(self.llm(FIT, rpd=1, budget="fresh.json"))
        self.assertEqual(r.rescored, 1)
        self.assertIn("budget", r.stopped_reason)


if __name__ == "__main__":
    unittest.main()
