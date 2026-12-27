"""Web app W2: plain-words reasons, the live view (frame, tap, type, keys, continue, skip) and alerts.
No Playwright, no network, no model: a fake page records calls and the thread they came from."""

from __future__ import annotations

import json
import logging
import threading
import unittest
from types import SimpleNamespace

from job_applier import notify
from job_applier.config import NotifySettings, Settings, WebSettings
from job_applier.web import board, plain, worker

from .webtest_util import FakeBackend, FakePage, WebBase, wait_for

RAW = "Sign in required. Page: 'Acme Careers | Login' https://acme.example.com/login?token=abc buttons: [Sign in] #btn-7"


class PlainTests(unittest.TestCase):
    def test_mapping(self):
        pr = plain.plain_reason
        self.assertEqual(pr("login", "Acme", "sign in to the site"), "Sign in to Acme")
        self.assertEqual(pr("login", "Acme", "create-account form for x not recognised; create the account yourself"), "Create your Acme account")
        self.assertEqual(pr("login", "Acme", "", "create-account"), "Create your Acme account")
        self.assertEqual(pr("captcha", "Acme"), "Captcha on Acme")
        self.assertEqual(pr("verify", "Acme"), "Verify your email for Acme")
        self.assertEqual(pr("needs_input", "Acme", "This step still needs you: A, B, C. Complete it in the browser window."), "3 questions only you can answer")
        self.assertEqual(pr("needs_input", "Acme", "required and empty: A; B"), "2 questions only you can answer")
        self.assertEqual(pr("no_form", "Acme"), "Couldn't find the application form")
        self.assertEqual(pr("blocked", "Acme"), "Acme blocked the browser")

    def test_never_leaks_raw_text(self):
        for reason in ("login", "captcha", "verify", "needs_input", "no_form", "blocked", "consent", "stuck", "weird"):
            out = plain.plain_reason(reason, "Acme https://evil.example.com", RAW + " selector: input[name=email]")
            for bad in ("http", "Careers", "token", "#btn", "selector", "buttons", "input["):
                self.assertNotIn(bad, out, reason)

    def test_scrub_strips_urls(self):
        self.assertNotIn("http", plain.scrub("see https://x.example.com/a?b=c now"))


class LiveBase(WebBase):
    def setUp(self):
        super().setUp()
        self.page = FakePage()
        self.alerts: list[tuple] = []
        self.release = threading.Event()
        self.outcome: list[str] = []
        self.job = self.add_job("Software Engineer")
        self.ref = board.job_ref(self.job.job_id)
        self.backend = FakeBackend(self.script)
        self.w = worker.Worker(self.settings, backend=self.backend,
                               alert=lambda settings, company, words, path, key: self.alerts.append((company, words, path)))
        self.addCleanup(self.w.stop)
        self.app.worker = self.w
        self.w.start()
        self.token, self.csrf = self.pair()

    def script(self, job_id, report, hooks):
        hand = hooks.handoff
        hand.poll = 0.05
        hand.page, hand.message = self.page, RAW
        got = hand.wait("login", lambda: False, page_kind="sign-in")
        hand.page = None
        self.outcome.append(got)
        return ("ready_to_review", "") if got == "resumed" else ("needs_you", "Sign in to Acme")

    def go(self):
        self.db.select_job(self.job.job_id)
        self.w.start_batch()
        self.assertTrue(wait_for(lambda: self.w.can_interact(self.job.job_id)), "never started waiting")

    def post(self, path, body=None, csrf=True):
        return self.api(path, body or {}, self.token, self.csrf if csrf else None)


