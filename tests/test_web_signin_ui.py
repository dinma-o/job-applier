"""A112 UI: the Keychain sign-in kinds on Needs you, the Board block, Applications and the hand-off page.
Fake page, fake Keychain, local server only."""

from __future__ import annotations

import unittest

from job_applier.apply.vault import Vault
from job_applier.web import pages_apps, pages_board, staticfiles

from .test_web_keychain import EMAIL, HOST, PW, KeychainRouteTests
from .webtest_util import wait_for

ROW = {"ref": "abcd1234", "company": "Acme", "title": "Dev", "waiting": True, "waited": 3, "text": "x", "host": HOST}
EVIL = '"><script>alert(1)</script><img src=x onerror=alert(2)>'


def row(kind, **kw):
    return {**ROW, "reason": kind, "needs_kind": kind, **kw}


class RenderTests(unittest.TestCase):
    def html(self, kind, full=False, **kw):
        return pages_board.needs_row(row(kind, **kw), full=full)

    def test_each_kind_has_its_button_and_copy(self):
        from job_applier.web import plain
        h = self.html("sign_in_needed", text=plain.plain_reason("sign_in_needed", "Acme", "", "", HOST))
        self.assertIn('class="primary js-login"', h)
        self.assertIn(">Save login<", h)
        self.assertIn(f"Save your login for {HOST}", h)
        self.assertIn('data-form="sign_in_needed"', h)
        h = self.html("sign_in_failed", text=plain.plain_reason("sign_in_failed", "Acme", "", "", HOST))
        self.assertIn('data-form="sign_in_failed"', h)
        self.assertIn(f"{HOST} rejected the saved login", h)
        h = self.html("create_account_confirm", text=plain.plain_reason("create_account_confirm", "Acme", "", "", HOST))
        self.assertIn(">Create account<", h)
        self.assertIn('data-act="skip"', h)
        self.assertIn(f"Create an account on {HOST}?", h)
        for kind, words in (("consent_boxes", "Tick consent boxes"), ("email_code", "Enter email code"), ("captcha", "Solve on the Mac")):
            h = self.html(kind)  # button words now name the task (owner's one-clear-button rule)
            self.assertIn(f'<a class="btn primary" href="/live/abcd1234">{words}</a>', h, kind)
            self.assertNotIn("js-login", h)

    def test_form_is_not_in_the_html_and_no_password_field(self):
        h = self.html("sign_in_needed", full=True)
        self.assertNotIn("<form", h)
        self.assertNotIn("password", h.lower())

    def test_host_is_escaped_or_refused(self):
        for kind in ("sign_in_needed", "sign_in_failed", "create_account_confirm"):
            h = self.html(kind, host=EVIL, text=f"Save your login for {EVIL}", company=EVIL, title=EVIL)
            self.assertNotIn("<script>", h)
            self.assertNotIn("<img", h)
            self.assertIn('data-host="this site"', h)
        # an odd but escapable value in the text is escaped, not dropped into markup
        self.assertIn("&lt;script&gt;", self.html("sign_in_needed", text=EVIL))

    def test_board_block_and_applications_use_the_same_buttons(self):
        r = row("sign_in_needed")
        self.assertIn("js-login", pages_board.needs_block([r], 0, None))
        self.assertIn("js-login", pages_apps.body([], [r], []))

    def test_signin_js_shape(self):
        js = (staticfiles.STATIC_DIR / "signin.js").read_text()
        self.assertNotIn("innerHTML", js)
        self.assertIn('pw.type = "password"', js)
        self.assertIn('pw.autocomplete = "current-password"', js)
        self.assertIn("Saved only in this Mac's Keychain, for ", js)
        self.assertIn("JA.post", js)  # ui.js JA.post sends X-CSRF-Token
        self.assertIn("X-CSRF-Token", (staticfiles.STATIC_DIR / "ui.js").read_text())
        self.assertNotIn("localStorage", js)
        self.assertNotIn("console.", js)
        self.assertLess(js.index('pw.value = ""'), js.index("req.then"))


