"""Fixes found by live runs: upload wait, required-empty gate, login notes, block pages, cover note, list --all, plan."""

from __future__ import annotations

import contextlib
import io
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from job_applier.apply.fields import FieldFill, FillPlan
from job_applier.models import Job, Profile, QueueReason, QueueStatus
from tests.test_queue_flow import Base, _result

try:
    import playwright.sync_api  # noqa: F401
    from job_applier.apply import browser
    HAVE_PW = True
except ImportError:
    HAVE_PW = False

FIX = Path(__file__).parent / "fixtures"


@unittest.skipUnless(HAVE_PW, "playwright not installed")
class BrowserTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.pdf = self.root / "Alex-Rivera-Resume.pdf"
        self.pdf.write_bytes(b"%PDF-1.4 test")
        self.addCleanup(self.tmp.cleanup)

    def _with_page(self, fix, fn):
        with browser._sync_playwright()() as pw:
            ctx = pw.chromium.launch_persistent_context(str(self.root / "p"), headless=True)
            try:
                page = ctx.new_page()
                page.goto((FIX / fix).as_uri())
                return fn(page)
            finally:
                ctx.close()

    def _run(self, fix, plan=None, **kw):
        def make_plan(snap):
            return plan or FillPlan(job_id="x", page_url=snap.page_url)
        return browser.run_application(
            (FIX / fix).as_uri(), self.root / "prof", make_plan, resume_pdf=str(self.pdf),
            screenshot_path=self.root / "s.png", approve=lambda s: "skip", hold=lambda: None,
            headless=True, unattended=True, **kw)

    # 1
    def test_lever_success_marker_is_done_despite_loading_elsewhere(self):
        ok = self._with_page("live_lever_upload.html", lambda p: browser._wait_uploaded(p, str(self.pdf), seconds=10))
        self.assertTrue(ok)

    def test_lever_wait_is_short(self):
        import time
        t = time.time()
        self._with_page("live_lever_upload.html", lambda p: browser._wait_uploaded(p, str(self.pdf)))
        self.assertLess(time.time() - t, 8)

    def test_still_uploading_is_not_done(self):
        ok = self._with_page("live_uploading.html", lambda p: browser._wait_uploaded(p, str(self.pdf), seconds=3))
        self.assertFalse(ok)

    # 4
    def test_cloudfront_page_is_blocked_after_one_retry(self):
        with mock.patch.object(browser, "BLOCK_BACKOFF_MS", 50):
            res = self._run("live_cloudfront.html")
        self.assertEqual((res.status, res.reason), ("needs_human", "blocked"))
        self.assertTrue(any("blocked" in n for n in res.summary.notes))

    def test_page_verdict_access_denied_and_cloudfront(self):
        self.assertEqual(browser.page_verdict(200, "", "ERROR: The request could not be satisfied")[0], "blocked")
        self.assertEqual(browser.page_verdict(200, "Access Denied", "Access Denied")[0], "blocked")
        self.assertEqual(browser.page_verdict(200, "Jobs", "Software engineer " * 100)[0], "")

    # 3
    def test_unattended_login_wall_note(self):
        res = self._run("live_login.html")
        self.assertEqual((res.status, res.reason), ("needs_human", "login"))
        note = " ".join(res.summary.notes)
        self.assertIn("needs a saved login for", note)
        self.assertIn("./run review", note)
        self.assertNotIn("browser window", note)
        self.assertIn("apply clicked: no", note)
        self.assertIn("wall: sign-in", note)
        self.assertIn("Sign in", note)  # page category from _describe

    # 5
    def test_greenhouse_cover_note_enter_manually(self):
        def go(page):
            acc = browser.Summary(url="u")
            frame = page.main_frame
            ok = browser._paste_cover_note(frame, "Dear team, fake note.", acc)
            return ok, page.input_value("#cl"), page.input_value("#cl") if False else ""
        ok, val, _ = self._with_page("live_greenhouse_cover.html", go)
        self.assertTrue(ok)
        self.assertEqual(val, "Dear team, fake note.")

    def test_cover_note_absent_does_nothing(self):
        ok = self._with_page("live_lever_upload.html",
                             lambda p: browser._paste_cover_note(p.main_frame, "note", browser.Summary(url="u")))
        self.assertFalse(ok)

    # 7
    def test_plan_reflects_upload(self):
        plan = FillPlan(job_id="x", fills=[], manual=[
            FieldFill("#resume", "file", "Resume/CV", "", "manual", True, "attach")])
        res = self._run("mock_form.html", plan=plan)
        self.assertIn("Resume/CV", res.summary.uploaded)
        self.assertFalse([m for m in res.plan.manual if m.label == "Resume/CV"])
        self.assertTrue([f for f in res.plan.fills if f.label == "Resume/CV"])


class CliTests(Base):
    def _one(self, result):
        p1, p2, p3 = self.patches(lambda *a, **k: result)
        with p1, p2, p3:
            self.run_quiet(__import__("job_applier.cli", fromlist=["x"])._apply_one, self.ctx(), self.state(1), 1, 1,
                           unattended=True, llm=None, apply_llm=None)
        return self.db.get_queue("acme:x:1")

    # 2
    def test_required_empty_is_not_ready(self):
        r = _result("ready_to_review")
        r.summary.required_empty = ["Hybrid days", "I acknowledge the privacy notice"]
        row = self._one(r)
        self.assertEqual((row["status"], row["reason"]), (QueueStatus.NEEDS_HUMAN, QueueReason.NEEDS_INPUT))
        self.assertIn("Hybrid days", row["detail"])
        self.assertNotIn("privacy", row["detail"])

    def test_only_consent_empty_is_ready(self):
        r = _result("ready_to_review")
        r.summary.required_empty = ["I acknowledge the privacy notice"]
        self.assertEqual(self._one(r)["status"], QueueStatus.READY_TO_REVIEW)

    def test_nothing_empty_is_ready(self):
        self.assertEqual(self._one(_result("ready_to_review"))["status"], QueueStatus.READY_TO_REVIEW)

    def test_blocked_reason_parks_not_fails(self):
        row = self._one(_result("needs_human", reason="blocked", notes=["blocked: x"]))
        self.assertEqual((row["status"], row["reason"]), (QueueStatus.NEEDS_HUMAN, "blocked"))

    # 6
    def _list(self, **a):
        from job_applier import cli
        from job_applier.models import Stage
        self.db.set_stage("acme:x:1", Stage.FILTERED_OUT, filter_reason="r")
        self.db.set_stage("acme:x:2", Stage.SCORED)
        args = SimpleNamespace(stage=None, tier=None, all=False, limit=50, include_filtered=False)
        for k, v in a.items():
            setattr(args, k, v)
        ctx = SimpleNamespace(db=self.db, args=args)
        _, out = self.run_quiet(cli.cmd_list, ctx)
        return out

    def test_list_default_hides_filtered_and_flag_shows(self):
        from job_applier import cli
        self.assertIn("Engineer 2", self._list())
        self.assertNotIn("Engineer 1", self._list())
        self.assertIn("Engineer 1", self._list(include_filtered=True))
        self.assertIn(cli.job_ref("acme:x:1"), self._list(include_filtered=True))


if __name__ == "__main__":
    unittest.main()