class LiveViewTests(LiveBase):
    def test_frame_needs_auth_and_409_when_not_waiting(self):
        st, hd, _ = self.request("GET", f"/api/live/{self.ref}/frame")
        self.assertEqual(st, 401)
        st, _, data = self.request("GET", f"/api/live/{self.ref}/frame", cookie=self.token)
        self.assertEqual(st, 409)
        for path, body in ((f"/api/live/{self.ref}/click", {"x": .5, "y": .5}), (f"/api/live/{self.ref}/type", {"text": "a"}),
                           (f"/api/live/{self.ref}/key", {"key": "Enter"}), ("/api/continue", {"ref": self.ref}),
                           ("/api/skip", {"ref": self.ref})):
            self.assertEqual(self.post(path, body)[0], 409, path)

    def test_frame_is_a_jpeg_from_the_worker_thread(self):
        self.go()
        st, hd, data = self.request("GET", f"/api/live/{self.ref}/frame", cookie=self.token)
        self.assertEqual((st, hd["content-type"]), (200, "image/jpeg"))
        self.assertTrue(data.startswith(b"\xff\xd8"))
        self.assertIn(("screenshot", "jpeg", 60), self.page.calls)
        self.assertEqual(self.page.threads, {"job-applier-worker"})
        # a second request right away is served from the latest frame, not a new capture (about 1.5 fps at most)
        n = sum(1 for c in self.page.calls if c[0] == "screenshot")
        self.request("GET", f"/api/live/{self.ref}/frame", cookie=self.token)
        self.assertEqual(sum(1 for c in self.page.calls if c[0] == "screenshot"), n)

    def test_click_type_and_keys_go_through_the_worker(self):
        self.go()
        self.assertEqual(self.post(f"/api/live/{self.ref}/click", {"x": 0.5, "y": 0.25})[0], 200)
        self.assertIn(("click", 200.0, 75.0), self.page.calls)
        self.assertEqual(self.post(f"/api/live/{self.ref}/type", {"text": "hello"})[0], 200)
        self.assertIn(("type", "hello"), self.page.calls)
        for key, call in (("Enter", ("press", "Enter")), ("Tab", ("press", "Tab")), ("Backspace", ("press", "Backspace")),
                          ("ScrollUp", ("wheel", 0, -500)), ("ScrollDown", ("wheel", 0, 500)), ("Back", ("back",))):
            self.assertEqual(self.post(f"/api/live/{self.ref}/key", {"key": key})[0], 200, key)
            self.assertIn(call, self.page.calls)
        self.assertEqual(self.page.threads, {"job-applier-worker"})  # never the HTTP thread

    def test_bad_input_is_refused_and_csrf_needed(self):
        self.go()
        for body in ({"x": 2, "y": 0.5}, {"x": "nan", "y": 0.1}, {"x": "a", "y": 1}, {}):
            self.assertEqual(self.post(f"/api/live/{self.ref}/click", body)[0], 400, body)
        self.assertEqual(self.post(f"/api/live/{self.ref}/type", {"text": ""})[0], 400)
        self.assertEqual(self.post(f"/api/live/{self.ref}/type", {"text": "x" * 501})[0], 400)
        self.assertEqual(self.post(f"/api/live/{self.ref}/key", {"key": "F5"})[0], 400)
        self.assertEqual(self.post(f"/api/live/{self.ref}/click", {"x": .5, "y": .5}, csrf=False)[0], 403)
        self.assertFalse([c for c in self.page.calls if c[0] in ("click", "type", "press")])

    def test_typed_text_is_never_logged(self):
        self.go()
        secret = "s3cr3t-Pa55-xyz"
        with self.assertNoLogs("job_applier", level="DEBUG"):
            self.assertEqual(self.post(f"/api/live/{self.ref}/type", {"text": secret})[0], 200)
        self.assertIn(("type", secret), self.page.calls)
        audit = (self.data / "web_audit.log").read_text()
        self.assertIn("live_type", audit)
        self.assertNotIn(secret, audit)

    def test_continue_resumes_and_marks_filling(self):
        self.go()
        st, out = self.post("/api/continue", {"ref": self.ref})
        self.assertEqual((st, out["ok"]), (200, True))
        self.assertTrue(wait_for(lambda: self.db.get_selection(self.job.job_id)["status"] == "ready_to_review"))
        self.assertEqual(self.outcome, ["resumed"])
        self.assertIn("continue", (self.data / "web_audit.log").read_text())

    def test_skip_ends_the_wait(self):
        self.go()
        self.assertEqual(self.post("/api/skip", {"ref": self.ref})[0], 200)
        self.assertTrue(wait_for(lambda: self.outcome == ["skipped"]))
        self.assertTrue(wait_for(lambda: self.w.idle.is_set()))
        self.assertEqual(self.db.get_selection(self.job.job_id)["status"], "needs_you")

    def test_waiting_job_shows_plain_words_everywhere(self):
        self.go()
        row = self.db.get_selection(self.job.job_id)
        self.assertEqual(row["message"], "Sign in to Acme")
        for path in ("/needs", f"/live/{self.ref}", "/applications", "/api/queue"):
            st, _, data = self.request("GET", path, cookie=self.token)
            text = data.decode()
            self.assertEqual(st, 200, path)
            for bad in ("acme.example.com", "Careers", "token=abc", "#btn-7", "buttons:"):
                self.assertNotIn(bad, text, path)
        text = self.request("GET", "/needs", cookie=self.token)[2].decode()
        self.assertIn("Sign in to Acme", text)
        self.assertIn("just now", text)  # minutes waiting, with the expiry secondary
        self.assertIn("hand-off ends in", text)
        self.assertNotIn("min left", text)
        live = self.request("GET", f"/live/{self.ref}", cookie=self.token)[2].decode()
        self.assertIn('id="frame"', live)
        self.assertIn("/static/live.js", live)
        self.assertIn("Continue", live)
        self.assertNotIn("<script>", live)

    def test_live_page_when_not_waiting(self):
        text = self.request("GET", f"/live/{self.ref}", cookie=self.token)[2].decode()
        self.assertIn("not waiting at a step", text)
        self.assertNotIn('id="frame"', text)

    def test_alert_is_plain_words_with_the_app_path_only(self):
        self.go()
        self.assertTrue(wait_for(lambda: self.alerts))
        self.assertEqual(self.alerts[0], ("Acme", "Sign in to Acme", "/needs"))
        self.assertEqual(len(self.alerts), 1)  # one alert per job and kind


