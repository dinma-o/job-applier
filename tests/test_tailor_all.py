"""Score-gate-off tailoring: eligibility, order, pace, wording. No network, no model calls (fakes only)."""

from __future__ import annotations

import os
import tempfile
import unittest
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from job_applier import autoapply, cli, dashboard, digest
from job_applier.config import PaceSettings, ScoringSettings, Settings
from job_applier.db import Database
from job_applier.models import Company, Criteria, Job, QueueStatus, Stage, Tier
from job_applier.pipeline import tailor_queue as tq

NOW = datetime(2026, 12, 17, 12, 0, tzinfo=timezone.utc)
CRIT = Criteria(title_include=["engineer"], title_exclude=["senior"])


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.db = Database(":memory:")
        self.addCleanup(self.db.close)
        self.db.upsert_company(Company(company_id="acme", name="Acme", priority="B"))
        self.db.upsert_company(Company(company_id="exampleton", name="Exampleton", priority="A"))
        self.settings = Settings(root=self.root, scoring=ScoringSettings(gate=False, enabled=False),
                                 pace=PaceSettings(max_tailored_per_day=40, max_queued_unreviewed=120))
        self.n = 0

    def add(self, title="Software Engineer", company="acme", stage=Stage.PASSED_FILTER, desc="Build things.",
            tier=None, pct=None, posted="", first_seen="2026-12-10T00:00:00+00:00"):
        self.n += 1
        j = Job(Job.make_id(company, "greenhouse", str(self.n)), company, "greenhouse", str(self.n), title,
                location="Toronto, ON", description_text=desc, posted_at=posted)
        self.db.upsert_seen_jobs([j], now=first_seen)
        self.db.conn.execute("UPDATE jobs SET stage=?, tier=?, match_pct=? WHERE job_id=?",
                             (stage.value, tier.value if tier else None, pct, j.job_id))
        self.db.conn.commit()
        return j

    def packet(self, job, day=None):
        f = self.root / f"{self.n}-{job.job_id.replace(':', '_')}.json"
        f.write_text("{}")
        if day:
            ts = datetime(day.year, day.month, day.day, 12).timestamp()
            os.utime(f, (ts, ts))
        self.db.set_packet_path(job.job_id, str(f))
        return f

    def select(self, **kw):
        kw.setdefault("limit", 100)
        return autoapply.select_jobs(self.db, self.settings, min_match=0.8, criteria=CRIT, **kw)

    def ids(self, states):
        return [s.job.job_id for s in states]


class EligibilityTests(Base):
    def test_unscored_passed_filter_is_eligible_when_gate_off(self):
        j = self.add()
        self.assertEqual(self.ids(self.select()), [j.job_id])

    def test_gate_on_is_unchanged(self):
        self.settings.scoring = ScoringSettings(gate=True)
        self.add()  # unscored: not eligible under the gate
        fit = self.add(stage=Stage.SCORED, tier=Tier.FIT, pct=0.9)
        skip = self.add(stage=Stage.SCORED, tier=Tier.SKIP, pct=0.2)
        self.assertEqual(self.ids(self.select()), [fit.job_id])
        self.assertNotIn(skip.job_id, self.ids(self.select()))

    def test_gate_off_does_not_exclude_by_tier(self):
        skip = self.add(stage=Stage.SCORED, tier=Tier.SKIP, pct=0.1)
        self.assertEqual(self.ids(self.select()), [skip.job_id])

    def test_no_description_is_skipped(self):
        self.add(desc="")
        self.assertEqual(self.select(), [])

    def test_rule_excluded_never_tailored_even_if_forced_to_fit(self):
        bad = self.add(title="Senior Software Engineer", stage=Stage.SCORED, tier=Tier.FIT, pct=0.99)
        wrong = self.add(title="Office Manager", stage=Stage.SHORTLISTED, tier=Tier.FIT, pct=0.99)
        yrs = self.add(desc="Requires 9+ years of experience.")
        crit = Criteria(title_include=["engineer"], title_exclude=["senior"], max_required_years=5)
        got = autoapply.select_jobs(self.db, self.settings, min_match=0.8, limit=50, criteria=crit,
                                    max_years=5)
        self.assertEqual(got, [])

    def test_filtered_out_and_skipped_stages_excluded(self):
        self.add(stage=Stage.FILTERED_OUT)
        self.add(stage=Stage.SKIPPED)
        self.add(stage=Stage.APPLIED)
        self.assertEqual(self.select(), [])


