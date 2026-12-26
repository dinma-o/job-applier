"""Web app W2: the Review page, packet files, Submit/Hold/Skip, parking and reopen, and Home Screen app support.
No Playwright, no network, no model."""

from __future__ import annotations

import json
import os
import threading
import unittest

from job_applier.apply import session
from job_applier.apply.fields import FieldFill, FillPlan
from job_applier.packet import export
from job_applier.config import WebSettings
from job_applier.web import board, review, worker

from .webtest_util import FakeBackend, FakePage, FakeParked, WebBase, wait_for

RESUME = b"%PDF-1.4 fake resume"


class ReviewBase(WebBase):
    def setUp(self):
        super().setUp()
        self.settings.web = WebSettings(max_open_reviews=3)
        self.alerts: list[tuple] = []
        self.pages: dict[str, FakePage] = {}
        self.reopened: list[str] = []
        self.backend = FakeBackend(self.script)
        self.w = worker.Worker(self.settings, backend=self.backend,
                               alert=lambda settings, company, words, path, key: self.alerts.append((company, words, path)))
        self.addCleanup(self.w.stop)
        self.app.worker = self.w
        self.w.start()
        self.token, self.csrf = self.pair()

    # the fake fill: park at review like cli._apply_one + browser._finish do
    def script(self, job_id, report, hooks):
        parked = FakeParked(self.pages.setdefault(job_id, FakePage()), required_empty=self.required.get(job_id, []))
        if hooks.reopen:
            self.reopened.append(job_id)
            if hooks.park(parked) == "submit":
                self.backend.submitted.append((job_id, threading.current_thread().name))
                return "submitted", ""
            return "ready_to_review", ""
        hooks.park(parked)
        self.parkedobjs[job_id] = parked
        return "ready_to_review", "filled"

    required: dict = {}
    parkedobjs: dict = {}

    def make_ready(self, title="Software Engineer", fill=True):
        j = self.add_job(title)
        self.db.select_job(j.job_id)
        return j

    def packet(self, job, secret="hunter2-xyz"):
        folder = export.job_folder(self.settings, job, "Acme")
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "filled.png").write_bytes(b"\x89PNG fake")
        (folder / "Resume Acme (abc).pdf").write_bytes(RESUME)
        (folder / "cover-note.txt").write_text("Dear Acme")
        plan = FillPlan(job.job_id, fills=[
            FieldFill("#n", "text", "Full name", "Pat Example", "profile"),
            FieldFill("#h", "text", "Hybrid days", "3", "llm", needs_review=True, note="guessed"),
            FieldFill("#p", "password", "Create password", secret, "profile"),
            FieldFill("#t", "text", "Account PIN", secret, "profile")],
            manual=[FieldFill("#g", "text", "GPA", "", "manual", note="Only you know this")])
        session.save_plan(plan, self.settings)
        return folder

    def run_jobs(self, *jobs):
        for j in jobs:
            self.db.select_job(j.job_id)
        self.w.start_batch()
        self.assertTrue(self.w.idle.wait(10))

    def ticks(self, job):
        """The ids the page would send after the owner ticked every 'I checked this' box."""
        try:
            return [i["id"] for i in review.ack_items(session.load_plan(self.settings, job.job_id))]
        except Exception:  # noqa: BLE001
            return []

    def plan_token(self, job):
        """The plan hash the page would carry (data-plan) for the saved plan."""
        try:
            return review.plan_hash(session.load_plan(self.settings, job.job_id))
        except Exception:  # noqa: BLE001
            return ""

    def reopen(self, job):
        return self.api(f"/api/review/{board.job_ref(job.job_id)}/reopen", {}, self.token, self.csrf)

    def audit(self):
        p = self.data / "web_audit.log"
        return p.read_text() if p.exists() else ""

    def submit(self, job, body=None, csrf=True):
        body = dict(body or {"confirm": "submit"})
        body.setdefault("plan", self.plan_token(job))
        if "acks" not in body and body.get("confirm") == "submit":
            body["acks"] = self.ticks(job)
        return self.api(f"/api/review/{board.job_ref(job.job_id)}/submit", body, self.token, self.csrf if csrf else None)


