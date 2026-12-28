"""Web routes for the Applied page, stage changes, Devices / sign out all, and the 'No check today' banner."""

from __future__ import annotations

import json
import unittest
from datetime import datetime, timedelta, timezone

from job_applier.models import Application, AppStatus
from job_applier.web import auth, board, outcomes, views

from .webtest_util import WebBase


class AppliedRouteTests(WebBase):
    def setUp(self):
        super().setUp()
        self.token, self.csrf = self.pair()
        j = self.add_job()
        today = datetime.now().date().isoformat()
        self.db.upsert_application(Application(application_id="app-1", job_id=j.job_id, company="Acme", role="Software Engineer",
                                               status=AppStatus.APPLIED, date_applied=today, next_action_date="2000-01-01"))
        self.ref = outcomes.app_ref("app-1")

    def test_applied_page_needs_pairing_and_lists_rows(self):
        self.assertEqual(self.request("GET", "/applications?tab=sent")[0], 303)
        st, _, body = self.request("GET", "/applications?tab=sent", cookie=self.token)
        html = body.decode()
        self.assertEqual(st, 200)
        self.assertIn("Acme", html)
        self.assertIn('class="stagesel st-applied"', html)
        self.assertIn("applied.js", html)
        self.assertIn('href="/applications" aria-current="page"', html)  # sidebar item: History is the Sent tab of Applications (UI reorg)

    def test_board_shows_followups_due_only_when_positive(self):
        # the follow-up nudge moved from the Board's "Follow-ups due" panel to Home (focus bar, timeline, Pipeline tile)
        html = self.request("GET", "/", cookie=self.token)[2].decode()
        self.assertIn("Follow up: Acme", html)
        self.assertIn("Next: follow up Acme overdue", html)
        self.db.conn.execute("UPDATE applications SET next_action_date='2999-01-01'")
        self.db.conn.commit()
        html = self.request("GET", "/", cookie=self.token)[2].decode()
        self.assertNotIn("follow-up", html.replace("follow-up nudge", ""))
        self.assertNotIn("ollow up: Acme", html)
        self.assertNotIn("follow up Acme", html)

    def test_stage_post_needs_auth_and_csrf(self):
        path = f"/api/applied/{self.ref}/stage"
        self.assertEqual(self.api(path, {"stage": "Interview"}, None, None)[0], 401)
        self.assertEqual(self.api(path, {"stage": "Interview"}, self.token, None)[0], 403)
        st, out = self.api(path, {"stage": "Interview"}, self.token, self.csrf)
        self.assertEqual((st, out["stage"]), (200, "Interview"))
        self.assertEqual(self.api(path, {"stage": "Nonsense"}, self.token, self.csrf)[0], 400)
        self.assertEqual(self.api("/api/applied/00000000/stage", {"stage": "Offer"}, self.token, self.csrf)[0], 400)
        self.assertIn(" stage ", (self.data / "web_audit.log").read_text())


class AppliedFeedbackTests(AppliedRouteTests):
    def test_stage_change_returns_the_follow_up_line_to_show(self):
        path = f"/api/applied/{self.ref}/stage"
        st, out = self.api(path, {"stage": "Online assessment"}, self.token, self.csrf)
        self.assertEqual((st, out["due"]), (200, True))  # the old nudge stays, and the line still says it is due
        self.assertTrue(out["followup"].endswith("(due)"))
        st, out = self.api(path, {"stage": "Applied"}, self.token, self.csrf)  # back to Applied starts a fresh nudge
        self.assertRegex(out["followup"], r"^Follow up [A-Z][a-z]{2} \d+")
        self.assertFalse(out["due"])
        st, out = self.api(path, {"stage": "Offer"}, self.token, self.csrf)
        self.assertEqual((out["followup"], out["due"]), ("", False))  # a closed stage ends the nudge

    def test_page_has_a_visible_stage_label_and_a_follow_up_slot(self):
        html = self.request("GET", "/applications?tab=sent", cookie=self.token)[2].decode()
        self.assertIn('aria-label="Stage for Acme"', html)  # one control per row, no repeated "Update stage" label
        self.assertNotIn("Update stage", html)
        self.assertIn("data-fu", html)
        self.assertIn("Follow up Jan 1, 2000 (due)", html)
        js = self.request("GET", "/static/applied.js")[2].decode()
        self.assertNotIn("alert(", js)