class OrderTests(Base):
    def test_scored_first_then_unscored_newest_then_priority(self):
        old = self.add(first_seen="2026-12-01T00:00:00+00:00")
        new = self.add(first_seen="2026-12-15T00:00:00+00:00")
        low = self.add(stage=Stage.SCORED, tier=Tier.STRETCH, pct=0.55)
        high = self.add(stage=Stage.SCORED, tier=Tier.FIT, pct=0.9)
        tie_b = self.add(company="acme", first_seen="2026-12-16T05:00:00+00:00")
        tie_a = self.add(company="exampleton", first_seen="2026-12-16T01:00:00+00:00")
        self.assertEqual(self.ids(self.select()),
                         [j.job_id for j in (high, low, tie_a, tie_b, new, old)])

    def test_posted_date_preferred_over_first_seen(self):
        a = self.add(posted="2026-12-16", first_seen="2026-12-01T00:00:00+00:00")
        b = self.add(first_seen="2026-12-12T00:00:00+00:00")
        self.assertEqual(self.ids(self.select()), [a.job_id, b.job_id])


class PaceTests(Base):
    def test_daily_cap_limits_new_tailoring_only(self):
        self.settings.pace = PaceSettings(max_tailored_per_day=2, max_queued_unreviewed=120)
        done = self.add()
        self.packet(done, date.today())  # tailored today: uses one of the two
        self.db.set_queue(done.job_id, QueueStatus.READY_TO_REVIEW)
        fresh = [self.add(first_seen=f"2026-12-1{i}T00:00:00+00:00") for i in range(1, 5)]
        got = self.select()
        self.assertEqual(len(got), 1)
        self.assertEqual(got[0].job.job_id, fresh[-1].job_id)  # newest first
        self.assertEqual(tq.pace(self.db, self.settings).tailored_today, 1)

    def test_packets_from_earlier_days_do_not_count(self):
        self.settings.pace = PaceSettings(max_tailored_per_day=1, max_queued_unreviewed=120)
        old = self.add()
        self.packet(old, date.today() - timedelta(days=3))
        self.db.set_queue(old.job_id, QueueStatus.SUBMITTED)
        new = self.add()
        self.assertEqual(self.ids(self.select()), [new.job_id])

    def test_backlog_pause(self):
        self.settings.pace = PaceSettings(max_tailored_per_day=40, max_queued_unreviewed=2)
        for _ in range(2):
            w = self.add()
            self.db.set_queue(w.job_id, QueueStatus.NEEDS_HUMAN)
        self.add()
        self.assertEqual(self.select(), [])
        pc = tq.pace(self.db, self.settings)
        self.assertTrue(pc.paused)
        self.assertEqual(pc.line(), "paused: 2 waiting for you")

    def test_not_paused_below_limit(self):
        self.settings.pace = PaceSettings(max_tailored_per_day=40, max_queued_unreviewed=3)
        w = self.add()
        self.db.set_queue(w.job_id, QueueStatus.READY_TO_REVIEW)
        new = self.add()
        self.assertEqual(self.ids(self.select()), [new.job_id])

    def test_already_queued_never_redone_and_tailored_is_reused(self):
        queued = self.add()
        self.packet(queued)
        self.db.set_queue(queued.job_id, QueueStatus.FAILED)
        tailored = self.add()
        self.packet(tailored, date.today() - timedelta(days=1))
        got = self.select()
        self.assertEqual(self.ids(got), [tailored.job_id])  # queued skipped; tailored returned to be queued
        self.assertEqual(tq.label_of(self.db, self.db.get_job(queued.job_id)), "queued")
        self.assertEqual(tq.label_of(self.db, self.db.get_job(tailored.job_id)), "tailored")

    def test_tailored_unqueued_job_does_not_use_the_cap(self):
        self.settings.pace = PaceSettings(max_tailored_per_day=1, max_queued_unreviewed=120)
        t = self.add(first_seen="2026-12-01T00:00:00+00:00")
        self.packet(t, date.today() - timedelta(days=1))
        n = self.add()
        self.assertEqual(set(self.ids(self.select())), {t.job_id, n.job_id})

    def test_label_ready(self):
        j = self.add()
        self.assertEqual(tq.label_of(self.db, self.db.get_job(j.job_id)), "ready to tailor")


