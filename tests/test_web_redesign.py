"""A111 redesign: the Board's week queries, Needs-you kinds, History page, nav and wording. Made-up data only."""

from __future__ import annotations

import re
import unittest
from datetime import date, datetime, timezone

from job_applier.models import AppStatus, Application
from job_applier.web import board, outcomes, stats, views

from .webtest_util import WebBase


class _S:
    def __init__(self, first_seen):
        self.first_seen = first_seen


def _role(iso):
    return {"state": _S(iso)}


class StatsTests(unittest.TestCase):
    def test_week_start_is_sunday(self):
        self.assertEqual(stats.week_start(date(2026, 12, 26)), date(2026, 12, 20))  # a Saturday
        self.assertEqual(stats.week_start(date(2026, 12, 20)), date(2026, 12, 20))  # a Sunday

    def test_first_seen_counts_and_week_compare(self):
        today = date(2026, 12, 26)
        local = datetime(2026, 12, 26, 12, 0).astimezone().isoformat()
        prev = datetime(2026, 12, 19, 12, 0).astimezone().isoformat()
        per = stats.first_seen_counts([_role(local), _role(local), _role(prev), _role("")])
        self.assertEqual(per[today], 2)
        cmp_ = stats.week_compare(per, today)
        self.assertEqual((cmp_["today_n"], cmp_["this_total"], cmp_["last_total"]), (2, 2, 1))
        self.assertEqual(len(cmp_["days"]), 7)
        self.assertEqual(cmp_["days"][-1]["last"], 1)  # Saturday Dec 19, same weekday last week
        self.assertTrue(cmp_["days"][-1]["today"])

    def test_future_days_have_no_value(self):
        cmp_ = stats.week_compare({}, date(2026, 12, 22))  # a Tuesday
        self.assertIsNone(cmp_["days"][6]["this"])
        self.assertEqual(cmp_["days"][2]["this"], 0)

    def test_heat_grid_shape_levels_and_applied_dots(self):
        today = date(2026, 12, 26)
        grid = stats.heat_grid({date(2026, 12, 26): 12, date(2026, 12, 25): 1}, {date(2026, 12, 24)}, today)
        self.assertEqual([len(w["cells"]) for w in grid], [7] * 5)
        last = grid[-1]["cells"]
        self.assertEqual(last[-1]["date"], "2026-12-26")
        self.assertEqual(last[-1]["level"], 4)
        self.assertEqual(last[-2]["level"], 1)
        self.assertTrue(last[-3]["applied"])
        self.assertEqual(grid[0]["cells"][0]["date"], "2026-11-22")

    def test_after_apply_counts_and_followups(self):
        def app(i, st, nxt=""):
            return Application(application_id=f"a{i}", job_id=f"j{i}", company=f"Co{i}", role="Dev", status=st, next_action_date=nxt)
        apps = [app(1, AppStatus.APPLIED, "2026-12-27"), app(2, AppStatus.APPLIED, "2026-12-20"), app(3, AppStatus.INTERVIEW, "2027-03-01"),
                app(4, AppStatus.OFFER, "2026-12-27"), app(5, AppStatus.ASSESSMENT), app(6, AppStatus.REJECTED, "2026-12-27")]
        counts = {x["key"]: x["n"] for x in stats.after_apply_counts(apps)}
        self.assertEqual(counts, {"applied": 2, "assessment": 1, "interview": 1, "offer": 1})
        fu = stats.followups_due(apps, date(2026, 12, 26))
        self.assertEqual([f["company"] for f in fu], ["Co2", "Co1"])  # overdue first; a far date, offers and no-dates are left out
        self.assertTrue(fu[0]["overdue"])


