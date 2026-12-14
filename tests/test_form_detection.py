"""Offline tests for form detection robustness: late hydration, unusual Apply wording, closed / blocked pages,
shadow DOM. Synthetic pages are served through Playwright request routing (no network)."""

from __future__ import annotations

import unittest

from job_applier.apply import browser, probe
from job_applier.apply.fields import FormSnapshot  # noqa: F401

try:
    import playwright.sync_api  # noqa: F401
    HAVE_PW = True
except Exception:  # noqa: BLE001
    HAVE_PW = False

FORM = """<form><label>First name <input name=fn></label><label>Last name <input name=ln></label>
<label>Email <input name=em type=email></label><button type=submit>Send</button></form>"""

LATE = """<html><title>Engineer</title><body><h1>Engineer</h1><div id=root>Loading...</div>
<script>setTimeout(function(){document.getElementById('root').innerHTML=%r;}, 2500);</script></body></html>""" % FORM

BEHIND_LINK = ("<html><title>Engineer</title><body><h1>Engineer</h1><p>Great job.</p>"
               "<a href='/apply-form'>Apply for this job</a></body></html>")
INTERESTED = ("<html><title>Engineer</title><body><h1>Engineer</h1>"
              "<a href='/apply-form'>I'm interested</a></body></html>")
HREF_ONLY = ("<html><title>Engineer</title><body><h1>Engineer</h1>"
             "<a href='/jobs/1/apply'>Apply today for a great role</a><a href='/apply/faq'>Apply process FAQ</a></body></html>")
SHADOW_FORM = ("<html><title>Engineer</title><body><div id=h></div><script>"
               "var r=document.getElementById('h').attachShadow({mode:'open'});r.innerHTML=%r;</script></body></html>" % FORM)
SHADOW_LINK = ("<html><title>Engineer</title><body><div id=h></div><script>"
               "var r=document.getElementById('h').attachShadow({mode:'open'});"
               "r.innerHTML=\"<a href='/apply-form'>I'm interested</a>\";</script></body></html>")
CLOSED = "<html><title>Engineer</title><body><h1>Engineer</h1><p>Sorry, this position has been filled.</p></body></html>"
DENIED = "<html><title>Access Denied</title><body><h1>Access Denied</h1><p>You don't have permission.</p></body></html>"
WALL = "<html><title>Just a moment...</title><body>Security Check</body></html>"
LISTING = "<html><title>Careers</title><body><h1>Current openings</h1><p>Browse jobs by department</p></body></html>"


class Verdicts(unittest.TestCase):
    def test_closed_text_and_status(self):
        self.assertEqual(browser.page_verdict(200, "Job", "We are no longer accepting applications.")[0], "closed")
        self.assertEqual(browser.page_verdict(200, "Job", "This position has been filled")[0], "closed")
        self.assertEqual(browser.page_verdict(404, "Not found", ""), ("closed", "closed_posting"))
        self.assertEqual(browser.page_verdict(410, "", "")[0], "closed")

    def test_blocked_is_not_no_form(self):
        self.assertEqual(browser.page_verdict(403, "", "")[0], "blocked")
        self.assertEqual(browser.page_verdict(200, "Access Denied", "You don't have permission")[0], "blocked")

    def test_bot_wall_is_a_human_step(self):
        self.assertEqual(browser.page_verdict(200, "Just a moment...", "Security Check"), ("human", "captcha"))

    def test_normal_page_has_no_verdict_and_long_page_with_word_forbidden_is_fine(self):
        long = "We build things. " * 80 + " forbidden fruit"
        self.assertEqual(browser.page_verdict(200, "Engineer", long), ("", ""))

    def test_listing_and_caps(self):
        self.assertTrue(browser.looks_like_listing("https://x.careers.example.com/", "Current openings Join us"))
        self.assertFalse(browser.looks_like_listing("https://x.example.com/jobs/123", "Current openings"))
        self.assertGreater(browser.settle_cap_seconds("https://a.wd5.myworkdayjobs.com/x"),
                           browser.settle_cap_seconds("https://boards.greenhouse.io/x"))

    def test_apply_wording(self):
        for text in ("Apply", "Apply for this job", "Apply to this role", "I'm interested", "Apply online", "Start application"):
            self.assertTrue(browser._APPLY_NAME.match(text), text)
        for text in ("Submit application", "Applying tips", "Sign in to apply"):
            self.assertFalse(browser._APPLY_NAME.match(text), text)