class ReviewPageTests(ReviewBase):
    def setUp(self):
        super().setUp()
        self.required = {}
        self.parkedobjs = {}

    def test_page_renders_plan_without_secrets(self):
        j = self.add_job()
        self.packet(j, "hunter2-xyz")
        self.run_jobs(j)
        ref = board.job_ref(j.job_id)
        st, _, data = self.request("GET", f"/review/{ref}", cookie=self.token)
        text = data.decode()
        self.assertEqual(st, 200)
        for want in ("Full name", "Pat Example", "Hybrid days", "Check this: guessed", "Left for you", "GPA",
                     "Only you know this", "Tailored resume", "Cover note", f"/review/{ref}/file/filled.png",
                     "Submit", "Hold", "Skip", "/static/review.js"):
            self.assertIn(want, text)
        self.assertNotIn("hunter2-xyz", text)  # password and PIN values are hidden
        self.assertIn("(hidden)", text)
        self.assertNotIn("<script>", text)

    def test_review_tab_lists_ready_jobs(self):
        j = self.add_job("Platform Engineer")
        self.run_jobs(j)
        text = self.request("GET", "/review", cookie=self.token)[2].decode()
        self.assertIn("Platform Engineer", text)
        self.assertIn(f"/review/{board.job_ref(j.job_id)}", text)

    def test_unknown_or_not_ready_job_is_not_found(self):
        j = self.add_job()
        self.assertEqual(self.request("GET", f"/review/{board.job_ref(j.job_id)}", cookie=self.token)[0], 404)
        self.assertEqual(self.request("GET", "/review/00000000", cookie=self.token)[0], 404)
        self.assertEqual(self.request("GET", f"/review/{board.job_ref(j.job_id)}")[0], 303)  # not paired


class PacketFileTests(ReviewBase):
    def test_serves_only_files_in_the_packet_folder(self):
        j = self.add_job()
        folder = self.packet(j)
        self.run_jobs(j)
        ref = board.job_ref(j.job_id)
        st, hd, data = self.request("GET", f"/review/{ref}/file/filled.png", cookie=self.token)
        self.assertEqual((st, hd["content-type"], data), (200, "image/png", b"\x89PNG fake"))
        st, hd, data = self.request("GET", f"/review/{ref}/file/Resume%20Acme%20%28abc%29.pdf", cookie=self.token)
        self.assertEqual((st, hd["content-type"], data), (200, "application/pdf", RESUME))
        self.assertEqual(self.request("GET", f"/review/{ref}/file/cover-note.txt", cookie=self.token)[0], 200)
        self.assertEqual(self.request("GET", f"/review/{ref}/file/filled.png")[0], 303)  # needs a paired device
        outside = self.root / "outside.png"
        outside.write_bytes(b"secret")
        os.symlink(outside, folder / "link.png")
        (folder / "notes.json").write_text("{}")
        for name in ("..%2Foutside.png", "..%2F..%2F..%2Fetc%2Fpasswd", "%2Fetc%2Fpasswd", "link.png", "notes.json",
                     "web-review.json", "missing.png", "sub%2Ffilled.png", "....//filled.png", "filled.png%00.txt"):
            st, _, data = self.request("GET", f"/review/{ref}/file/{name}", cookie=self.token)
            self.assertEqual(st, 404, name)
            self.assertNotIn(b"secret", data)

    def test_safe_file_unit(self):
        import tempfile
        from pathlib import Path
        with tempfile.TemporaryDirectory() as t:
            d = Path(t) / "pk"
            d.mkdir()
            (d / "a.png").write_bytes(b"x")
            self.assertIsNotNone(review.safe_file(d, "a.png"))
            for bad in ("../a.png", "/a.png", "a.png/", "x.exe", "", ".png", "a\\b.png"):
                self.assertIsNone(review.safe_file(d, bad), bad)