class DevicesRouteTests(WebBase):
    def test_devices_page_and_sign_out_all(self):
        token, csrf = self.pair()
        other, _ = self.pair()
        st, _, body = self.request("GET", "/settings", cookie=token)
        self.assertEqual(st, 200)
        html = body.decode()
        self.assertIn("Sign out all devices", html)
        self.assertIn('<time class="lt" datetime="', html)  # shown in the browser's local time by devices.js
        self.assertNotIn("window.confirm", self.request("GET", "/static/devices.js")[2].decode())
        self.assertIn("Pair a phone", html)  # this request is from the Mac itself
        self.assertEqual(self.api("/api/devices/revoke-all", {}, None, None)[0], 401)
        self.assertEqual(self.api("/api/devices/revoke-all", {}, token, None)[0], 403)
        st, hd, data = self.request("POST", "/api/devices/revoke-all", json_body={}, cookie=token, csrf=csrf)
        out = json.loads(data)
        self.assertEqual((st, out["ok"], out["revoked"], out["go"]), (200, True, 2, "/pair"))
        self.assertIn("Max-Age=0", hd["set-cookie"])
        self.assertEqual(self.request("GET", "/settings", cookie=token)[0], 303)
        self.assertEqual(self.request("GET", "/settings", cookie=other)[0], 303)
        self.assertIn(" revoke_all ", (self.data / "web_audit.log").read_text())


class NoCheckTodayTests(WebBase):
    def at(self, hour, day_offset=0):
        n = datetime.now().astimezone().replace(hour=hour, minute=0, second=0, microsecond=0)
        return (n + timedelta(days=day_offset)).astimezone(timezone.utc)

    def run_at(self, when, scope="scheduled"):
        iso = when.replace(microsecond=0).isoformat()
        self.db.conn.execute("INSERT INTO fetch_run_summaries (started_at, finished_at, scope, active, attempted, ok, empty, failed,"
                             " skipped_no_source, deferred, detail_json) VALUES (?,?,?,0,1,1,0,0,0,0,'{}')", (iso, iso, scope))
        self.db.conn.commit()

    def run_span(self, started, finished, scope="scheduled"):
        self.db.conn.execute("INSERT INTO fetch_run_summaries (started_at, finished_at, scope, active, attempted, ok, empty, failed,"
                             " skipped_no_source, deferred, detail_json) VALUES (?,?,?,0,1,1,0,0,0,0,'{}')",
                             (started.replace(microsecond=0).isoformat(), finished.replace(microsecond=0).isoformat(), scope))
        self.db.conn.commit()

    def test_rules(self):
        now = self.at(11)
        self.assertTrue(board.no_check_today(self.db, now))  # never ran
        self.run_at(self.at(11, -1) - timedelta(minutes=5))   # about 24 h ago, yesterday
        self.assertTrue(board.no_check_today(self.db, now))
        self.assertFalse(board.no_check_today(self.db, self.at(9)))  # before 10:00 and under 24 h: quiet
        self.run_at(self.at(8, 0), scope="scheduled")
        self.assertFalse(board.no_check_today(self.db, now))
        self.assertTrue(board.no_check_today(self.db, self.at(9) + timedelta(days=2)))  # older than 24 h

    def test_a_subset_or_one_company_retry_is_not_the_daily_check(self):
        now = self.at(11)
        self.run_at(self.at(8, 0), scope="subset")  # a retry of one company says nothing about today
        self.assertTrue(board.no_check_today(self.db, now))
        for scope in ("all", "quick"):
            self.db.conn.execute("DELETE FROM fetch_run_summaries")
            self.db.conn.commit()
            self.run_at(self.at(8, 0), scope=scope)
            self.assertFalse(board.no_check_today(self.db, now), scope)

    def test_a_run_that_started_yesterday_but_finished_today_counts(self):
        self.run_span(self.at(23, -1), self.at(1, 0))
        self.assertFalse(board.no_check_today(self.db, self.at(11)))

    def test_an_outage_aborted_run_is_ran_but_stopped_not_no_check(self):
        self.run_at(self.at(8, 0), scope="aborted")
        self.assertFalse(board.no_check_today(self.db, self.at(11)))

    def test_banner_priority_and_content(self):
        base = {"running": None, "state": "healthy", "nocheck": True}
        html = views._banner(base)
        self.assertIn("No check has run today.", html)
        self.assertIn("Run now", html)
        self.assertIn('data-start="daily"', html)
        self.assertNotIn("asleep", html)  # the owner runs checks by hand: no schedule is assumed
        self.assertIn("ban info", html)
        self.assertEqual(views._banner({**base, "running": {"done": 1}}), "")
        amber = views._banner({**base, "state": "amber", "unread": 2, "retry_n": 1, "run_link_n": 0, "wait_n": 0, "retry_after": "",
                               "today": True, "day": "today"})
        self.assertNotIn("No check has run today", amber)
        red = views._banner({**base, "state": "red", "today": True, "checked": 1, "total": 5, "day": ""})
        self.assertNotIn("No check has run today", red)
        self.assertEqual(views._banner({**base, "nocheck": False}), "")


if __name__ == "__main__":
    unittest.main()
