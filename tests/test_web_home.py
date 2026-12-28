"""Home (P1a): greeting, the Needs-you tile, tile empty states, calendar sparse rule, Ready to check, Top matches, inbox slot.
Made-up data only."""

from __future__ import annotations

import unittest
from datetime import date, datetime
from types import SimpleNamespace

from job_applier.config import Settings
from job_applier.web import pages_home as home

from .webtest_util import WebBase


def _ctx(name=""):
    s = Settings(root=__import__("pathlib").Path("/nonexistent-demo-root"))
    s.web.greeting_name = name
    return SimpleNamespace(settings=s, counts={})


def _noform():
    return {"ref": "abcd1234", "company": "Acme", "title": "Engineer", "text": "No form found", "lost": True, "kind": "noform",
            "url": "https://example.com/j", "waited": 90}


def _row(**kw):
    r = {"ref": "r1", "job_id": "j1", "company": "Acme", "title": "Engineer", "location": "Toronto", "band": "Strong", "rank": 62,
         "new": True, "status": "new", "pickable": True, "seen": "2026-12-26"}
    r.update(kw)
    return r


class HomeTests(unittest.TestCase):
    def test_greeting_by_hour_and_name_fallback(self):
        for hour, word in ((9, "Good morning"), (14, "Good afternoon"), (20, "Good evening")):
            html = home.greeting_html(_ctx(), datetime(2026, 12, 26, hour, 0), "Sam", 0, 0, None, False)
            self.assertIn(f"{word}, Sam", html)
        self.assertNotIn(", ", home.greeting_html(_ctx(), datetime(2026, 12, 26, 9, 0), "", 0, 0, None, False).split("</h1>")[0])
        self.assertEqual(home.first_name(_ctx("Robin")), "Robin")
        self.assertEqual(home.first_name(_ctx()), "")  # no setting, no profile file: no name
        import tempfile
        from pathlib import Path
        with tempfile.TemporaryDirectory() as d:
            (Path(d) / "config").mkdir()
            (Path(d) / "config" / "profile.toml").write_text('name = "Robin Fake"\n', encoding="utf-8")
            c = _ctx()
            c.settings.root = Path(d)
            self.assertEqual(home.first_name(c), "Robin")  # first word of the profile name

    def test_summary_line(self):
        now = datetime(2026, 12, 26, 9, 0)
        html = home.greeting_html(_ctx(), now, "", 7, 12, {"date": date(2026, 12, 31)}, False)
        self.assertIn("<b>7 things need you</b>", html)
        self.assertIn("12 new roles this week", html)  # the same number as the New roles tile
        self.assertIn("1 interview ", html)
        self.assertIn("<b>1 thing needs you</b>", home.greeting_html(_ctx(), now, "", 1, 0, None, False))

    def test_needs_tile_uses_needs_buttons_and_never_check_and_send(self):
        html = home.needs_tile([_noform()], 0, datetime(2026, 12, 26, 9, 0))
        self.assertIn('class="primary js-formlink"', html)
        self.assertIn('href="/needs"', html)
        self.assertIn('id="needshide"', html)
        self.assertIn('data-refs="abcd1234"', html)
        stopped = {"ref": "ab12cd34", "company": "Acme", "title": "Eng", "text": "Paused", "waited": 5}
        self.assertIn('href="/live/ab12cd34?back=home"', home.needs_tile([stopped], 0, datetime(2026, 12, 26, 9, 0)))
        self.assertNotIn("Check and send", html)
        self.assertNotIn("/review/", html)
        self.assertIn("Nothing needs you", home.needs_tile([], 0, datetime(2026, 12, 26, 9, 0)))

    def test_tile_empty_states_have_no_percent(self):
        today = date(2026, 12, 26)
        pipe = home.pipeline_tile([], None, today)
        self.assertIn("Fills after your first send", pipe)
        self.assertNotIn("Nothing sent yet", pipe)
        self.assertIn("/applications?tab=sent#add", pipe)
        inbox = home.inbox_tile(None)
        self.assertIn("Email not connected", inbox)
        self.assertIn("/settings#email", inbox)
        self.assertNotIn("Connect Gmail", inbox)
        roles = home.roles_tile([], {"roles": []}, today)
        self.assertIn("No roles yet", roles)
        for h in (pipe, inbox, roles):
            self.assertNotIn("%", h)

    def test_pipeline_bars_only_from_ten_sent(self):
        apps = [{"key": "applied"}] * 3 + [{"key": "interview"}]
        self.assertNotIn("hm-pbar", home.pipeline_tile(apps, None, date(2026, 12, 26)))
        self.assertIn("hm-pbar", home.pipeline_tile([{"key": "applied"}] * 10, None, date(2026, 12, 26)))
        fu = {"company": "Acme", "date": "2026-12-26", "overdue": False}
        self.assertIn("Next: follow up Acme today", home.pipeline_tile(apps, fu, date(2026, 12, 26)))

    def test_calendar_sparse_rule_and_month_links(self):
        today = date(2026, 12, 26)
        html = home.calendar_card([], today, (2026, 12))
        self.assertIn("Nothing dated this month", html)
        self.assertNotIn("hm-cg", html)
        self.assertIn("/?month=2026-11", html)
        self.assertIn("/?month=2027-01", html)
        item = {"date": date(2026, 12, 29), "time": "", "kind": "closing", "title": "Acme closes", "sub": "", "href": "/discover"}
        self.assertIn("Upcoming", home.calendar_card([item], today, (2026, 11)).replace("Nothing dated this month", "Nothing dated this month"))
        grid = home.calendar_card([item], today, (2026, 12))
        self.assertIn("hm-cg", grid)
        self.assertIn("Closing", grid)
        self.assertNotIn("Interview", grid)

    def test_applied_tile_progress_streak_and_empty(self):
        today = date(2026, 12, 23)  # a Wednesday
        sent = [date(2026, 12, 23), date(2026, 12, 22), date(2026, 12, 21), date(2026, 12, 20), date(2026, 12, 15)]
        p = home.stats.applied_progress(sent, today, 5)
        self.assertEqual((p["today"], p["week"], p["target"], p["streak"]), (1, 3, 5, 4))
        yest = home.stats.applied_progress([date(2026, 12, 22)], today, 5)  # nothing today yet: streak counts from yesterday
        self.assertEqual((yest["today"], yest["streak"]), (0, 1))
        apps = [{"submitted_at": d.isoformat()} for d in sent]
        html = home.applied_tile(apps, today, 5, 2)
        self.assertIn("3 of 5", html)
        self.assertIn("4-day streak", html)
        self.assertIn("2 more to hit your target", html)
        self.assertIn("Next: send 2 ready roles", html)
        empty = home.applied_tile([], today, 5, 0)
        self.assertIn("0 of 5 this week", empty)
        self.assertNotIn("%", empty + html)

    def test_week_heat_grid_links_days_to_discover(self):
        from job_applier.web import stats
        today = date(2026, 12, 23)
        week = {"grid": stats.heat_grid({date(2026, 12, 22): 4}, {date(2026, 12, 21)}, today)}
        html = home.week_card(week)
        self.assertIn('href="/discover?day=2026-12-22"', html)
        self.assertIn("<b>4</b>", html)
        self.assertIn("You applied", html)
        self.assertEqual(home.week_card({"grid": stats.heat_grid({}, set(), today)}), "")  # day one: no flat grid

    def test_ready_to_check_list(self):
        self.assertEqual(home.ready_card([]), "")
        html = home.ready_card([{"ref": "abcd1234", "company": "Acme", "title": "Engineer", "needs_reopen": False}])
        self.assertIn('href="/review/abcd1234?back=home"', html)
        self.assertIn("Check and send", html)
        self.assertIn("See all 1 ready", html)
        self.assertIn('href="/applications"', html)
        self.assertNotIn("in Needs you", html)

    def test_top_matches_show_raw_score_and_pick(self):
        html = home.matches_card([_row(), _row(ref="r2", band="OK", rank=40), _row(ref="r3", band="", rank=10)])
        self.assertIn("hm-score\" title=\"Match score\">62<", html)
        self.assertIn(">40<", html)
        self.assertIn('class="ghost js-pick" data-ref="r1"', html)
        self.assertNotIn("r3", html)
        self.assertNotIn("%", html)
        self.assertEqual(home.matches_card([]), "")

    def test_roles_to_apply_flags_closing_soon_and_sorts_by_fit(self):
        today = date(2026, 12, 23)
        rows = [_row(ref="a", job_id="ja", rank=55), _row(ref="b", job_id="jb", rank=70, band="Strong"), _row(ref="c", job_id="jc", rank=41, band="OK")]
        html = home.roles_card(rows, {"ja": date(2026, 12, 25)}, today)
        self.assertIn("Roles to apply to", html)
        self.assertIn("Closing in 2 days", html)
        self.assertIn("closes Fri 25", html)
        self.assertLess(html.index('data-ref="b"'), html.index('data-ref="a"'))
        self.assertLess(html.index('data-ref="a"'), html.index('data-ref="c"'))
        self.assertNotIn("Top new matches", html)

    def test_focus_bar_only_true_facts(self):
        today = date(2026, 12, 28)  # a Monday
        self.assertEqual(home.focus_bar(0, None, None, None, today), "")
        both = home.focus_bar(3, {"company": "Quill Labs", "date": date(2026, 12, 31)}, None, None, today)
        self.assertIn("Check and send the 3 ready applications, then apply to Quill Labs by Thursday.", both)
        self.assertNotIn("reviewed", both)
        self.assertIn(">Check and send</a>", both)
        self.assertIn('href="/applications"', both)
        reopen = home.focus_bar(2, None, None, None, today, reopen=2)
        self.assertIn("Re-open and check the 2 ready applications.", reopen)
        self.assertIn("Follow up with Acme.", home.focus_bar(0, None, {"company": "Acme"}, None, today))

    def test_closing_wording_today_tomorrow_weekday_and_date(self):
        mon = date(2026, 12, 28)  # a Monday: "before Monday" would be wrong
        c = lambda d: home.focus_bar(0, {"company": "TD", "date": d}, None, None, mon)  # noqa: E731
        self.assertIn("Apply to TD today.", c(date(2026, 12, 28)))
        self.assertNotIn("Monday", c(date(2026, 12, 28)))
        self.assertIn("Apply to TD by tomorrow.", c(date(2026, 12, 29)))
        self.assertIn("Apply to TD by Wednesday.", c(date(2026, 12, 30)))
        self.assertIn("Apply to TD by Jan 5.", c(date(2027, 1, 5)))

    def test_applied_ring_is_dark_on_the_tile(self):
        html = home.applied_tile([{"submitted_at": "2026-12-23"}], date(2026, 12, 23), 5, 0)
        self.assertIn('class="hm-ring"', html)
        self.assertIn("1 of 5", html)

    def test_inbox_summary_none_today_and_fake_counts_branch(self):
        self.assertIsNone(home.inbox_summary(_ctx()))
        html = home.inbox_tile({"invites": 1, "tests": 1, "nos": 2, "to_confirm": 2})
        self.assertIn("2 emails</b> to confirm", html)
        self.assertIn("Invites", html)
        self.assertIn("To confirm", html)
        self.assertNotIn("Email not connected", html)