class SubmitTests(ReviewBase):
    def setUp(self):
        super().setUp()
        self.required = {}
        self.parkedobjs = {}

    def ready(self):
        j = self.add_job()
        self.packet(j)
        self.run_jobs(j)
        self.assertIn(j.job_id, self.w.parked)
        return j

    def test_approve_is_submit_only_after_a_recorded_confirmation(self):
        self.assertEqual(self.w.approve("x"), "hold")
        self.w.decisions["x"] = ("submit", False)
        self.assertEqual(self.w.approve("x"), "submit")
        self.assertEqual(self.w.approve("x"), "hold")  # used once

    def test_submit_needs_exact_word_csrf_and_state(self):
        j = self.ready()
        self.assertEqual(self.submit(j, csrf=False)[0], 403)
        for word in ("", "yes", "SUBMIT", "submit now", "Submit", None):
            st, out = self.submit(j, {"confirm": word})
            self.assertEqual(st, 400, word)
        self.assertEqual(self.backend.submitted, [])
        self.assertTrue(self.pages[j.job_id].calls == [] or ("close",) not in self.pages[j.job_id].calls)
        other = self.add_job("Other Engineer")  # never run: not waiting for review
        self.assertEqual(self.submit(other)[0], 409)
        self.assertEqual(self.backend.submitted, [])

    def test_submit_runs_on_the_worker_thread_and_is_audited(self):
        j = self.ready()
        st, out = self.submit(j)
        self.assertEqual((st, out["ok"], out["status"]), (200, True, "submitted"))
        self.assertEqual(self.backend.submitted, [(j.job_id, "job-applier-worker")])
        self.assertEqual(self.db.get_selection(j.job_id)["status"], "submitted")
        self.assertTrue(self.pages[j.job_id].closed)
        self.assertNotIn(j.job_id, self.w.parked)
        audit = (self.data / "web_audit.log").read_text()
        self.assertIn(f" submit {board.job_ref(j.job_id)}", audit)
        self.assertNotIn("hunter2", audit)
        self.assertEqual(self.submit(j)[0], 409)  # no longer waiting: a second Submit is refused

    def test_required_empty_gate_needs_the_owner_tick(self):
        j = self.add_job()
        self.packet(j)
        self.required = {j.job_id: ["Hybrid days"]}
        self.run_jobs(j)
        ref = board.job_ref(j.job_id)
        self.assertEqual(self.db.get_selection(j.job_id)["status"], "ready_to_review")
        page = self.request("GET", f"/review/{ref}", cookie=self.token)[2].decode()
        self.assertIn("Required fields are still empty", page)
        self.assertIn("Hybrid days", page)
        self.assertIn('id="ack"', page)
        st, out = self.submit(j)
        self.assertEqual(st, 409)
        self.assertEqual(self.backend.submitted, [])
        st, out = self.submit(j, {"confirm": "submit", "ack": True})
        self.assertEqual(st, 200)
        self.assertEqual(len(self.backend.submitted), 1)
        self.assertIn(":ack", (self.data / "web_audit.log").read_text())

    def test_live_recheck_blocks_submit_when_fields_are_still_empty(self):
        j = self.ready()
        self.backend.empty = ["Phone"]
        st, out = self.submit(j)
        self.assertEqual(st, 409)
        self.assertIn("still empty", out["message"])
        self.assertEqual(self.backend.submitted, [])
        self.assertIn(j.job_id, self.w.parked)  # the page stays open
        self.backend.empty = []
        self.assertEqual(self.submit(j)[0], 200)

    def test_hold_keeps_the_page_open_and_skip_closes_it(self):
        a, b = self.add_job("Engineer A"), self.add_job("Engineer B")
        self.run_jobs(a, b)
        ra, rb = board.job_ref(a.job_id), board.job_ref(b.job_id)
        self.assertEqual(self.api(f"/api/review/{ra}/hold", {}, self.token, self.csrf)[0], 200)
        self.assertEqual(self.api(f"/api/review/{rb}/skip", {}, self.token, self.csrf)[0], 200)
        self.assertEqual(self.db.get_selection(a.job_id)["status"], "held")
        self.assertEqual(self.db.get_selection(b.job_id)["status"], "skipped")
        self.assertEqual(self.db.get_queue(a.job_id)["status"], "held")
        self.assertEqual(self.db.get_queue(b.job_id)["status"], "skipped")
        self.assertFalse(self.pages[a.job_id].closed)
        self.assertTrue(self.pages[b.job_id].closed)
        self.assertEqual(self.backend.submitted, [])
        self.assertEqual(self.api(f"/api/review/{ra}/hold", {}, self.token, None)[0], 403)

    def test_server_forwards_acks_and_refuses_unticked_risky_answers(self):
        j = self.ready()
        self.assertTrue(self.ticks(j))
        st, out = self.submit(j, {"confirm": "submit", "acks": []})
        self.assertEqual(st, 409)
        self.assertIn("I checked this", out["message"])
        self.assertEqual(self.backend.submitted, [])
        st, out = self.submit(j, {"confirm": "submit", "acks": "not-a-list"})
        self.assertEqual(st, 409)
        self.assertEqual(self.submit(j)[0], 200)
        self.assertEqual(len(self.backend.submitted), 1)

    def test_review_page_shows_ack_panel(self):
        j = self.ready()
        page = self.request("GET", f"/review/{board.job_ref(j.job_id)}", cookie=self.token)[2].decode()
        self.assertIn('id="ackpanel"', page)
        self.assertIn("data-ackid", page)

    def test_ticks_come_before_submit_and_skip_is_apart_from_it(self):
        j = self.ready()
        page = self.request("GET", f"/review/{board.job_ref(j.job_id)}", cookie=self.token)[2].decode()
        self.assertLess(page.index('id="ackpanel"'), page.index('id="submitbtn"'))
        self.assertLess(page.index('id="submitbtn"'), page.index('id="skipbtn"'))
        self.assertLess(page.index('id="submitbtn"'), page.index("What was filled"))  # the long table comes after the buttons
        self.assertIn('id="submithint"', page)
        self.assertIn("Submit unlocks when you have ticked every box above.", page)
        self.assertIn('class="rvsum"', page)  # "Before you submit: 1 answer to check ..."
        self.assertIn("1 answer to check", page)
        self.assertNotIn("<script>", page)

    def test_each_button_has_its_own_result_line_beside_it(self):
        j = self.ready()
        page = self.request("GET", f"/review/{board.job_ref(j.job_id)}", cookie=self.token)[2].decode()
        self.assertIn('id="actmsg" role="status"', page)
        self.assertIn('id="skipmsg" role="status"', page)
        self.assertIn("/static/ui.js", page)
        js = self.request("GET", "/static/review.js")[2].decode()
        self.assertNotIn("window.confirm", js)
        self.assertNotIn("alert(", js)
        self.assertNotIn('"Refused."', js)

    def test_a_greyed_submit_says_why_when_the_worker_is_off(self):
        j = self.ready()
        self.app.worker = None
        page = self.request("GET", f"/review/{board.job_ref(j.job_id)}", cookie=self.token)[2].decode()
        self.assertIn("Submit is off here: the app is in viewing-only mode.", page)
        st, out = self.api(f"/api/review/{board.job_ref(j.job_id)}/hold", {}, self.token, self.csrf)
        self.assertEqual(st, 503)
        self.assertIn("viewing-only", out["message"])

    def test_recheck_route_needs_auth_and_csrf_and_calls_the_worker(self):
        j = self.ready()
        path = f"/api/review/{board.job_ref(j.job_id)}/recheck"
        self.assertEqual(self.api(path, {}, None, None)[0], 401)
        self.assertEqual(self.api(path, {}, self.token, None)[0], 403)
        st, out = self.api(path, {}, self.token, self.csrf)
        self.assertEqual(st, 200)
        self.assertTrue(out["ok"])
        self.assertIn("Re-checked", out["message"])
        self.assertEqual(self.backend.submitted, [])
        self.assertIn(j.job_id, self.w.parked)

    def test_alert_for_ready_to_review_links_to_the_review_page_only(self):
        j = self.ready()
        self.assertEqual(self.alerts[-1], ("Acme", "ready to review", f"/review/{board.job_ref(j.job_id)}"))