class ScoringSkippedTests(Base):
    def test_daily_scoring_makes_no_model_call_when_disabled(self):
        self.add()
        ctx = SimpleNamespace(settings=self.settings, db=self.db, http=lambda: None, args=SimpleNamespace(score_limit=None),
                              llm=mock.Mock(side_effect=AssertionError("model used")))
        extra: list = []
        with mock.patch.object(cli, "_run_score", side_effect=AssertionError("scored")), \
                mock.patch("job_applier.pipeline.ingest.enrich_missing", return_value=(0, 0)):
            cli._run_daily_score(ctx, extra)
        ctx.llm.assert_not_called()
        self.assertEqual(extra[0][0], "Job descriptions")

    def test_daily_scoring_still_runs_when_enabled(self):
        self.settings.scoring = ScoringSettings(gate=False, enabled=True)
        ctx = SimpleNamespace(settings=self.settings, db=self.db, args=SimpleNamespace(score_limit=None))
        report = SimpleNamespace(stopped_reason="")
        with mock.patch.object(cli, "_run_score", return_value=report) as rs, \
                mock.patch.object(cli, "_print_score_report"):
            cli._run_daily_score(ctx, [])
        rs.assert_called_once()


class WordingTests(Base):
    def test_summary_text(self):
        c = {"passed_rules": 7, "tailored_today": 3, "waiting": 5, "paused": False}
        self.assertEqual(tq.summary_text(c), "7 passed rules, 3 tailored today, 5 waiting for you")
        c.update(paused=True, waiting=120)
        self.assertIn("paused: 120 waiting for you", tq.summary_text(c))

    def test_counts(self):
        self.add()
        self.add(title="Senior Engineer")
        c = tq.counts(self.db, self.settings, CRIT)
        self.assertEqual((c["passed_rules"], c["ready_to_tailor"], c["tailored_today"], c["waiting"]), (1, 1, 0, 0))

    def test_dashboard_wording_and_tier_still_visible(self):
        self.add(stage=Stage.SCORED, tier=Tier.FIT, pct=0.9, first_seen="2026-12-17T11:00:00+00:00")
        pace = tq.counts(self.db, self.settings, CRIT)
        html, d = dashboard.build_dashboard_html(self.db, now=NOW, pace=pace)
        self.assertIn("passed rules", html)
        self.assertIn("tailored today", html)
        self.assertIn("waiting for you", html)
        self.assertIn("passed rules", dashboard.summary_of(d))
        old_html = dashboard.build_dashboard_html(self.db, now=NOW)[0]
        self.assertNotIn("tailored today", old_html)

    def test_digest_wording_and_status_alert(self):
        j = self.add(stage=Stage.SCORED, tier=Tier.FIT, pct=0.9)
        self.db.conn.execute("UPDATE jobs SET first_seen='2026-12-17T00:00:00+00:00' WHERE job_id=?", (j.job_id,))
        self.db.conn.commit()
        pace = tq.counts(self.db, self.settings, CRIT)
        text = digest.build_digest(self.db, since="2026-12-16T00:00:00+00:00", today="2026-12-17", pace=pace)
        self.assertIn("## Tailoring", text)
        self.assertIn("1 passed rules", text)
        self.assertIn("### Fit", text)  # tier labels stay visible when present
        self.settings.notify = SimpleNamespace(enabled=True, macos_notification=False, status_file="status.md")
        digest.notify_local(self.settings, text, "2026-12-17", self.root / "d.md")
        status = (self.root / "status.md").read_text()
        self.assertIn("passed rules", status.splitlines()[2])
        self.assertIn("Fit", status.splitlines()[2])

    def test_digest_unchanged_without_pace(self):
        text = digest.build_digest(self.db, since="2026-12-16T00:00:00+00:00", today="2026-12-17")
        self.assertNotIn("## Tailoring", text)
        self.assertIn("## Top matches", text)


if __name__ == "__main__":
    unittest.main()
