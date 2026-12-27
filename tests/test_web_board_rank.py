"""Board UI (round 2-A): ranking line and band, lasting Hide, gave-up Maybe fold, one Needs-you number, More tab."""

from __future__ import annotations

import re
import unittest
from datetime import datetime, timezone

from job_applier.models import Stage
from job_applier.web import board, views

from .webtest_util import WebBase


class RankAndHideTests(WebBase):
    def setUp(self):
        super().setUp()
        self.generic = self.add_job("Software Engineer", desc="Requires 3 years of experience.")
        self.newgrad = self.add_job("Software Engineer, New Grad 2027", desc="No experience needed.")
        self.token, self.csrf = self.pair()

    def page(self):
        return self.request("GET", "/discover", cookie=self.token)[2].decode()

    def test_best_match_first_with_a_why_line_and_band(self):
        html = self.page()
        refs = re.findall(r'<li class="job" data-ref="([0-9a-f]{8})"', html)
        self.assertEqual(refs[0], board.job_ref(self.newgrad.job_id))
        self.assertIn('data-whyrank="', html)  # the why text moved into the details pane (Discover)
        self.assertIn("New-grad or entry-level title", html)
        self.assertRegex(html, r'<i class="dd (strong|ok)"')  # the band dot beside the raw score
        self.assertNotRegex(html, r'data-whyrank="[^"]*\d{2,3}/100')  # a band, never a fake-precise number
        self.assertIn('<select id="f-sort" aria-label="Sort roles"><option value="rank">Best fit</option>', html)

    def test_why_line_is_escaped(self):
        self.add_job("<script>alert(1)</script> Engineer")
        self.assertNotIn("<script>alert(1)</script>", self.page())

    def test_hide_and_unhide_are_lasting_and_leave_counts(self):
        ref = board.job_ref(self.newgrad.job_id)
        st, out = self.api("/api/hide", {"refs": [ref]}, self.token, self.csrf)
        self.assertEqual((st, out["done"]), (200, [ref]))
        self.assertIn(self.newgrad.job_id, self.db.hidden_ids())
        rows, d = board.board_rows(self.db, self.criteria)
        self.assertNotIn(self.newgrad.job_id, {r["job_id"] for r in rows})
        self.assertEqual([r["job_id"] for r in d["hidden_rows"]], [self.newgrad.job_id])
        html = self.page()
        self.assertIn('data-chip="all"', html)
        self.assertRegex(html, r'data-chip="all"[^>]*>All <span class="n" data-n="all">1</span>')
        self.assertRegex(html, r'data-chip="hidden"[^>]*>Hidden <span class="n" data-n="hidden">1</span>')
        self.assertRegex(html, r'data-ref="%s"[^>]*data-hidden="1"' % ref)
        # it survives a re-fetch of the same posting, and a hidden role cannot be picked
        self.db.upsert_seen_jobs([self.newgrad])
        self.assertIn(self.newgrad.job_id, self.db.hidden_ids())
        _, sel = self.api("/api/select", {"refs": [ref]}, self.token, self.csrf)
        self.assertEqual(sel["accepted"], [])
        self.assertEqual(sel["refused"][0]["message"], "hidden by you")
        self.assertEqual(self.db.list_selections(), [])
        st, out = self.api("/api/unhide", {"refs": [ref]}, self.token, self.csrf)
        self.assertEqual(out["done"], [ref])
        self.assertEqual(self.db.hidden_ids(), set())

    def test_hide_needs_csrf_and_refuses_a_picked_role(self):
        ref = board.job_ref(self.generic.job_id)
        st, _ = self.api("/api/hide", {"refs": [ref]}, self.token, "wrong")
        self.assertIn(st, (400, 403))
        self.assertEqual(self.db.hidden_ids(), set())
        self.api("/api/select", {"refs": [ref]}, self.token, self.csrf)
        _, out = self.api("/api/hide", {"refs": [ref, "deadbeef"]}, self.token, self.csrf)
        self.assertEqual(out["done"], [])
        self.assertEqual(len(out["refused"]), 2)

    def test_gave_up_maybe_roles_sit_in_a_fold(self):
        a = self.add_job("Platform Engineer", stage=Stage.PROVISIONAL)
        b = self.add_job("Systems Engineer", stage=Stage.PROVISIONAL)
        for j in (a, b):
            self.db.conn.execute("UPDATE jobs SET filter_reason=? WHERE job_id=?", ("location unconfirmed: none", j.job_id))
        from job_applier.pipeline import ingest
        orig = ingest.gave_up_ids
        ingest.gave_up_ids = lambda db, n=4: {b.job_id}
        self.addCleanup(setattr, ingest, "gave_up_ids", orig)
        html = self.page()
        self.assertIn('id="gavewrap"', html)
        self.assertIn("Couldn&#x27;t confirm in 4 tries", html)
        self.assertRegex(html, r'data-chip="maybe"[^>]*>Maybe <span class="n" data-n="maybe">1</span>')
        self.assertRegex(html, r'data-ref="%s"[^>]*data-gaveup="1"' % board.job_ref(b.job_id))