class BoardHelpersTests(unittest.TestCase):
    def test_needs_kinds_name_the_action(self):
        k = board.needs_kind({"text": "1 question only you can answer", "reason": "needs_input"})
        self.assertEqual((k["chip"], k["action"]), ("Question", "Answer 1 question"))
        self.assertEqual(board.needs_kind({"text": "3 questions only you can answer"})["action"], "Answer 3 questions")
        self.assertEqual(board.needs_kind({"text": "Create your Acme account", "reason": "login"})["action"], "Create account")
        self.assertEqual(board.needs_kind({"text": "Sign in to Acme", "reason": "login"})["action"], "Sign in")
        self.assertEqual(board.needs_kind({"text": "x", "lost": True, "kind": "lost"})["action"], "Resume")
        nf = board.needs_kind({"text": "x", "lost": True, "kind": "noform"})
        self.assertEqual((nf["chip"], nf["action"]), ("No form found", "Open the posting"))

    def test_progress_and_waiting_words(self):
        rows = [{"status": s} for s in ("filling", "tailoring", "selected", "ready_to_review", "ready_to_review", "needs_you")]
        n = board.progress_counts(rows)
        self.assertEqual(board.progress_line(n), "1 filling · 1 tailoring · 1 waiting to start · 2 ready to check")
        self.assertEqual(n["needs"], 1)
        self.assertEqual([board.span_words(m) for m in (0.2, 22, 60, 200, 1500, 3000)], ["just now", "22 min", "60 min", "3 h", "25 h", "2 days"])

    def test_labels_use_the_new_words(self):
        self.assertEqual(board.label("ready_to_review"), "ready to check")
        self.assertEqual(board.label("submitted"), "sent")


class HistorySummaryTests(unittest.TestCase):
    def _rows(self, keys):
        return [{"key": k, "submitted_at": "2026-12-01", "company": "C", "title": "T", "ref": f"{i:08x}", "due": False,
                 "next_follow_up": "", "url": "", "files": []} for i, k in enumerate(keys)]

    def test_counts_and_response_rate(self):
        sm = outcomes.history_summary(self._rows(["applied", "applied", "interview", "offer", "rejected", "withdrawn"]))
        self.assertEqual((sm["total"], sm["interviews"], sm["offers"]), (6, 1, 1))
        self.assertEqual(sm["rate"], 60)  # 3 replies of 5 (the withdrawn one is left out)
        self.assertIsNone(outcomes.history_summary([])["rate"])

    def test_months_stages_and_escaping(self):
        rows = self._rows(["applied", "assessment"])
        rows[0].update(company="<b>Evil</b>", submitted_at="2026-11-30")
        html = outcomes.applied_fragment(rows)
        self.assertNotIn("<b>Evil</b>", html)
        self.assertLess(html.index("December 2026") if "December 2026" in html else html.index("November 2026"), len(html))
        self.assertIn("November 2026", html)
        for label in ("Sent", "Online test", "Interview", "Offer", "Employer said no", "Withdrawn"):
            self.assertIn(label, html)
        self.assertEqual(outcomes.stage_status("Online test").value, "assessment")
        self.assertEqual(outcomes.stage_status("Employer said no").value, "rejected")