class AlertTextTests(unittest.TestCase):
    def send(self, **web):
        sent = []
        import tempfile
        from pathlib import Path
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        s = Settings(root=Path(tmp.name), notify=NotifySettings(iphone="reminders", quiet_hours=""), web=WebSettings(**web))

        def runner(cmd, **kw):
            sent.append(cmd)
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        r1 = notify.web_alert(s, "Acme", "Sign in to Acme", "/needs", "k1", runner=runner)
        r2 = notify.web_alert(s, "Acme", "Sign in to Acme", "/needs", "k1", runner=runner)  # dedup
        return sent, r1, r2

    def test_body_has_company_action_and_app_link_only(self):
        sent, r1, r2 = self.send(app_url="https://mac.tail1234.ts.net")
        self.assertTrue(r1.ok)
        self.assertIsNone(r2)
        self.assertEqual(len(sent), 1)
        text = " ".join(sent[0])
        self.assertIn("Sign in to Acme", text)
        self.assertIn("https://mac.tail1234.ts.net/needs", text)
        self.assertNotIn("example.com", text)

    def test_no_link_without_app_url_and_no_job_url_ever(self):
        sent, *_ = self.send(app_url="")
        text = " ".join(sent[0])
        self.assertNotIn("http", text)

    def test_quiet_hours_respected(self):
        from datetime import datetime, timezone
        import tempfile
        from pathlib import Path
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        s = Settings(root=Path(tmp.name), notify=NotifySettings(iphone="reminders", quiet_hours="00:00-23:59"))
        called = []
        out = notify.web_alert(s, "Acme", "x", "/needs", "k", runner=lambda *a, **k: called.append(1),
                               now=datetime.now(timezone.utc))
        self.assertIsNone(out)
        self.assertEqual(called, [])


if __name__ == "__main__":
    unittest.main()