class UnifiedNeedsTests(unittest.TestCase):
    def test_need_phrase(self):
        self.assertEqual(views.need_phrase(3, 2), "5 need you: 3 applications, 2 companies")
        self.assertEqual(views.need_phrase(1, 0), "1 application needs you")
        self.assertEqual(views.need_phrase(0, 2), "2 companies need a new link")
        self.assertEqual(views.need_phrase(0, 0), "")

    def test_board_says_one_needs_number_and_hides_empty_cards(self):
        counts = {"needs": 5, "review": 0, "queue": 0, "worker": True, "checks": {"state": "healthy", "link_n": 2, "run_link_n": 2, "running": None,
                  "nocheck": False, "unread": 0, "retry_n": 0, "took": "2 h 31 min", "when": "11:17", "of": 3, "read": 3,
                  "sum_of": 3, "sum_read": 3, "active": 3}}
        needs = [{"text": "t", "company": "Acme", "ref": "0" * 8, "title": "x"} for _ in range(3)]
        html = views.board_page([], {"unconfirmed": [], "maybe_rows": [], "hidden_rows": []}, csrf="t", worker=True, counts=counts,
                                ov={"total": 0, "new": 0, "week": 0, "days": [("Dec 1", 0)], "pipe": {"picked_week": 0, "selected": 0,
                                    "tailoring": 0, "needs": 0, "review": 0, "sent": 0}, "rules": {"pass": 0, "senior": 0, "tech": 0}},
                                needs=needs)
        self.assertIn("3 applications, 2 companies", html)
        self.assertNotIn('class="pc ', html)  # every card was all zeros
        self.assertIn("Nothing here yet. Run a check to find roles.", html)
        self.assertIn("took 2 h 31 min", html)


class StaleBannerTests(unittest.TestCase):
    def test_no_check_today_banner_is_alone_with_run_now(self):
        base = {"running": None, "unread": 0, "retry_n": 0, "link_n": 0, "when": "Dec 25, 07:42", "of": 3, "read": 3,
                "sum_of": 3, "sum_read": 3, "active": 3, "took": "", "today": False, "day": "Dec 25", "nocheck": True}
        for state in ("healthy", "none"):
            html = views._banner({**base, "state": state})
            self.assertEqual(html.count('class="ban'), 1)
            self.assertIn("No check has run today.", html)
            self.assertIn("Your Mac may have been asleep at 08:30.", html)
            self.assertIn('data-start="daily">Run now', html)
        red = views._banner({**base, "state": "red", "checked": 1, "total": 3, "not_checked": [1]})
        self.assertEqual(red.count('class="ban'), 1)
        self.assertNotIn("No check has run today", red)


class MoreTabTests(WebBase):
    def test_phone_bar_is_board_needs_queue_more(self):
        # UI reorg (A-IA): Home, Discover, Applications, Needs you, More (Insights, Profile, Settings, Check now)
        token, _ = self.pair()
        html = self.request("GET", "/", cookie=token)[2].decode()
        bar = re.search(r'<nav class="tabs".*?</nav>', html, re.S).group(0)
        self.assertEqual(re.findall(r'<span class="nl">([^<]+)</span>', bar), ["Home", "Discover", "Applications", "Needs you", "More"])
        menu = re.search(r'id="moremenu".*?</nav>', html, re.S).group(0)
        for href in ("/insights", "/profile", "/settings"):
            self.assertIn(f'href="{href}"', menu)
        self.assertIn('class="skip"', html)
        self.assertIn('id="toast"', html)

    def test_manual_page_lights_its_own_nav_entry(self):
        token, _ = self.pair()
        html = self.request("GET", "/manual", cookie=token)[2].decode()
        self.assertRegex(html, r'href="/settings" aria-current="page"')  # Manual-only lives under Settings (UI reorg)


if __name__ == "__main__":
    unittest.main()