class PageTests(KeychainRouteTests):
    def test_pages_render_the_kind_and_load_the_script(self):
        self.go()
        for path in ("/needs", "/applications", "/"):
            text = self.request("GET", path, cookie=self.token)[2].decode()
            self.assertIn("js-login", text, path)
            self.assertIn("signin.js", text, path)
            self.assertNotIn(PW, text)
        live = self.request("GET", f"/live/{self.ref}", cookie=self.token)[2].decode()
        self.assertIn("js-login", live)
        self.assertIn(f'data-host="{HOST}"', live)

    def test_state_route(self):
        self.go()
        st, out = self.api_get(f"/api/needs/{self.ref}/state")
        self.assertEqual((st, out["waiting"], out["kind"]), (200, True, "sign_in_needed"))
        self.assertEqual(self.request("GET", f"/api/needs/{self.ref}/state")[0], 401)

    def api_get(self, path):
        import json
        st, _, data = self.request("GET", path, cookie=self.token)
        return st, json.loads(data)

    def test_password_never_in_pages_audit_or_logs(self):
        self.go()
        with self.assertNoLogs("job_applier", level="DEBUG"):
            self.post(f"/api/needs/{self.ref}/save-login", {"email": EMAIL, "password": PW})
        wait_for(lambda: self.outcome == ["resumed"])
        for path in ("/needs", "/applications", "/", f"/live/{self.ref}"):
            self.assertNotIn(PW, self.request("GET", path, cookie=self.token)[2].decode(), path)
        self.assertNotIn(PW, (self.data / "web_audit.log").read_text())

    test_needs_page_names_the_host_and_kind = KeychainRouteTests.test_needs_page_names_the_host_and_kind
    test_save_login_writes_keychain_resumes_and_never_logs_the_password = None
    test_csrf_and_pairing_are_required = test_bad_input_is_refused = None
    test_create_account_records_consent_for_the_waiting_host_only = test_refused_when_not_waiting = None


class EvilHostPageTests(KeychainRouteTests):
    host = EVIL

    def test_evil_host_is_escaped_on_every_page(self):
        self.go()
        for path in ("/needs", "/applications", "/", f"/live/{self.ref}"):
            text = self.request("GET", path, cookie=self.token)[2].decode()
            self.assertNotIn("<script>alert", text, path)
            self.assertNotIn('"><img src=x', text, path)
            self.assertNotIn("onerror=alert", text.replace("&quot;", '"'), path)

    test_save_login_writes_keychain_resumes_and_never_logs_the_password = None
    test_csrf_and_pairing_are_required = test_bad_input_is_refused = None
    test_create_account_records_consent_for_the_waiting_host_only = test_refused_when_not_waiting = None
    test_needs_page_names_the_host_and_kind = None


try:
    from playwright.sync_api import sync_playwright
except Exception:  # noqa: BLE001
    sync_playwright = None


@unittest.skipIf(sync_playwright is None, "playwright is not installed")
class BrowserTests(KeychainRouteTests):
    """A real browser against the test server: the form posts with the CSRF header and the password leaves the DOM."""

    def test_form_posts_with_csrf_and_clears_the_password(self):
        self.go()
        seen = []
        try:
            with sync_playwright() as p:
                br = p.chromium.launch()
                ctx = br.new_context()
                ctx.add_cookies([{"name": "ja_session", "value": self.token, "url": f"http://127.0.0.1:{self.port}"}])
                pg = ctx.new_page()
                pg.on("request", lambda r: seen.append((r.url, r.method, r.headers.get("x-csrf-token", ""))) if r.method == "POST" else None)
                pg.goto(f"http://127.0.0.1:{self.port}/needs")
                pg.click(".js-login")
                self.assertEqual(pg.get_attribute("input[type=password]", "autocomplete"), "current-password")
                self.assertIn("Saved only in this Mac's Keychain, for " + HOST + " only. Never shown again.", pg.inner_text(".sform"))
                pg.fill("input[type=email]", EMAIL)
                pg.fill("input[type=password]", PW)
                with pg.expect_response("**/save-login") as resp:
                    pg.click(".sform button[type=submit]")
                self.assertEqual(resp.value.status, 200)
                self.assertNotIn(PW, pg.content())
                self.assertEqual(pg.eval_on_selector_all("input", "els => els.map(e => e.value).join('')").count(PW), 0)
                br.close()
        except Exception as e:  # noqa: BLE001 - no browser installed
            if "Executable doesn't exist" in str(e):
                self.skipTest("no chromium")
            raise
        self.assertTrue(any(u.endswith("/save-login") and m == "POST" and t == self.csrf for u, m, t in seen), seen)
        self.assertEqual(Vault(self.data).get_credential(HOST).password, PW)

    test_save_login_writes_keychain_resumes_and_never_logs_the_password = None
    test_csrf_and_pairing_are_required = test_bad_input_is_refused = None
    test_create_account_records_consent_for_the_waiting_host_only = test_refused_when_not_waiting = None
    test_needs_page_names_the_host_and_kind = None


if __name__ == "__main__":
    unittest.main()
