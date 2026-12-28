"""Discover (/discover): the role list with raw scores and band dots, filters, requirement chips, pick bar, details pane."""

from __future__ import annotations

import json
import re
import unittest
from pathlib import Path

from job_applier.web import board, pages_board

from .webtest_util import WebBase

SCORE = {"assessment": {"requirements": [
    {"requirement": "Test plans", "required": True, "status": "met", "evidence_bullet_ids": [], "evidence": "", "dealbreaker": False},
    {"requirement": "Selenium </script>", "required": True, "status": "partial", "evidence_bullet_ids": [], "evidence": "", "dealbreaker": False},
    {"requirement": "5+ years", "required": True, "status": "gap", "evidence_bullet_ids": [], "evidence": "", "dealbreaker": True}],
    "summary": "s", "red_flags": []}}
JS = Path(pages_board.__file__).parent / "static" / "discover.js"


class DiscoverTests(WebBase):
    def setUp(self):
        super().setUp()
        self.newgrad = self.add_job("Software Engineer, New Grad 2027", desc="No experience needed.")
        self.plain = self.add_job("Software Engineer", desc="Requires 3 years of experience.")
        self.db.conn.execute("UPDATE jobs SET score_json=?, closes_at='2999-01-01' WHERE job_id=?", (json.dumps(SCORE), self.newgrad.job_id))
        self.db.conn.commit()
        self.token, self.csrf = self.pair()

    def page(self, path="/discover"):
        st, _, body = self.request("GET", path, cookie=self.token)
        self.assertEqual(st, 200)
        return body.decode()

    def test_rows_carry_raw_scores_and_band_dots_never_percentages(self):
        html = self.page()
        rows = re.findall(r'<li class="job" [^>]*data-rank="(-?\d+)" data-band="(\w*)"', html)
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0][1], "Strong")
        self.assertGreaterEqual(int(rows[0][0]), 50)
        self.assertRegex(html, r'<i class="dd strong"[^>]*></i><span class="dscore"[^>]*><span class="sr">Strong score </span>\d+</span>')
        body = re.search(r'<ul class="dul".*?</ul>', html, re.S).group(0)
        self.assertNotIn("%", re.sub(r"<[^>]+>", "", body))
        self.assertIn("2 roles passed your filters, ranked by fit.", html)
        self.assertIn("Closes <b>Jan 1, 2999</b>", html)

    def test_view_switch_and_filters_and_sort(self):
        html = self.page()
        self.assertIn('<a href="/discover" class="on" aria-current="page">Roles</a>', html)
        self.assertIn('href="/discover?view=filtered">Filtered out', html)
        for label in ("Best matches", "Worth a look", "Closing soon", "Remote", "Posted this week"):
            self.assertIn(f">{label}</button>", html)
        for sel in ('id="f-city"', 'id="f-company"', 'id="f-sort"', 'id="filter"', 'id="f-loc"', 'id="f-posted"', 'id="f-flags"', 'id="group"'):
            self.assertIn(sel, html)
        for opt in ("Best fit", "Newest", "Closing soon", "Company A to Z"):
            self.assertIn(f">{opt}</option>", html)
        self.assertIn("= since you last looked", html)
        self.assertIn('data-chip="maybe"', html)
        self.assertIn("/discover?view=unconfirmed", html)
        self.assertIn("/manual", html)
        self.assertIn('data-view="maybe"', self.page("/discover?view=maybe"))
        for v in ("filtered", "unconfirmed"):  # the switch is on every Discover view
            self.assertIn('<div class="dseg"', self.page("/discover?view=" + v))
            self.assertIn("discover.css", self.page("/discover?view=" + v))
        self.assertNotIn("Needs you</h2>", html)  # Home parts are gone
        self.assertNotIn('id="week"', html)

    def test_requirement_chips_from_score_json(self):
        html = self.page()
        block = re.search(r'<script type="application/json" id="d-reqs">(.*?)</script>', html, re.S).group(1)
        self.assertNotIn("</script>", block)  # a "<" in the data cannot end the block
        data = json.loads(block)
        self.assertEqual(list(data), [board.job_ref(self.newgrad.job_id)])
        self.assertEqual([x[1] for x in data[board.job_ref(self.newgrad.job_id)]], ["met", "partial", "gap"])
        self.assertTrue(data[board.job_ref(self.newgrad.job_id)][2][2])  # the dealbreaker flag
        js = JS.read_text()
        for word in ('"Met"', '"Partial"', '"Gap"', "Dealbreaker", "met, "):
            self.assertIn(word, js)

    def test_pick_bar_confirm_sheet_and_start(self):
        html = self.page()
        self.assertIn('<div id="bar" class="dbar" hidden>', html)
        self.assertIn('id="go"', html)
        self.assertIn('id="confirmsheet"', html)
        self.assertIn("Show 50 more", html)
        js = JS.read_text()
        self.assertIn('"/api/start"', js)
        self.assertIn('"Tailor & apply "', js)

    def test_mark_as_applied_button_posts_the_role_path(self):
        html = self.page()
        self.assertIn('id="d-applied">Mark as applied</button>', html)
        self.assertIn('"/api/roles/" + r.dataset.ref + "/applied"', JS.read_text())

    def test_values_are_escaped_and_picked_roles_stay_listed_by_status(self):
        self.add_job("<img src=x onerror=alert(1)> Engineer")
        self.assertNotIn("<img src=x", self.page())
        self.db.select_job(self.plain.job_id)
        html = self.page()
        self.assertRegex(html, r'data-status="selected"')

    def test_in_applications_words_come_from_the_shared_mapping(self):
        rows, _d = board.board_rows(self.db, self.criteria)
        row = dict(rows[0], status="needs_you", message="sign in to the portal", pickable=True)
        need = {"ref": row["ref"], "lost": True, "kind": "lost", "text": "x", "reason": ""}
        html = pages_board._row(row, 0, need=need)
        self.assertIn('<span class="st st-needs_you">Stopped</span>', html)  # the chip Needs you shows for it
        self.assertNotIn("sign in to the portal", html)
        self.assertIn(f'<span class="st st-selected">{board.label("selected")}</span>', pages_board._row(dict(row, status="selected"), 0))
        self.assertNotIn("LABEL = {selected", JS.read_text())  # no private table in the script
        self.assertIn("data-labels=", self.page())


if __name__ == "__main__":
    unittest.main()


class DiscoverDayFilterTests(DiscoverTests):
    def test_rows_carry_first_seen_day_and_the_day_link_filters(self):
        """The Home 'This week' grid links to /discover?day=YYYY-MM-DD; Discover lists only the roles first seen that day."""
        html = self.page("/discover?day=2026-01-05")
        days = re.findall(r'<li class="job" [^>]*data-seen="([\d-]*)"', html)
        self.assertEqual(len(days), 2)
        self.assertTrue(all(re.fullmatch(r"\d{4}-\d{2}-\d{2}", d) for d in days))
        self.assertIn('id="dayline" hidden', html)
        js = JS.read_text()
        self.assertIn('get("day")', js)
        self.assertIn("d.seen !== dayKey", js)