class RedesignRouteTests(WebBase):
    def setUp(self):
        super().setUp()
        self.token, self.csrf = self.pair()
        j = self.add_job()
        self.db.upsert_application(Application(application_id="app-1", job_id=j.job_id, company="Acme", role="Software Engineer",
                                               url="https://example.com/j1", status=AppStatus.INTERVIEW, date_applied="2026-12-20"))

    def get(self, path):
        st, _, body = self.request("GET", path, cookie=self.token)
        return st, body.decode()

    def test_history_and_applied_show_the_same_page(self):
        for old in ("/history", "/applied"):  # UI reorg: both old addresses now open the Sent tab of Applications
            st, hd, _ = self.request("GET", old, cookie=self.token)
            self.assertEqual((st, hd["location"]), (303, "/applications?tab=sent"))
        for path in ("/applications?tab=sent",):
            st, html = self.get(path)
            self.assertEqual(st, 200)
            self.assertIn("<h1 class=\"ph\">Applications", html)  # heading is now Applications (Sent tab)
            self.assertIn('class="stagesel st-interview"', html)
            self.assertIn('data-hstage="interview"', html)
            self.assertIn('href="https://example.com/j1"', html)
        self.assertIn('data-stage="offer"', self.get("/applications?tab=sent&stage=offer")[1])  # a Board link opens pre-filtered
        self.assertIn('id="hsearch" value="acme"', self.get("/applications?tab=sent&q=acme")[1])

    def test_nav_and_wording(self):
        _, html = self.get("/")
        side = re.search(r'<nav class="side".*?</nav>', html, re.S).group(0)
        names = re.findall(r'<span class="nl">([^<]+)</span>', side)
        # UI reorg (A-IA): two groups, Daily and Review
        self.assertEqual(names, ["Home", "Discover", "Applications", "Needs you", "Insights", "Profile", "Settings"])
        self.assertIn(">Daily<", side)
        self.assertIn(">Review<", side)
        self.assertNotIn(">Rejected<", side)
        self.assertNotIn(">Queue<", side)
        _, disc = self.get("/discover")
        self.assertIn("Tailor &amp; apply 0 picked", disc)
        self.assertIn("Filtered out", disc)

    def test_applications_page_and_fragment(self):
        st, html = self.get("/applications?tab=progress")  # nothing in flight, so the bare URL opens Sent
        self.assertIn("<title>Applications</title>", html)
        self.assertIn("apps.js", html)
        self.assertIn("Remembered on this device only", html)
        st, frag = self.get("/applications?fragment=1")
        self.assertNotIn("<html", frag)
        self.assertIn("After you apply", frag)
        self.assertIn("See all in Sent", frag)  # History became the Sent tab (UI reorg)

    def test_old_addresses_redirect_with_the_query_kept(self):
        for old, new in (("/queue", "/applications"), ("/queue?fragment=1", "/applications?fragment=1"),
                         ("/history?stage=offer", "/applications?tab=sent&stage=offer"), ("/applied", "/applications?tab=sent"),
                         ("/rejected?window=week", "/discover?view=filtered&window=week"),
                         ("/unconfirmed", "/discover?view=unconfirmed"), ("/devices", "/settings#devices"),
                         ("/board", "/discover"), ("/?view=roles", "/discover")):
            st, hd, _ = self.request("GET", old, cookie=self.token)
            self.assertEqual((st, hd.get("location")), (303, new), old)
        for path in ("/", "/discover", "/applications", "/applications?tab=sent", "/needs", "/insights", "/profile",
                     "/settings", "/discover?view=filtered", "/discover?view=unconfirmed", "/review", "/manual",
                     "/companies/add", "/suggestions"):
            self.assertEqual(self.get(path)[0], 200, path)
        st, _, _ = self.request("POST", "/queue", cookie=self.token)  # POSTs are never redirected
        self.assertNotEqual(st, 303)

    def test_rejected_page_title_says_filtered_out(self):
        self.assertIn("Filtered out", self.get("/discover?view=filtered")[1])

    def test_history_links_the_resume_that_was_sent(self):
        from job_applier.web import review
        job = self.db.get_job(self.db.list_applications()[0].job_id)
        folder = review.packet_folder(self.settings, job, "Acme")
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "resume.pdf").write_bytes(b"%PDF-1.4 demo")
        html = self.get("/applications?tab=sent")[1]
        self.assertRegex(html, r'href="/review/[0-9a-f]{8}/file/resume\.pdf"')
        self.assertNotIn("Cover note", html)  # no cover file was kept, so no link


class RankMemoTests(unittest.TestCase):
    def test_memo_hits_and_invalidates_on_criteria_or_job_change(self):
        from job_applier.models import Job
        from job_applier.pipeline import rank
        job = Job(job_id="j1", source="x", source_job_id="1", company_id="c", title="Software Engineer", url="https://x.example/1", description_text="python")
        st = type("S", (), {"job": job, "first_seen": "2026-12-20T10:00:00+00:00"})()
        calls = []

        def scorer(j):
            calls.append(1)
            return 3
        scorer.cache_key = 1
        row = lambda years, flags=(): {"job_id": "j1", "state": st, "years_n": years, "flags": flags, "company_id": "c", "company": "Acme", "title": "x"}
        rank._RANK_MEMO.clear()
        rank.rank_roles([row(2)], scorer=scorer)
        n = len(calls)
        rank.rank_roles([row(2)], scorer=scorer)
        self.assertEqual(len(calls), n)  # second load: from the memo
        rank.rank_roles([row(5)], scorer=scorer)  # a criteria change moves the years the row carries
        self.assertGreater(len(calls), n)
        n = len(calls)
        job.description_text = "python and more"
        rank.rank_roles([row(5)], scorer=scorer)
        self.assertGreater(len(calls), n)
        self.assertEqual(views._why({"years": "Requires 0-2 years of experience", "maybe": ""}, 3).count("Requires"), 0)


if __name__ == "__main__":
    unittest.main()