class ParkingTests(ReviewBase):
    def setUp(self):
        super().setUp()
        self.required = {}
        self.parkedobjs = {}
        self.settings.web = WebSettings(max_open_reviews=1)

    def test_pages_beyond_the_cap_are_closed_and_the_worker_goes_on(self):
        jobs = [self.add_job(f"Engineer {i}") for i in range(3)]
        for j in jobs:
            self.packet(j)
        self.run_jobs(*jobs)
        self.assertEqual([self.parkedobjs[j.job_id].keep for j in jobs], [True, False, False])
        self.assertEqual(set(self.w.parked), {jobs[0].job_id})
        msgs = [self.db.get_selection(j.job_id)["message"] for j in jobs]
        self.assertIn("waiting for your review", msgs[0])
        self.assertIn("page is closed", msgs[1])
        self.assertEqual([self.db.get_selection(j.job_id)["status"] for j in jobs], ["ready_to_review"] * 3)
        self.assertFalse(review.read_state(export.job_folder(self.settings, jobs[1], "Acme"))["open"])

    def test_submit_on_a_closed_one_reopens_but_never_submits_in_that_step(self):
        jobs = [self.add_job(f"Engineer {i}") for i in range(2)]
        for j in jobs:
            self.packet(j)
        self.run_jobs(*jobs)
        closed = jobs[1]
        self.assertNotIn(closed.job_id, self.w.parked)
        self.assertEqual(self.reopened, [])
        st, out = self.submit(closed)
        self.assertEqual(st, 409)  # nothing is open: Submit is refused, the owner is told to re-open
        self.assertEqual(self.reopen(closed)[0], 200)
        self.assertTrue(wait_for(lambda: closed.job_id in self.w.parked))
        self.assertTrue(wait_for(lambda: self.w.idle.is_set()))
        self.assertEqual(self.reopened, [closed.job_id])  # the fill ran again (reuse path) with the reopen flag
        self.assertEqual(self.backend.submitted, [])  # the owner has not seen this rebuilt page yet
        sel = self.db.get_selection(closed.job_id)
        self.assertEqual(sel["status"], "ready_to_review")
        self.assertIn("The form was reloaded", sel["message"])
        self.assertIn("review it again", sel["message"])
        self.assertEqual(self.w.acks.get(closed.job_id), None)  # every tick was dropped
        # a second, deliberate Submit on the reloaded page goes through
        st, out = self.submit(closed)
        self.assertEqual((st, out["ok"]), (200, True))
        self.assertEqual(self.backend.submitted, [(closed.job_id, "job-applier-worker")])

    def test_a_page_shown_before_the_reload_cannot_submit_the_rebuilt_plan(self):
        jobs = [self.add_job(f"Engineer {i}") for i in range(2)]
        for j in jobs:
            self.packet(j)
        self.run_jobs(*jobs)
        closed = jobs[1]
        old = self.plan_token(closed)
        self.assertEqual(self.reopen(closed)[0], 200)  # reopen
        self.assertTrue(wait_for(lambda: closed.job_id in self.w.parked and self.w.idle.is_set()))
        plan = session.load_plan(self.settings, closed.job_id)
        plan.fills[1].value = "5"  # the refill produced a different answer
        session.save_plan(plan, self.settings)
        st, out = self.submit(closed, {"confirm": "submit", "plan": old})
        self.assertEqual(st, 409)
        self.assertIn("answers changed", out["message"])
        self.assertEqual(self.backend.submitted, [])

    def test_no_saved_plan_means_no_submit_closed_or_open(self):
        jobs = [self.add_job(f"Engineer {i}") for i in range(2)]
        self.run_jobs(*jobs)  # no packet, so no plan on disk
        for j in jobs:
            st, out = self.submit(j)
            self.assertEqual(st, 409)
            self.assertTrue("could not be read" in out["message"] or "re-open it first" in out["message"])
        self.assertEqual(self.backend.submitted, [])
        self.assertEqual(self.reopened, [])

    def test_corrupt_plan_means_no_submit(self):
        j = self.add_job()
        self.packet(j)
        self.run_jobs(j)
        session.plan_path(self.settings, j.job_id).write_text("{not json")
        st, out = self.submit(j, {"confirm": "submit", "plan": "x"})
        self.assertEqual(st, 409)
        self.assertIn("could not be read", out["message"])
        self.assertEqual(self.backend.submitted, [])
        page = self.request("GET", f"/review/{board.job_ref(j.job_id)}", cookie=self.token)[2].decode()
        self.assertIn("could not be read", page)
        self.assertRegex(page, r'id="submitbtn"[^>]*disabled')


