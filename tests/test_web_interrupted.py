"""A110: a hand-off whose browser page is gone (the app was restarted) is 'interrupted': one plain line, Start again
and Skip, never the dead live-view page. Fake workers only: no Playwright, no network, nothing is submitted."""

from __future__ import annotations

import json
import sqlite3
import unittest

from job_applier.apply import handoff
from job_applier.web import board, review, worker

from .test_web_review import ReviewBase
from .webtest_util import FakePage, WebBase, wait_for

DEAD = ("Type", "typebox", "js-key", "Continue", "The browser page on the Mac", 'id="live"')


class InterruptedTests(ReviewBase):
    required: dict = {}
    parkedobjs: dict = {}

    def stranded(self, title="Business Analyst", status="needs_you"):
        """A job the old app left at a hand-off: the row says needs_you, a stale wait row says waiting, no page."""
        j = self.add_job(title)
        self.db.select_job(j.job_id)
        self.db.set_selection(j.job_id, status, "1 question only you can answer")
        conn = handoff._connect(self.data)
        conn.execute("INSERT INTO handoff (job_id, company, reason, page_kind, started_at, expires_at, status) VALUES (?, 'Acme', 'needs_input', '', "
                     "'2026-12-26T10:00:00+00:00', '2099-01-01T00:00:00+00:00', 'waiting')", (j.job_id,))
        conn.commit()
        conn.close()
        return j

    def live(self, j):
        return self.request("GET", f"/live/{board.job_ref(j.job_id)}", cookie=self.token)

    def test_restart_reconcile_marks_it_interrupted_and_keeps_everything(self):
        j = self.stranded()
        self.packet(j)
        folder_files = sorted(p.name for p in __import__("job_applier.packet.export", fromlist=["x"]).job_folder(self.settings, j, "Acme").iterdir())
        w2 = worker.Worker(self.settings, backend=self.backend)  # a new app process: nothing parked
        self.addCleanup(w2.stop)
        w2.start()
        self.assertTrue(wait_for(lambda: self.db.get_selection(j.job_id)["status"] == "interrupted"))
        row = self.db.get_selection(j.job_id)
        self.assertEqual(row["message"], "The form closed when the app restarted. Start it again to pick up where it left off.")
        self.assertEqual(handoff.list_waiting(self.data), [])  # the stale wait no longer claims a page
        self.assertEqual(folder_files, sorted(p.name for p in __import__("job_applier.packet.export", fromlist=["x"]).job_folder(self.settings, j, "Acme").iterdir()))
        self.assertTrue(review.load_plan_checked(self.settings, j.job_id).fills)  # answers kept
        self.assertEqual(self.backend.submitted, [])

    def test_reconcile_keeps_a_page_that_is_really_open(self):
        j = self.stranded()
        self.assertEqual(worker.reconcile_interrupted(self.db, self.data, {j.job_id}), [])
        self.assertEqual(self.db.get_selection(j.job_id)["status"], "needs_you")

    def test_handoff_page_with_nothing_parked_shows_only_start_again_and_skip(self):
        j = self.stranded()
        worker.reconcile_interrupted(self.db, self.data)
        st, _, data = self.live(j)
        text = data.decode()
        self.assertEqual(st, 200)
        self.assertIn("The form closed when the app restarted", text)
        self.assertIn("Start again", text)
        self.assertIn("Skip this job", text)
        for dead in DEAD:
            self.assertNotIn(dead, text)
        for dead in ("no longer waiting", "not waiting at a step"):
            self.assertNotIn(dead, text)
        self.assertEqual(text.count('class="primary js-again"'), 1)

    def test_needs_you_without_reconcile_is_also_never_the_dead_page(self):
        j = self.stranded()  # still needs_you, nothing parked, a stale wait row
        text = self.live(j)[2].decode()
        self.assertIn("Start again", text)
        self.assertNotIn("typebox", text)
        needs = self.request("GET", "/needs", cookie=self.token)[2].decode()
        self.assertIn("Start again", needs)
        q = self.request("GET", "/queue", cookie=self.token)[2].decode()
        self.assertIn("Start again", q)

    def test_old_queue_row_without_a_form_offers_the_posting_not_start_again_first(self):
        j = self.add_job("Embedded")
        self.db.set_queue(j.job_id, "needs_human", reason="no_form", detail="I can't find the application form.")
        text = self.live(j)[2].decode()
        self.assertIn("We couldn&#x27;t find the application form on this page.", text.replace("&#39;", "&#x27;"))
        self.assertIn("Open the posting", text)
        self.assertIn('target="_blank"', text)
        self.assertIn("Mark as applied", text)
        self.assertIn("Skip this job", text)
        self.assertNotIn('class="primary js-again"', text)  # a re-run would fail the same way
        self.assertNotIn("typebox", text)

    def test_mark_as_applied_records_it_and_leaves_needs_you(self):
        j = self.add_job("Embedded")
        self.db.set_queue(j.job_id, "needs_human", reason="no_form", detail="x")
        st, out = self.api(f"/api/needs/{board.job_ref(j.job_id)}/applied", {}, self.token, self.csrf)
        self.assertEqual((st, out["ok"]), (200, True))
        self.assertIsNotNone(self.db.get_application(j.job_id))
        self.assertNotIn("Embedded", self.request("GET", "/needs", cookie=self.token)[2].decode())
        self.assertEqual(self.backend.submitted, [])

    def test_start_again_requeues_and_parks_a_fresh_page_without_submitting(self):
        j = self.stranded()
        self.packet(j)
        worker.reconcile_interrupted(self.db, self.data)
        st, out = self.api(f"/api/review/{board.job_ref(j.job_id)}/reopen", {}, self.token, self.csrf)
        self.assertEqual((st, out["ok"]), (200, True))
        self.assertTrue(wait_for(lambda: j.job_id in self.w.parked and self.w.idle.is_set()))
        self.assertEqual(self.reopened, [j.job_id])
        self.assertEqual(self.db.get_selection(j.job_id)["status"], "ready_to_review")
        self.assertEqual(self.backend.submitted, [])

    def test_skip_this_job_still_works_with_nothing_parked(self):
        j = self.stranded()
        worker.reconcile_interrupted(self.db, self.data)
        st, out = self.api(f"/api/skip", {"ref": board.job_ref(j.job_id)}, self.token, self.csrf)
        self.assertEqual((st, out["ok"]), (200, True))
        self.assertEqual(self.db.get_selection(j.job_id)["status"], "skipped")

    def test_continue_with_nothing_parked_says_start_again_not_nothing(self):
        j = self.stranded()
        st, out = self.api("/api/continue", {"ref": board.job_ref(j.job_id)}, self.token, self.csrf)
        self.assertEqual(st, 409)
        self.assertTrue(out.get("reopen"))
        self.assertIn("Start it again", out["message"])

    def test_live_page_swaps_when_its_page_disappears_while_open(self):
        j = self.stranded()
        self.db.set_selection(j.job_id, "needs_you", "q")
        ref = board.job_ref(j.job_id)
        hand = worker.WebHandoff(data_dir=self.data, company="Acme", job_id=j.job_id)
        hand.page = FakePage()
        self.w.waiting[j.job_id] = hand
        text = self.live(j)[2].decode()
        self.assertIn('id="live"', text)  # the live view while the page exists
        self.assertRegex(text, r'id="lost"[^>]* hidden')  # the swap target is ready, hidden
        self.assertFalse(json.loads(self.request("GET", f"/api/review/{ref}/state", cookie=self.token)[2])["reopen"])
        del self.w.waiting[j.job_id]  # the page is gone
        self.assertEqual(self.request("GET", f"/api/live/{ref}/frame", cookie=self.token)[0], 409)
        state = json.loads(self.request("GET", f"/api/review/{ref}/state", cookie=self.token)[2])
        self.assertTrue(state["reopen"])
        self.assertIn("Start it again", state["line"])
        js = self.request("GET", "/static/live.js", cookie=self.token)[2].decode()
        self.assertIn("lost.hidden = false", js)

    def test_closed_posting_is_retired_and_says_so_with_no_start_again(self):
        j = self.stranded()
        worker.reconcile_interrupted(self.db, self.data)
        self.db.conn.execute("UPDATE jobs SET is_open = 0, closed_at = '2026-12-23T00:00:00+00:00' WHERE job_id = ?", (j.job_id,))
        self.db.conn.commit()
        text = self.live(j)[2].decode()
        self.assertIn("This posting has closed", text)
        self.assertNotIn("Start again", text)
        self.assertNotIn("Acme: Business", self.request("GET", "/needs", cookie=self.token)[2].decode())
        self.assertEqual(self.db.get_selection(j.job_id)["status"], "skipped")
        st, out = self.api(f"/api/review/{board.job_ref(j.job_id)}/reopen", {}, self.token, self.csrf)
        self.assertNotEqual(st, 200)

    def test_submit_is_refused_for_an_interrupted_job(self):
        j = self.stranded()
        worker.reconcile_interrupted(self.db, self.data)
        st, out = self.submit(j)
        self.assertEqual(st, 409)
        self.assertEqual(self.backend.submitted, [])


if __name__ == "__main__":
    unittest.main()