@unittest.skipUnless(HAVE_PW, "playwright not installed")
class Pages(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._cm = browser._sync_playwright()()
        cls.pw = cls._cm.__enter__()
        cls.br = cls.pw.chromium.launch(headless=True)

    @classmethod
    def tearDownClass(cls):
        cls.br.close()
        cls._cm.__exit__(None, None, None)

    def _probe(self, pages: dict, start="/job", cap=40.0):
        """pages: path -> (status, html)."""
        ctx = self.br.new_context()
        page = ctx.new_page()

        def serve(route):
            path = route.request.url.split("test.invalid", 1)[1].split("?")[0] or "/"
            status, html = pages.get(path, (404, "<html>nf</html>"))
            route.fulfill(status=status, content_type="text/html", body=html)

        page.route(lambda u: "test.invalid" in u, serve)
        try:
            return probe.probe_page(page, "http://x.test.invalid" + start,
                                    lambda snap: probe_plan(snap), cap=cap)
        finally:
            ctx.close()

    def test_late_hydrating_spa_form_is_found(self):
        res = self._probe({"/job": (200, LATE)})
        self.assertNotEqual(res[1], "no_form", res)
        self.assertNotEqual(res[0], "broken", res)

    def test_apply_link_with_different_wording(self):
        for html in (BEHIND_LINK, INTERESTED, HREF_ONLY):
            res = self._probe({"/job": (200, html), "/apply-form": (200, FORM), "/jobs/1/apply": (200, FORM)})
            self.assertNotEqual(res[0], "broken", (html[:60], res))

    def test_apply_link_inside_open_shadow_root_is_clicked(self):
        res = self._probe({"/job": (200, SHADOW_LINK), "/apply-form": (200, FORM)})
        self.assertNotEqual(res[0], "broken", res)

    def test_form_inside_open_shadow_root_is_found(self):
        # extract_js walks OPEN shadow roots (closed ones cannot be read by any script and stay unsupported).
        res = self._probe({"/job": (200, SHADOW_FORM)})
        self.assertEqual(res[0], "ready", res)

    def test_closed_posting(self):
        self.assertEqual(self._probe({"/job": (200, CLOSED)})[:2], ("broken", "closed_posting"))
        self.assertEqual(self._probe({"/job": (404, "gone")})[:2], ("broken", "closed_posting"))

    def test_blocked_pages(self):
        self.assertEqual(self._probe({"/job": (403, "no")})[:2], ("broken", "blocked_http_403"))
        self.assertEqual(self._probe({"/job": (200, DENIED)})[:2], ("broken", "blocked"))

    def test_bot_wall_is_human_expected(self):
        self.assertEqual(self._probe({"/job": (200, WALL)})[:2], ("human_expected", "captcha"))

    def test_listing_page(self):
        self.assertEqual(self._probe({"/": (200, LISTING)}, start="/")[:2], ("broken", "listing_page"))

    def test_stable_dom_wait_returns(self):
        ctx = self.br.new_context()
        page = ctx.new_page()
        page.set_content(FORM)
        self.assertTrue(browser.wait_dom_stable(page, 5.0))
        ctx.close()


def probe_plan(snapshot):
    from job_applier.apply.fields import FillPlan
    return FillPlan(job_id="acme:x:1")


if __name__ == "__main__":
    unittest.main()