class HomeScreenTests(WebBase):
    def test_manifest_and_icons_are_public_and_private_data_free(self):
        st, hd, data = self.request("GET", "/static/manifest.webmanifest")
        self.assertEqual((st, hd["content-type"]), (200, "application/manifest+json"))
        m = json.loads(data)
        self.assertEqual((m["name"], m["short_name"], m["start_url"], m["scope"], m["display"]),
                         ("Job applier", "Jobs", "/", "/", "standalone"))
        self.assertEqual({i["sizes"] for i in m["icons"]}, {"180x180", "192x192", "512x512"})
        text = data.decode()
        self.assertNotIn("ts.net", text)
        self.assertNotIn("http", text)
        for n in (180, 192, 512):
            st, hd, png = self.request("GET", f"/static/icon-{n}.png")
            self.assertEqual((st, hd["content-type"]), (200, "image/png"))
            self.assertTrue(png.startswith(b"\x89PNG\r\n\x1a\n"))
            self.assertEqual(int.from_bytes(png[16:20], "big"), n)

    def test_meta_tags_on_every_kind_of_page(self):
        token, csrf = self.pair()
        for path, cookie in (("/pair", None), ("/", token), ("/needs", token), ("/review", token)):
            st, hd, data = self.request("GET", path, cookie=cookie)
            text = data.decode()
            self.assertEqual(st, 200, path)
            for want in ('rel="manifest" href="/static/manifest.webmanifest"', 'rel="apple-touch-icon" href="/static/icon-180.png"',
                         'name="apple-mobile-web-app-capable" content="yes"', 'name="mobile-web-app-capable" content="yes"',
                         'name="apple-mobile-web-app-title" content="Job applier"',
                         'name="apple-mobile-web-app-status-bar-style" content="default"', "viewport-fit=cover"):
                self.assertIn(want, text, path)
            self.assertIn("default-src 'self'", hd["content-security-policy"])  # manifest and icons are 'self'
        css = self.request("GET", "/static/app.css")[2].decode()
        self.assertIn("env(safe-area-inset-bottom)", css)

    def test_pairing_works_the_same_in_standalone_mode(self):
        token, csrf = self.pair(headers={"User-Agent": "Mozilla/5.0 (iPhone; CPU iPhone OS 18_0) AppleWebKit Mobile/15E148"})
        st, _, data = self.request("GET", "/", cookie=token)
        self.assertEqual(st, 200)

    def test_external_links_open_outside_the_app(self):
        from pathlib import Path
        from job_applier.web import views
        text = (Path(views.__file__)).read_text()
        for line in text.splitlines():
            if 'href="{url}"' in line or "href=\"{escape(url)}\"" in line:
                self.assertIn('target="_blank"', line)
                self.assertIn('rel="noopener noreferrer"', line)


