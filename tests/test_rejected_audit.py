"""The Rejected page, Rescue and its Undo, and the Suggestions page (made-up companies only; no network)."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

from job_applier.models import Criteria, Stage
from job_applier.pipeline import rescue as rs
from job_applier.web import pages_rejected

from .webtest_util import WebBase

CRIT = Criteria(title_include=["engineer", "developer"], title_exclude=["senior"], max_required_years=3)
EVID = "We build services with Python, SQL, Linux and Docker."


class RejectedBase(WebBase):
    criteria = CRIT

    def setUp(self):
        super().setUp()
        self.token, self.csrf = self.pair()

    def reject(self, title, reason="title has none of the include terms", desc=EVID, days_old=0):
        j = self.add_job(title, stage=Stage.FILTERED_OUT, desc=desc)
        self.db.set_stage(j.job_id, Stage.FILTERED_OUT, filter_reason=reason)
        if days_old:
            old = (datetime.now(timezone.utc) - timedelta(days=days_old)).isoformat()
            self.db.conn.execute("UPDATE jobs SET first_seen = ? WHERE job_id = ?", (old, j.job_id))
            self.db.conn.commit()
        return j

    def ref(self, j):
        from job_applier.web import board
        return board.job_ref(j.job_id)

    def get(self, path):
        st, _, body = self.request("GET", path, cookie=self.token)
        return st, body.decode()


class RejectedPageTests(RejectedBase):
    def test_needs_pairing(self):
        self.assertEqual(self.request("GET", "/discover?view=filtered")[0], 303)

    def test_groups_in_plain_words_with_phrase_and_one_button_per_row(self):
        self.reject("Warehouse Associate")
        self.reject("Senior Engineer", reason="title excluded: 'senior'")
        st, html = self.get("/discover?view=filtered")
        self.assertEqual(st, 200)
        self.assertIn("Title doesn&#x27;t look like software", html)
        self.assertIn("Title has a word you excluded", html)
        self.assertIn("<q>senior</q>", html)
        self.assertEqual(html.count("data-rescue"), 2)
        self.assertNotIn("TITLE_EXCLUDED", html)  # no internal codes
        self.assertIn("/static/rejected.js", html)

    def test_window_switch_today_and_seven_days(self):
        self.reject("Warehouse Associate")
        self.reject("Stocking Clerk", days_old=3)
        today = self.get("/discover?view=filtered")[1]
        week = self.get("/discover?view=filtered&window=week")[1]
        self.assertEqual(today.count("data-rescue"), 1)
        self.assertEqual(week.count("data-rescue"), 2)
        self.assertIn('aria-current="page">7 days', week)

    def test_unrescuable_rejections_are_counted_not_listed(self):
        self.reject("Software Engineer", reason="requires 5+ years of experience", desc="5+ years of experience required. " + EVID)
        html = self.get("/discover?view=filtered")[1]
        self.assertNotIn("data-rescue", html)
        self.assertIn("A rescue cannot change those", html)

    def test_escapes_third_party_text_and_unsafe_links(self):
        j = self.reject("<script>alert(1)</script> Clerk")
        self.db.conn.execute("UPDATE jobs SET url = 'javascript:alert(1)' WHERE job_id = ?", (j.job_id,))
        self.db.conn.commit()
        html = self.get("/discover?view=filtered")[1]
        self.assertNotIn("<script>alert", html)
        self.assertIn("&lt;script&gt;", html)
        self.assertNotIn("javascript:", html)

    def test_empty_today_points_to_week(self):
        html = self.get("/discover?view=filtered")[1]
        self.assertIn("Nothing was turned away", html)
        self.assertIn("/discover?view=filtered&window=week", html)

    def test_rescue_hint_is_read_only_and_appears_after_repeats(self):
        for t in ("Warehouse Associate", "Associate Planner"):
            self.reject(t)
        for j in self.db.list_jobs(stages=[Stage.FILTERED_OUT]):
            self.api("/api/rescue", {"ref": self.ref(j.job)}, self.token, self.csrf)
        self.reject("Associate Buyer")
        html = self.get("/discover?view=filtered")[1]
        self.assertIn("Rules you keep rescuing", html)
        self.assertIn("associate", html)
        self.assertNotIn("data-apply-rule", html)


class RescueApiTests(RejectedBase):
    def test_csrf_and_auth(self):
        j = self.reject("Warehouse Associate")
        self.assertEqual(self.api("/api/rescue", {"ref": self.ref(j)}, None, None)[0], 401)
        self.assertEqual(self.api("/api/rescue", {"ref": self.ref(j)}, self.token, None)[0], 403)
        self.assertEqual(self.db.get_job(j.job_id).stage, Stage.FILTERED_OUT)

    def test_rescue_then_undo_round_trip(self):
        j = self.reject("Warehouse Associate")
        st, out = self.api("/api/rescue", {"ref": self.ref(j)}, self.token, self.csrf)
        self.assertEqual((st, out["ok"]), (200, True))
        self.assertEqual(self.db.get_job(j.job_id).stage, Stage.PASSED_FILTER)
        self.assertTrue(rs.is_rescued(self.db, j.job_id))
        st, out = self.api("/api/rescue", {"ref": self.ref(j)}, self.token, self.csrf)  # one tap, idempotent
        self.assertEqual((st, out["ok"], out["already"]), (200, True, True))
        st, out = self.api("/api/rescue/undo", {"ref": self.ref(j)}, self.token, self.csrf)
        self.assertEqual((st, out["ok"]), (200, True))
        self.assertFalse(rs.is_rescued(self.db, j.job_id))
        s = self.db.get_job(j.job_id)
        self.assertEqual(s.stage, Stage.FILTERED_OUT)  # judged again with the current rules
        self.assertEqual(s.filter_code, "TITLE_NOT_INCLUDED")
        log = (self.data / "web_audit.log").read_text()
        self.assertIn(" rescue ", log)
        self.assertIn(" rescue_undo ", log)
        # and it is rescuable again
        self.assertEqual(self.api("/api/rescue", {"ref": self.ref(j)}, self.token, self.csrf)[0], 200)

    def test_cannot_rescue_what_a_rescue_cannot_lift(self):
        j = self.reject("Software Engineer", reason="requires 5+ years of experience", desc="5+ years of experience required. " + EVID)
        st, out = self.api("/api/rescue", {"ref": self.ref(j)}, self.token, self.csrf)
        self.assertEqual((st, out["ok"]), (409, False))
        self.assertTrue(out["message"].endswith(".") or out["message"])
        self.assertEqual(self.db.get_job(j.job_id).stage, Stage.FILTERED_OUT)

    def test_unknown_ref_is_a_plain_404(self):
        st, out = self.api("/api/rescue", {"ref": "00000000"}, self.token, self.csrf)
        self.assertEqual(st, 404)
        self.assertIn("Reload", out["message"])

    def test_undo_is_refused_once_the_role_is_picked(self):
        j = self.reject("Warehouse Associate")
        self.api("/api/rescue", {"ref": self.ref(j)}, self.token, self.csrf)
        self.db.select_job(j.job_id)
        st, out = self.api("/api/rescue/undo", {"ref": self.ref(j)}, self.token, self.csrf)
        self.assertEqual((st, out["ok"]), (409, False))
        self.assertIn("picked", out["message"])
        self.assertTrue(rs.is_rescued(self.db, j.job_id))

    def test_undo_of_a_role_that_was_never_rescued(self):
        j = self.reject("Warehouse Associate")
        ok, msg = pages_rejected.undo_rescue(self.db, j.job_id, CRIT)
        self.assertFalse(ok)
        self.assertIn("not rescued", msg)

    def test_api_errors_are_json_sentences(self):
        st, hd, body = self.request("POST", "/api/nothing", json_body={}, cookie=self.token, csrf=self.csrf)
        self.assertEqual(st, 404)
        self.assertIn("Reload", json.loads(body)["message"])


class SuggestionsTests(RejectedBase):
    def seed(self):
        self.db.upsert_lead_suggestion("northwind", "Northwind <b>Labs</b>", reason="4 Canada new-grad roles", ats="greenhouse",
                                       apply_url="https://boards.greenhouse.io/northwind", role_count=4, sample=["SWE, Toronto"])
        self.db.upsert_lead_suggestion("bad", "Badlink Inc", apply_url="javascript:alert(1)", role_count=1)

    def test_lists_with_add_prefilled_and_escapes(self):
        self.seed()
        st, html = self.get("/suggestions")
        self.assertEqual(st, 200)
        self.assertIn("Northwind &lt;b&gt;Labs&lt;/b&gt;", html)
        self.assertNotIn("<b>Labs", html)
        self.assertIn("/companies/add?name=Northwind%20%3Cb%3ELabs%3C%2Fb%3E&amp;url=https%3A%2F%2Fboards.greenhouse.io%2Fnorthwind", html)
        self.assertNotIn("javascript:", html)  # an unsafe link is not prefilled
        self.assertIn("e.g. SWE, Toronto", html)

    def test_dismiss_persists_and_unknown_key_is_404(self):
        self.seed()
        self.assertEqual(self.api("/api/suggestions/dismiss", {"key": "northwind"}, self.token, None)[0], 403)
        st, out = self.api("/api/suggestions/dismiss", {"key": "northwind"}, self.token, self.csrf)
        self.assertEqual((st, out["ok"]), (200, True))
        self.assertNotIn("Northwind", self.get("/suggestions")[1])
        self.assertIn("northwind", self.db.dismissed_leads())
        self.assertEqual(self.api("/api/suggestions/dismiss", {"key": "nobody"}, self.token, self.csrf)[0], 404)

    def test_empty_state(self):
        self.assertIn("No suggestions right now", self.get("/suggestions")[1])

    def test_needs_page_links_to_add_company_and_badges_only_there(self):
        self.seed()
        html = self.get("/needs")[1]
        self.assertIn('href="/companies/add"', html)
        self.assertIn("2 suggestions", html)
        board_html = self.get("/")[1]
        self.assertNotIn("2 suggestions", board_html)
