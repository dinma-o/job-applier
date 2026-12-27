"""Web app: board = dashboard's counted roles, select / unselect / start API, rule refusal, mode=selected."""

from __future__ import annotations

import json
import unittest

from job_applier import autoapply, dashboard
from job_applier.config import PaceSettings, ScoringSettings, Settings
from job_applier.models import Stage
from job_applier.pipeline import tailor_queue as tq
from job_applier.web import board

from .webtest_util import CRIT, WebBase


class BoardTests(WebBase):
    def setUp(self):
        super().setUp()
        self.abroad = self.add_job("QA Engineer", location="Paris, France")
        self.ok1 = self.add_job("Software Engineer")
        self.ok2 = self.add_job("Data Engineer", stage=Stage.SCORED)
        self.senior = self.add_job("Senior Engineer")
        self.nodesc = self.add_job("Platform Engineer", desc="")
        self.token, self.csrf = self.pair()

    def refs_on_page(self):
        _, _, body = self.request("GET", "/discover", cookie=self.token)
        import re
        return set(re.findall(rb'<li class="job" data-ref="([0-9a-f]{8})"', body))

    def test_board_lists_the_dashboards_counted_roles(self):
        counted = dashboard.collect(self.db, criteria=CRIT)["counted_roles"]
        want = {board.job_ref(r["job_id"]).encode() for r in counted}
        self.assertTrue(want)
        self.assertEqual(self.refs_on_page(), want)
        self.assertNotIn(board.job_ref(self.nodesc.job_id).encode(), self.refs_on_page())

    def test_stale_years_jobs_never_reach_the_board(self):
        """Stored stage says passed_filter, but the years rule excludes it: not on the board, not in the count."""
        from dataclasses import replace
        self.criteria = replace(CRIT, max_required_years=3)
        five = self.add_job("Platform Engineer", desc="Requirements: 5+ years of experience with Python.")
        ten = self.add_job("Backend Engineer", desc="You have 10+ years of software engineering experience.")
        rng = self.add_job("API Engineer", desc="2-4 years of experience.")
        mini = self.add_job("Tools Engineer", desc="Minimum 3 years of experience.")
        low = self.add_job("Test Engineer", desc="0-2 years of experience.")
        rows, d = board.board_rows(self.db, self.criteria)
        refs = {r["job_id"] for r in rows}
        for j in (five, ten):
            self.assertNotIn(j.job_id, refs)
        for j in (mini, low, rng):  # "2-4 years" counts by its minimum (2)
            self.assertIn(j.job_id, refs)
        self.assertEqual(len(dashboard.collect(self.db, criteria=self.criteria)["counted_roles"]), len(rows))

    def test_job_ref_matches_cli(self):
        from job_applier import cli
        self.assertEqual(board.job_ref(self.ok1.job_id), cli.job_ref(self.ok1.job_id))

    def test_select_unselect_start_update_the_table(self):
        r1, r2 = board.job_ref(self.ok1.job_id), board.job_ref(self.ok2.job_id)
        st, out = self.api("/api/select", {"refs": [r1, r2]}, self.token, self.csrf)
        self.assertEqual((st, out["accepted"]), (200, [r1, r2]))
        self.assertEqual([r["status"] for r in self.db.list_selections()], ["selected", "selected"])
        st, out = self.api("/api/unselect", {"refs": [r2]}, self.token, self.csrf)
        self.assertEqual(out["cancelled"], [r2])
        self.assertEqual(self.db.get_selection(self.ok2.job_id)["status"], "cancelled")
        st, out = self.api("/api/start", {"refs": [r2]}, self.token, self.csrf)  # picks it again
        self.assertEqual(out["accepted"], [r2])
        self.assertIn("viewing only", out["note"])  # no worker in this fixture
        self.assertEqual(self.db.get_selection(self.ok2.job_id)["status"], "selected")
        _, _, body = self.request("GET", "/api/queue", cookie=self.token)
        self.assertEqual(len(json.loads(body)["rows"]), 2)
        _, _, page = self.request("GET", "/applications", cookie=self.token)
        self.assertIn(b"Software Engineer", page)

    def test_rule_failing_selection_is_refused(self):
        refs = [board.job_ref(j.job_id) for j in (self.senior, self.nodesc)]
        _, out = self.api("/api/select", {"refs": refs + ["deadbeef"]}, self.token, self.csrf)
        self.assertEqual(out["accepted"], [])
        self.assertEqual(len(out["refused"]), 3)
        self.assertEqual(self.db.list_selections(), [])
        msg = {x["ref"]: x["message"] for x in out["refused"]}
        self.assertIn("rules", msg[refs[0]])

    def test_cannot_unselect_started_job(self):
        r = board.job_ref(self.ok1.job_id)
        self.api("/api/select", {"refs": [r]}, self.token, self.csrf)
        self.db.set_selection(self.ok1.job_id, "filling", "x")
        _, out = self.api("/api/unselect", {"refs": [r]}, self.token, self.csrf)
        self.assertEqual(out["cancelled"], [])
        self.assertEqual(out["refused"][0]["message"], "already started")

    def test_status_shown_on_board(self):
        self.db.select_job(self.ok1.job_id)
        self.db.set_selection(self.ok1.job_id, "needs_you", "login")
        _, _, body = self.request("GET", "/api/status", cookie=self.token)
        self.assertEqual(json.loads(body)["status"][board.job_ref(self.ok1.job_id)][0], "needs_you")
        _, _, page = self.request("GET", "/needs", cookie=self.token)
        self.assertIn(b"Software Engineer", page)

    def test_continue_requires_a_waiting_handoff(self):
        r = board.job_ref(self.ok1.job_id)
        st, out = self.api("/api/continue", {"ref": r}, self.token, self.csrf)
        self.assertEqual(st, 409)

    def test_manual_page_and_escaping(self):
        (self.data / "manual_only.csv").write_text(
            "company,status,location_note,website_or_contact_page,email,note\n"
            '"<b>Exampleton</b>",x,Toronto,javascript:alert(1),hr@example.com,n\n')
        _, _, page = self.request("GET", "/manual", cookie=self.token)
        self.assertIn(b"&lt;b&gt;Exampleton", page)
        self.assertNotIn(b'href="javascript', page)