if __name__ == "__main__":
    unittest.main()


class ReopenTests(ReviewBase):
    """A review with nothing parked behind it is not offered as submittable; the owner re-opens it first."""

    def setUp(self):
        super().setUp()
        self.required = {}
        self.parkedobjs = {}
        self.settings.web = WebSettings(max_open_reviews=1)

    def two(self):
        jobs = [self.add_job(f"Engineer {i}") for i in range(2)]
        for j in jobs:
            self.packet(j)
        self.run_jobs(*jobs)  # cap 1: the second one is saved but not open
        return jobs

    def test_review_page_for_unopened_item_has_one_line_one_button_no_submit_box(self):
        parked, closed = self.two()
        text = self.request("GET", f"/review/{board.job_ref(closed.job_id)}", cookie=self.token)[2].decode()
        self.assertIn("This form isn&#x27;t open anymore. Re-open it to fill and review it again.", text)
        self.assertIn('id="reopenbtn"', text)
        self.assertNotIn('id="submitbtn"', text)
        self.assertNotIn('id="submitsheet"', text)
        self.assertNotIn('id="dosubmit"', text)
        ok = self.request("GET", f"/review/{board.job_ref(parked.job_id)}", cookie=self.token)[2].decode()
        self.assertIn('id="submitbtn"', ok)
        self.assertNotIn('id="reopenbtn"', ok)

    def test_review_list_and_queue_and_state_mark_it_needs_reopen(self):
        parked, closed = self.two()
        rows = {r["ref"]: r for r in board.review_rows(self.db, self.w)}
        self.assertTrue(rows[board.job_ref(closed.job_id)]["needs_reopen"])
        self.assertFalse(rows[board.job_ref(parked.job_id)]["needs_reopen"])
        q = {r["ref"]: r for r in board.queue_rows(self.db, self.w)}
        self.assertTrue(q[board.job_ref(closed.job_id)]["needs_reopen"])
        self.assertFalse(q[board.job_ref(parked.job_id)]["needs_reopen"])
        text = self.request("GET", "/review", cookie=self.token)[2].decode()
        self.assertIn("Re-open", text)
        st, _, data = self.request("GET", f"/api/review/{board.job_ref(closed.job_id)}/state", cookie=self.token)
        self.assertTrue(json.loads(data)["reopen"])

    def test_submit_refused_plainly_and_audited_as_refused_not_submit(self):
        parked, closed = self.two()
        st, out = self.submit(closed)
        self.assertEqual(st, 409)
        self.assertEqual(out["message"], "This form isn't open anymore; re-open it first.")
        self.assertTrue(out.get("reopen"))
        ref = board.job_ref(closed.job_id)
        self.assertIn(f" submit_refused {ref}", self.audit())
        self.assertNotIn(f" submit {ref}", self.audit())
        self.assertEqual(self.backend.submitted, [])
        self.assertEqual(self.db.get_selection(closed.job_id)["status"], "ready_to_review")  # no confusing state

    def test_accepted_submit_is_audited_as_submit(self):
        parked, closed = self.two()
        self.assertEqual(self.submit(parked)[0], 200)
        self.assertIn(f" submit {board.job_ref(parked.job_id)}", self.audit())

    def test_reopen_button_refills_and_parks_without_submitting(self):
        parked, closed = self.two()
        st, out = self.reopen(closed)
        self.assertEqual((st, out["ok"]), (200, True))
        self.assertTrue(wait_for(lambda: closed.job_id in self.w.parked and self.w.idle.is_set()))
        self.assertEqual(self.backend.submitted, [])
        self.assertIn(f" reopen {board.job_ref(closed.job_id)}", self.audit())
        self.assertFalse(board.needs_reopen("ready_to_review", self.w, closed.job_id))


