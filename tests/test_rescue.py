"""Rejected audit, Rescue and rule suggestions (made-up companies only)."""

from __future__ import annotations

import unittest
from datetime import datetime, timezone

from job_applier.db import Database
from job_applier.models import Company, Job, Stage
from job_applier.pipeline import rescue as rs
from job_applier.pipeline.filter import evaluate
from job_applier.pipeline.tailor_queue import eligible, selection_refusal

from .test_muse_rules import NOW, real

EVID = "We use Python, SQL, Linux, Docker and git every day to build services."


class Base(unittest.TestCase):
    def setUp(self):
        self.db = Database(":memory:")
        self.addCleanup(self.db.close)
        self.db.upsert_company(Company(company_id="acme", name="Acme Test Co"))
        self.crit = real()

    def add(self, title, desc=EVID, loc="Toronto, ON", sid=None):
        sid = sid or title
        j = Job(Job.make_id("acme", "x", sid), "acme", "x", sid, title, location=loc, url="https://example.invalid/" + sid.replace(" ", "-"),
                description_text=desc)
        self.db.upsert_seen_jobs([j])
        stage, reason = evaluate(j, self.crit, now=NOW)
        self.db.set_stage(j.job_id, stage, filter_reason=reason)
        return j


class AuditTests(Base):
    def test_groups_by_live_code_and_flags_stale(self):
        j = self.add("Senior Account Representative")
        self.db.set_stage(j.job_id, Stage.FILTERED_OUT, filter_reason="title has none of the include terms")  # old label
        self.add("Warehouse Associate")
        rep = rs.rejected_groups(self.db, self.crit, now=NOW)
        codes = {g.code: g for g in rep.groups}
        self.assertIn("TITLE_EXCLUDED", codes)
        self.assertEqual(codes["TITLE_EXCLUDED"].phrases[0][0], "senior")
        self.assertEqual(rep.stale, 1)
        self.assertTrue(codes["TITLE_EXCLUDED"].roles[0].stale)

    def test_window_and_now_passing(self):
        j = self.add("Warehouse Associate")
        self.db.set_stage(self.add("Backend Developer").job_id, Stage.FILTERED_OUT, filter_reason="title has none of the include terms")
        since = datetime(2100, 1, 1, tzinfo=timezone.utc)
        self.assertEqual(rs.rejected_groups(self.db, self.crit, since=since, now=NOW).total, 0)
        rep = rs.rejected_groups(self.db, self.crit, now=NOW)
        self.assertEqual(len(rep.now_pass), 1)
        self.assertEqual(rep.total, 1)
        self.assertIsNotNone(j)

    def test_sample_is_deterministic(self):
        for i in range(12):
            self.add(f"Warehouse Associate {i}")
        roles = rs.rejected_groups(self.db, self.crit, now=NOW).groups[0].roles
        a = [r.job_id for r in rs.sample(roles, 5, "2026-12-26")]
        b = [r.job_id for r in rs.sample(list(reversed(roles)), 5, "2026-12-26")]
        self.assertEqual(a, b)


class RescueTests(Base):
    def test_rescue_moves_records_and_survives(self):
        j = self.add("Gadget Wrangler", sid="gw")
        self.assertEqual(self.db.get_job(j.job_id).stage, Stage.FILTERED_OUT)
        res = rs.rescue(self.db, j.job_id, "looks fine", criteria=self.crit, now=NOW)
        self.assertTrue(res.ok, res.message)
        st = self.db.get_job(j.job_id)
        self.assertEqual(st.stage, Stage.PASSED_FILTER)
        self.assertTrue(st.filter_reason.startswith("forced: rescued by you"))
        self.assertEqual(st.filter_code, "FORCED")
        self.assertTrue(rs.is_rescued(self.db, j.job_id))
        self.assertEqual(self.db.list_rescues()[0]["code"], "TITLE_NOT_INCLUDED")
        self.assertTrue(rs.rescue(self.db, j.job_id, criteria=self.crit).already)  # idempotent
        self.assertEqual(len(self.db.list_rescues()), 1)

    def test_rescued_job_can_be_picked_and_listed(self):
        j = self.add("Gadget Wrangler", sid="gw")
        self.assertEqual(eligible(self.db, self.crit, log_skips=False), [])
        rs.rescue(self.db, j.job_id, criteria=self.crit, now=NOW)
        self.assertEqual([s.job.job_id for s in eligible(self.db, self.crit, log_skips=False)], [j.job_id])
        self.assertEqual(selection_refusal(self.db, self.db.get_job(j.job_id), self.crit, 3), "")

    def test_years_rule_still_refuses_after_rescue(self):
        j = self.add("Gadget Wrangler", desc=EVID + " Requires 8 years of experience.", sid="gw8")
        res = rs.rescue(self.db, j.job_id, criteria=self.crit, now=NOW)
        self.assertFalse(res.ok)
        self.assertFalse(rs.is_rescued(self.db, j.job_id))
        self.assertEqual(self.db.get_job(j.job_id).stage, Stage.FILTERED_OUT)
        # forced past the check (rescue row written directly): the pick still refuses on years
        self.db.add_rescue(j.job_id, code="TITLE_NOT_INCLUDED")
        self.db.set_stage(j.job_id, Stage.PASSED_FILTER, filter_reason=rs.rescued_reason("TITLE_NOT_INCLUDED"))
        self.assertIn("years", selection_refusal(self.db, self.db.get_job(j.job_id), self.crit, 3))

    def test_non_canada_and_no_description_cases(self):
        far = self.add("Gadget Wrangler", loc="Berlin, Germany", sid="far")
        self.assertFalse(rs.rescue(self.db, far.job_id, criteria=self.crit, now=NOW).ok)
        nod = self.add("Gadget Wrangler", desc="", sid="nod")
        self.assertTrue(rs.rescue(self.db, nod.job_id, criteria=self.crit, now=NOW).ok)
        self.assertIn("no job description", selection_refusal(self.db, self.db.get_job(nod.job_id), self.crit, 3))

    def test_not_rejected_or_missing(self):
        ok = self.add("Backend Developer")
        self.assertFalse(rs.rescue(self.db, ok.job_id, criteria=self.crit).ok)
        self.assertFalse(rs.rescue(self.db, "nope").ok)


class SuggestTests(Base):
    def test_suggests_and_never_writes(self):
        for i, t in enumerate(("Gizmo Wrangler", "Senior Gizmo Wrangler Lead", "Widget Gizmo Wrangler II")):
            self.db.add_rescue(f"j{i}", code="TITLE_NOT_INCLUDED", title=t)
        for i in range(2):
            self.db.add_rescue(f"e{i}", code="TITLE_EXCLUDED", phrase="industrial", title=f"Industrial Software {i}")
        before = self.db.list_rescues()
        out = rs.suggest_rule_changes(self.db, self.crit)
        kinds = {(s.kind, s.term) for s in out}
        self.assertIn(("add_include", "gizmo wrangler"), kinds)
        self.assertIn(("narrow_exclude", "industrial"), kinds)
        self.assertEqual(before, self.db.list_rescues())
        self.assertEqual(rs.suggest_rule_changes(self.db, self.crit, min_count=9), [])


if __name__ == "__main__":
    unittest.main()