class ModeTests(unittest.TestCase):
    def setUp(self):
        import tempfile
        from pathlib import Path
        from job_applier.db import Database
        from job_applier.models import Company, Job
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db = Database(":memory:")
        self.addCleanup(self.db.close)
        self.db.upsert_company(Company(company_id="acme", name="Acme"))
        self.jobs = []
        for i, t in enumerate(["Software Engineer", "Data Engineer", "Senior Engineer"]):
            j = Job(Job.make_id("acme", "greenhouse", str(i)), "acme", "greenhouse", str(i), t, location="Toronto, ON",
                    description_text="Build things.")
            self.db.upsert_seen_jobs([j])
            self.db.conn.execute("UPDATE jobs SET stage='passed_filter' WHERE job_id=?", (j.job_id,))
            self.jobs.append(j)
        self.db.conn.commit()
        self.root = Path(self.tmp.name)

    def sel(self, mode):
        s = Settings(root=self.root, pace=PaceSettings(mode=mode), scoring=ScoringSettings(gate=False))
        return [x.job.job_id for x in autoapply.select_jobs(self.db, s, min_match=0.8, limit=10, criteria=CRIT)]

    def test_auto_takes_everything_eligible_selected_takes_picks_only(self):
        a, b, senior = (j.job_id for j in self.jobs)
        self.assertCountEqual(self.sel("auto"), [a, b])
        self.assertEqual(self.sel("selected"), [])
        self.db.select_job(b)
        self.db.select_job(a)
        self.assertEqual(self.sel("selected"), [b, a])  # oldest pick first
        self.assertCountEqual(self.sel("auto"), [a, b])

    def test_selected_mode_refuses_a_pick_that_fails_the_rules(self):
        senior = self.jobs[2].job_id
        self.db.select_job(senior)
        self.assertEqual(self.sel("selected"), [])
        row = self.db.get_selection(senior)
        self.assertEqual(row["status"], "failed")
        self.assertIn("refused", row["message"])

    def test_started_picks_are_not_returned_again(self):
        a = self.jobs[0].job_id
        self.db.select_job(a)
        self.db.set_selection(a, "filling")
        self.assertEqual(self.sel("selected"), [])

    def test_shipped_settings_default_to_selected(self):
        from pathlib import Path
        from job_applier import config
        s = config.load_settings(Path(__file__).resolve().parents[1])
        self.assertEqual(s.pace.mode, "selected")
        self.assertEqual((s.web.port, s.web.max_open_reviews, s.web.worker), (8765, 3, True))


if __name__ == "__main__":
    unittest.main()