class ClosedPostingTests(ReviewBase):
    """A posting that is no longer live is never shown for review, and the worker never opens its form."""

    def setUp(self):
        super().setUp()
        self.required = {}
        self.parkedobjs = {}
        self.settings.web = WebSettings(max_open_reviews=1)

    def close(self, job):
        self.db.conn.execute("UPDATE jobs SET is_open = 0, closed_at = '2026-12-23T00:00:00+00:00' WHERE job_id = ?", (job.job_id,))
        self.db.conn.commit()

    def test_retire_closed_moves_queue_and_selection_rows_and_is_reversible(self):
        a, b = self.add_job("A"), self.add_job("B")
        self.db.set_queue(a.job_id, "ready_to_review")
        self.db.set_queue(b.job_id, "needs_human", reason="login")
        self.db.select_job(a.job_id)
        self.db.set_selection(a.job_id, "ready_to_review", "filled")
        self.close(a)
        self.assertEqual(self.db.retire_closed(), [a.job_id])
        self.assertEqual(self.db.get_queue(a.job_id)["status"], "skipped")
        self.assertEqual(self.db.get_queue(a.job_id)["reason"], "posting_closed")
        self.assertEqual(self.db.get_selection(a.job_id)["status"], "skipped")
        self.assertEqual(self.db.get_queue(b.job_id)["status"], "needs_human")  # still open: untouched
        self.assertEqual(board.review_rows(self.db), [])
        self.db.select_job(a.job_id)  # reversible: pick it again
        self.assertEqual(self.db.get_selection(a.job_id)["status"], "selected")

    def test_closed_item_not_in_review_or_needs_pages(self):
        a = self.add_job("Gone Role")
        self.db.set_queue(a.job_id, "ready_to_review")
        self.db.set_queue(self.add_job("Stuck Role").job_id, "needs_human", reason="login")
        gone = self.add_job("Stuck Closed")
        self.db.set_queue(gone.job_id, "needs_human", reason="login")
        self.close(a)
        self.close(gone)
        self.assertNotIn("Gone Role", self.request("GET", "/review", cookie=self.token)[2].decode())
        needs = self.request("GET", "/needs", cookie=self.token)[2].decode()
        self.assertNotIn("Stuck Closed", needs)
        self.assertIn("Stuck Role", needs)
        self.assertEqual(self.request("GET", f"/review/{board.job_ref(a.job_id)}", cookie=self.token)[0], 404)

    def test_mark_missing_close_retires_rows(self):
        a = self.add_job("Vanishing")
        self.db.set_queue(a.job_id, "ready_to_review")
        closed = self.db.mark_missing(a.company_id, set(), close_after=1)
        self.assertEqual(closed, [a.job_id])
        self.assertEqual(self.db.get_queue(a.job_id)["status"], "skipped")

    def test_worker_refuses_to_open_or_reopen_or_submit_a_closed_posting(self):
        jobs = [self.add_job(f"Engineer {i}") for i in range(2)]
        for j in jobs:
            self.packet(j)
        self.run_jobs(*jobs)
        parked, notopen = jobs
        self.close(parked)
        self.close(notopen)
        st, out = self.submit(parked)  # a live page exists, the posting closed
        self.assertEqual(st, 409)
        self.assertIn("This posting has closed", out["message"])
        self.assertNotIn(parked.job_id, self.w.parked)  # the page was dropped
        self.assertEqual(self.db.get_selection(parked.job_id)["status"], "skipped")
        st, out = self.reopen(notopen)
        self.assertEqual(st, 409)
        self.assertIn("This posting has closed", out["message"])
        self.assertEqual(self.reopened, [])
        self.assertEqual(self.backend.submitted, [])

    def test_worker_run_one_never_opens_a_closed_posting(self):
        j = self.add_job("Dead")
        self.packet(j)
        self.close(j)
        self.db.select_job(j.job_id)
        self.w.start_batch()
        self.assertTrue(self.w.idle.wait(10))
        self.assertNotIn(j.job_id, self.w.parked)
        sel = self.db.get_selection(j.job_id)
        self.assertEqual((sel["status"], sel["message"]), ("skipped", "This posting has closed."))
