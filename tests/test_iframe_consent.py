"""Consent-banner dismissal and forms embedded in iframes (headless Playwright; skipped without it)."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from job_applier.apply.mapper import build_plan
from job_applier.models import Job, Profile

try:
    import playwright.sync_api  # noqa: F401
    from job_applier.apply import browser
    HAVE_PW = True
except ImportError:
    HAVE_PW = False

FIX = Path(__file__).parent / "fixtures"
CONSENT = FIX / "consent_banner_form.html"
IFRAME = FIX / "iframe_embedded_form.html"


def _job():
    return Job(job_id="acme:x:1", company_id="acme", source="x", source_job_id="1", title="Platform Engineer")


@unittest.skipUnless(HAVE_PW, "playwright not installed")
class ConsentAndIframeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.pdf = self.root / "r.pdf"
        self.pdf.write_bytes(b"%PDF-1.4 test")
        self.profile = Profile(name="Alex Rivera", email="alex@example.com", phone="555-1234")

    def tearDown(self):
        self.tmp.cleanup()

    def _plan(self, snap):
        return build_plan(snap, job=_job(), company=None, profile=self.profile, bank=[], llm=None,
                          resume_path=str(self.pdf))

    def _run(self, url, unattended=True, learned=None):
        def learn(snap, plan, values):
            if learned is not None:
                learned.update(values)

        return browser.run_application(
            url, self.root / "prof", self._plan, resume_pdf=str(self.pdf), screenshot_path=self.root / "s.png",
            approve=lambda s: "hold", hold=lambda: None, headless=True, unattended=unattended, learn=learn)

    def _page(self, pw_ctx, url):
        page = pw_ctx.new_page()
        page.goto(url)
        return page

    def _with_page(self, url, fn):
        with browser._sync_playwright()() as pw:
            ctx = pw.chromium.launch_persistent_context(str(self.root / "p2"), headless=True)
            try:
                page = self._page(ctx, url)
                return fn(page)
            finally:
                ctx.close()

    # --- consent -------------------------------------------------------------------------

    def test_banner_is_rejected_and_the_form_is_then_filled(self):
        res = self._run(CONSENT.as_uri())
        self.assertEqual(res.status, "ready_to_review", res.summary.notes)
        self.assertGreaterEqual(res.summary.filled, 3)

    def test_dismiss_prefers_reject_over_accept(self):
        def check(page):
            n = browser._dismiss_consent(page, accept_fallback=True)
            return n, page.evaluate("[document.body.dataset.consent || '', document.body.dataset.rejected || '']")
        n, flags = self._with_page(CONSENT.as_uri(), check)
        self.assertEqual(n, 1)
        self.assertEqual(flags, ["", "1"])

    def test_accept_is_only_a_fallback_when_there_is_no_reject_button(self):
        def check(page):
            first = browser._dismiss_consent(page)  # no reject button: nothing is accepted by default
            left = page.evaluate("!!document.getElementById('onetrust-banner-sdk')")
            second = browser._dismiss_consent(page, accept_fallback=True)
            return first, left, second, page.evaluate("document.body.dataset.consent || ''")
        self.assertEqual(self._with_page(CONSENT.as_uri() + "#noreject", check), (0, True, 1, "1"))

    def test_form_hidden_behind_an_accept_only_banner_is_still_reached(self):
        res = self._run(CONSENT.as_uri() + "#noreject")
        self.assertEqual(res.status, "ready_to_review", res.summary.notes)

    def test_buttons_inside_the_application_form_are_never_clicked_as_consent(self):
        def check(page):
            page.evaluate("document.getElementById('onetrust-banner-sdk').remove(); showForm()")
            n = browser._dismiss_consent(page)
            return n, page.evaluate(
                "[document.body.dataset.agreed || '', document.body.dataset.accepted || '', "
                "document.body.dataset.newsletter || '', document.body.dataset.submitted || '']")
        n, flags = self._with_page(CONSENT.as_uri(), check)
        self.assertEqual((n, flags), (0, ["", "", "", ""]))

    def test_a_late_banner_that_does_not_block_the_form_is_left_alone(self):
        def check(page):
            page.wait_for_timeout(2200)
            left_alone = browser._dismiss_consent(page)
            fallback = browser._dismiss_consent(page, accept_fallback=True)
            return left_alone, fallback, page.evaluate("document.body.dataset.lateConsent || ''")
        self.assertEqual(self._with_page(CONSENT.as_uri() + "#late", check), (0, 1, "1"))

    def test_no_form_after_consent_is_a_precise_reason_with_a_note(self):
        res = self._run(CONSENT.as_uri() + "#noform")
        self.assertEqual((res.status, res.reason), ("needs_human", "no_form"), res.summary.notes)
        self.assertIn("can't find the application form", " ".join(res.summary.notes))

    # --- iframes -------------------------------------------------------------------------

    def test_form_in_an_iframe_is_found_filled_and_the_resume_uploaded(self):
        learned: dict[str, str] = {}
        res = self._run(IFRAME.as_uri(), learned=learned)
        self.assertEqual(res.status, "ready_to_review", res.summary.notes)
        self.assertIn("Resume/CV", res.summary.uploaded)
        self.assertGreaterEqual(res.summary.filled, 3)
        self.assertEqual(res.summary.required_empty, [])

    def test_iframe_form_values_are_in_the_child_frame_and_nothing_is_submitted(self):
        seen = {}

        def approve(summary):
            return "hold"

        def hold():
            pass

        def learn(snap, plan, values):
            seen.update(values)

        res = browser.run_application(
            IFRAME.as_uri(), self.root / "prof", self._plan, resume_pdf=str(self.pdf),
            screenshot_path=self.root / "s.png", approve=approve, hold=hold, headless=True, learn=learn)
        self.assertEqual(res.status, "held")
        self.assertIn("Alex", " ".join(seen.values()))
        self.assertIn("alex@example.com", " ".join(seen.values()))

    def test_hosted_url_from_an_embedded_greenhouse_frame(self):
        def check(page):
            page.set_content('<iframe src="https://job-boards.greenhouse.io/embed/job_app?for=acme&token=42"></iframe>')
            return browser._hosted_form_url(page, set())
        self.assertEqual(self._with_page("about:blank", check), "https://job-boards.greenhouse.io/acme/jobs/42")

    def test_text_across_frames_includes_the_iframe(self):
        text = self._with_page(IFRAME.as_uri(), lambda page: (page.wait_for_timeout(500), browser._page_text(page))[1])
        self.assertIn("Resume/CV", text)


if __name__ == "__main__":
    unittest.main()