class HomePageTests(WebBase):
    def test_home_renders_and_month_param(self):
        tok, _csrf = self.pair()
        st, _h, body = self.request("GET", "/", cookie=tok)
        self.assertEqual(st, 200)
        text = body.decode()
        self.assertIn("Good ", text)
        self.assertNotIn("%", text.split("<main")[1].split("</main>")[0])
        st, _h, body = self.request("GET", "/?month=2026-02", cookie=tok)
        self.assertEqual(st, 200)
        self.assertIn("February 2026", body.decode())
        self.add_job()
        st, _h, body = self.request("GET", "/", cookie=tok)
        self.assertIn('class="hm-card hm-week"', body.decode())  # the heat grid lives on Home now
        st, _h, body = self.request("GET", "/?month=garbage", cookie=tok)
        self.assertEqual(st, 200)


if __name__ == "__main__":
    unittest.main()


class HomeNeedsTileEmailTests(unittest.TestCase):
    def test_tile_number_counts_email_asks_like_the_badge(self):
        from datetime import datetime, timezone
        from job_applier.web import pages_home
        html = pages_home.needs_tile([], 2, datetime(2026, 12, 28, 9, tzinfo=timezone.utc), n_email=3)
        self.assertIn('<div class="hm-bignum">5</div>', html)
