"""Insights data layer (web/insights_data.py): weekly series, streak, speed vs reply, segments, periods. Made-up data."""

from __future__ import annotations

import tempfile
import unittest
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from job_applier import skills
from job_applier.db import Database
from job_applier.models import Company, Job
from job_applier.web import insights_data as d

TODAY = date(2026, 12, 27)  # a Sunday


class DataTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db = Database(Path(self.tmp.name) / "jobs.db")
        self.addCleanup(self.db.close)
        self.db.upsert_company(Company(company_id="acme", name="Acme", priority="A"))
        self.n = 0

    def app(self, days_ago, status="applied", role="Software Engineer", seen_days_before=None):
        self.n += 1
        jid = Job.make_id("acme", "greenhouse", str(self.n))
        self.db.upsert_seen_jobs([Job(jid, "acme", "greenhouse", str(self.n), role, description_text="x")])
        sent = TODAY - timedelta(days=days_ago)
        if seen_days_before is not None:
            first = datetime.combine(sent - timedelta(days=seen_days_before), datetime.min.time(), tzinfo=timezone.utc) + timedelta(hours=12)
            self.db.conn.execute("UPDATE jobs SET first_seen=? WHERE job_id=?", (first.isoformat(), jid))
        self.db.conn.execute("INSERT INTO applications (application_id, job_id, company, role, date_applied, status) VALUES (?,?,?,?,?,?)",
                             (jid, jid, "Acme", role, sent.isoformat(), status))
        self.db.conn.commit()
        return jid

    def test_sends_per_week_buckets_by_sunday_week(self):
        self.app(0)
        self.app(1)           # Sat Dec 26: last week
        self.app(8)           # Fri Dec 19: the week before
        out = d.sends_per_week(self.db, TODAY, weeks=12)
        self.assertEqual(len(out["weeks"]), 12)
        self.assertEqual(out["weeks"][-1], (TODAY, 1))
        self.assertEqual(out["weeks"][-2][1], 1)
        self.assertEqual(out["total"], 3)
        self.assertEqual(out["active"], 3)

    def test_draft_applications_do_not_count(self):
        self.app(0, status="draft")
        self.assertEqual(d.sends_per_week(self.db, TODAY)["total"], 0)

    def test_streak_counts_back_from_today_or_yesterday(self):
        for i in (0, 1, 2, 4):
            self.app(i)
        s = d.streak(self.db, TODAY)
        self.assertEqual((s["days"], s["today"]), (3, 1))
        self.assertEqual(len(s["last7"]), 7)
        self.assertEqual(d.streak(self.db, TODAY + timedelta(days=1))["days"], 3)  # nothing yet today: still alive
        self.assertEqual(d.streak(self.db, TODAY + timedelta(days=3))["days"], 0)

    def test_speed_vs_reply_splits_at_three_days(self):
        self.app(0, seen_days_before=1)
        self.app(1, status="interview", seen_days_before=2)
        self.app(2, status="rejected", seen_days_before=9)
        self.app(3, seen_days_before=12)
        out = d.speed_vs_reply(self.db)
        self.assertEqual(out["fast"], (2, 1))
        self.assertEqual(out["slow"], (2, 1))
        self.assertEqual(out["n"], 4)

    def test_response_by_segment_family_and_priority(self):
        tax = skills.load_taxonomy()
        self.app(0, role="QA Engineer", status="interview")
        self.app(1, role="QA Engineer")
        self.app(2, role="Backend Developer")
        fam = dict(d.response_by_segment(self.db, tax, "family")["rows"])
        self.assertEqual(fam["QA / testing"], [2, 1])
        self.assertEqual(fam["Software dev"], [1, 0])
        self.assertEqual(dict(d.response_by_segment(self.db, tax, "priority")["rows"])["A"], [3, 1])

    def test_strong_per_week_uses_open_fit_roles_only(self):
        self.app(0)
        for tier, is_open in (("fit", 1), ("stretch", 1), ("fit", 0)):
            self.n += 1
            jid = Job.make_id("acme", "greenhouse", str(self.n))
            self.db.upsert_seen_jobs([Job(jid, "acme", "greenhouse", str(self.n), "Dev", description_text="x")])
            self.db.conn.execute("UPDATE jobs SET stage='scored', tier=?, is_open=? WHERE job_id=?", (tier, is_open, jid))
        self.db.conn.commit()
        out = d.strong_per_week(self.db, date.today())
        self.assertEqual(out["total"], 1)
        self.assertEqual(len(out["weeks"]), 12)

    def test_skills_demand_counts_once_per_role_marks_status_and_filters_groups(self):
        for i, text in enumerate(("Python, Python and Docker", "Python and Docker", "Python only", "We love Go programming and Python")):
            self.n += 1
            jid = Job.make_id("acme", "greenhouse", str(self.n))
            self.db.upsert_seen_jobs([Job(jid, "acme", "greenhouse", str(self.n), f"Dev {i}", description_text=text)])
        self.db.conn.execute("UPDATE jobs SET stage='passed_filter'")
        self.db.conn.commit()
        from job_applier.models import Profile
        skills.refresh(self.db, tax=skills.load_taxonomy(), profile=Profile(name="Alex", skills={"languages": ["Python"]}), resume_tex="Python")
        out = d.skills_demand(self.db, date.today())
        rows = {r["id"]: r for r in out["rows"]}
        self.assertEqual(out["n"], 4)
        self.assertEqual((rows["python"]["n"], rows["python"]["status"]), (4, "have"))
        self.assertEqual((rows["docker"]["n"], rows["docker"]["status"], rows["docker"]["verb"]), (2, "gap", "Learn Docker"))
        self.assertEqual(rows["python"]["share"], 1.0)
        self.assertEqual({r["id"] for r in d.skills_demand(self.db, date.today(), group="cloud")["rows"]}, {"docker"})
        self.assertEqual(rows["docker"]["trend"], "")  # period "all": no arrow
        self.assertNotIn("Learn", out["takeaway"])  # only 2 roles ask for Docker: under the 5-role minimum for advice
        self.assertIn("nothing to learn first", out["takeaway"])

    def test_profile_or_scorer_means_have_and_partial_is_scorer_only(self):
        self.assertEqual(d.skill_status({}, True, False, True), "have")
        self.assertEqual(d.skill_status({"gap": 5}, True, False, True), "have")
        self.assertEqual(d.skill_status({"met": 4, "partial": 1}, False, False, True), "have")
        self.assertEqual(d.skill_status({"partial": 3, "met": 1}, False, False, True), "partial")
        self.assertEqual(d.skill_status({"gap": 4, "met": 1}, False, False, True), "gap")
        self.assertEqual(d.skill_status({}, False, False, True), "gap")
        self.assertEqual(d.skill_status({}, False, False, False), "unknown")

    def test_latest_tailored_resume_is_used_and_the_template_is_not(self):
        import os, tempfile
        from pathlib import Path
        with tempfile.TemporaryDirectory() as tmp:
            class P: packets_dir = "packets"
            class S:
                paths = P()
                def path(self, rel): return Path(tmp) / rel
            self.assertIsNone(skills.latest_resume(S()))
            (Path(tmp) / "packets" / "a").mkdir(parents=True)
            (Path(tmp) / "packets" / "b").mkdir()
            old, new = Path(tmp) / "packets/a/resume.tex", Path(tmp) / "packets/b/resume.md"
            old.write_text("old"); new.write_text("new")
            os.utime(old, (1, 1))
            self.assertEqual(skills.latest_resume(S()), new)

    def test_trend_uses_shares_after_eight_weeks(self):
        from datetime import datetime, timezone
        for w in range(8):
            for k in range(2 + w):  # the crawl grows every week, the share of Python stays 50 percent
                self.n += 1
                jid = Job.make_id("acme", "greenhouse", str(self.n))
                text = "Python services" if k % 2 == 0 else "Plain office work"
                self.db.upsert_seen_jobs([Job(jid, "acme", "greenhouse", str(self.n), "Dev", description_text=text)])
                self.db.conn.execute("UPDATE jobs SET stage='passed_filter', first_seen=? WHERE job_id=?",
                                     ((datetime.now(timezone.utc) - timedelta(days=7 * (7 - w))).isoformat(), jid))
        self.db.conn.commit()
        skills.refresh(self.db, tax=skills.load_taxonomy())
        out = d.data_trend(self.db)
        self.assertEqual(out["weeks"], 8)
        shares = dict(out["lines"])["Python"]
        self.assertTrue(all(40 <= v <= 70 for v in shares), shares)

    def test_skills_demand_is_empty_without_tables(self):
        out = d.skills_demand(self.db, date.today())
        self.assertFalse(out["ready"])
        self.assertEqual(out["rows"], [])

    def test_periods_fall_back_to_eight_weeks(self):
        self.assertEqual(d.period_key("3m"), "3m")
        self.assertEqual(d.period_key("nonsense"), "8w")
        self.assertEqual((d.period_days("4w"), d.period_days("all")), (28, 0))

    def test_home_helpers_run_on_an_empty_database(self):
        self.assertEqual(d.apply_before_close(self.db, TODAY)["rows"], [])
        self.assertIsNone(d.weekly_focus(self.db, TODAY, 5))


if __name__ == "__main__":
    unittest.main()
