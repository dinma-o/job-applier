"""Saved-login hand-off in the browser, with synthetic pages served from fixtures (no network) and a fake Keychain."""

from __future__ import annotations

import contextlib
import io
import json
import logging
import stat
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from job_applier import cli
from job_applier.apply.fields import FillPlan
from job_applier.apply.vault import Vault
from tests.test_vault import FakeSecurity

try:
    import playwright.sync_api  # noqa: F401
    from job_applier.apply import browser
    HAVE_PW = True
except ImportError:
    HAVE_PW = False

FIX = Path(__file__).parent / "fixtures"
HOST = "acme.example.test"
URL = f"https://{HOST}/job"
EMAIL = "alex.rivera@example.com"
GOOD, CAPTCHA, OTP, BAD = "pw-fake-123", "pw-captcha-123", "pw-otp-123", "pw-wrong-123"
PROBE_JS = """() => ({
  pws: Array.from(document.querySelectorAll('input[type=password]')).map(e => e.value),
  email: (document.querySelector('[data-automation-id=email]') || {}).value || '',
  first: (document.querySelector('#fn') || {}).value || '',
  terms: !!(document.querySelector('#terms') || {}).checked,
  created: !!window.__created, signins: window.__signins || 0})"""


class _Ctx:
    """Real persistent context whose network is the fixtures; records page state when closed."""

    def __init__(self, real, probes):
        self._real, self._probes = real, probes

        def serve(route):
            req = route.request
            path = req.url.split("//", 1)[1].split("/", 1)[1].split("?")[0]
            cookie = req.headers.get("cookie", "") or ""
            if path == "create":
                name = "login_create.html"
            elif path == "job" and "sid=ok" in cookie:
                name = "mock_form.html"
            else:
                name = "login_signin.html"
            route.fulfill(status=200, content_type="text/html", body=(FIX / name).read_text())

        real.route("**/*", serve)  # every request is answered from fixtures: nothing leaves the machine

    def close(self):
        for p in self._real.pages:
            try:
                self._probes.append(p.evaluate(PROBE_JS))
            except Exception:  # noqa: BLE001
                pass
        self._real.close()

    def __getattr__(self, name):
        return getattr(self._real, name)


class _FakePW:
    def __init__(self, probes):
        self._probes = probes

    def __enter__(self):
        self._cm = browser._real_sync_playwright()()
        pw = self._cm.__enter__()
        probes = self._probes
        chromium = SimpleNamespace(
            launch_persistent_context=lambda *a, **k: _Ctx(pw.chromium.launch_persistent_context(*a, **k), probes))
        return SimpleNamespace(chromium=chromium)

    def __exit__(self, *exc):
        return self._cm.__exit__(*exc)


class _Capture(logging.Handler):
    def __init__(self):
        super().__init__(logging.DEBUG)
        self.lines = []

    def emit(self, record):
        self.lines.append(record.getMessage())


@unittest.skipUnless(HAVE_PW, "playwright not installed")
class LoginFlowTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.sec = FakeSecurity()
        self.vault = Vault(self.root / "data", runner=self.sec)
        self.probes = []
        browser._real_sync_playwright = browser._sync_playwright
        p = mock.patch.object(browser, "_sync_playwright", lambda: (lambda: _FakePW(self.probes)))
        p.start()
        self.addCleanup(p.stop)
        w = mock.patch.object(browser, "LOGIN_WAIT_SECONDS", 4)
        w.start()
        self.addCleanup(w.stop)
        self.log = _Capture()
        logging.getLogger().addHandler(self.log)
        self.addCleanup(logging.getLogger().removeHandler, self.log)
        self._old_level = logging.getLogger().level
        logging.getLogger().setLevel(logging.DEBUG)
        self.addCleanup(logging.getLogger().setLevel, self._old_level)

    def _run(self, url=URL, login=True):
        cfg = browser.LoginConfig(vault=self.vault, email=EMAIL, name="Alex Rivera") if login else None
        return browser.run_application(
            url, self.root / "prof", lambda snap: FillPlan(job_id="x", page_url=snap.page_url), resume_pdf="",
            screenshot_path=self.root / "s.png", approve=lambda s: "skip", hold=lambda: None,
            headless=True, unattended=True, login=cfg)

    def _no_secret_leak(self, res, *secrets):
        blob = "\n".join(res.summary.notes + self.log.lines + [res.reason, res.status])
        for s in secrets:
            self.assertNotIn(s, blob)
        for argv, _ in self.sec.calls:
            for s in secrets:
                self.assertNotIn(s, " ".join(argv))

    def _cred(self, pw, host=HOST, consent=True):
        self.vault.save_credential(host, EMAIL, pw)
        if consent:
            self.vault.record_consent(host)

    # a
    def test_session_reuse_skips_sign_in(self):
        self.vault.save_session(HOST, {"cookies": [{"name": "sid", "value": "ok", "domain": HOST, "path": "/",
                                                    "secure": True, "httpOnly": False, "sameSite": "Lax",
                                                    "expires": -1}], "origins": []})
        res = self._run()
        self.assertNotEqual(res.status, "needs_human", res.summary.notes)
        self.assertEqual(self.sec.calls, [])  # the Keychain was never touched

    # b
    def test_credential_sign_in_success_saves_session(self):
        self._cred(GOOD)
        res = self._run()
        self.assertNotEqual(res.status, "needs_human", res.summary.notes)
        state = self.vault.load_session(HOST)
        self.assertIn("sid", [c["name"] for c in state["cookies"]])
        path = self.vault._session_path(HOST)
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(self.vault.dir.stat().st_mode), 0o700)
        self._no_secret_leak(res, GOOD)

    def test_invalid_credentials_mark_rejected_and_stop(self):
        self._cred(BAD)
        self.vault.save_session(HOST, {"cookies": [], "origins": []})  # stale, harmless
        res = self._run()
        self.assertEqual((res.status, res.reason), ("needs_human", "login"))
        self.assertIsNone(self.vault.get_credential(HOST))
        self.assertIsNone(self.vault.load_session(HOST))
        self.assertEqual(self.sec.items, {})
        self.assertTrue(self.vault.create_account_allowed(HOST))  # consent stays
        self.assertIn("rejected", " ".join(res.summary.notes))
        self._no_secret_leak(res, BAD)

    def test_captcha_prompt_stops_as_captcha(self):
        self._cred(CAPTCHA)
        res = self._run()
        self.assertEqual((res.status, res.reason), ("needs_human", "captcha"))
        self.assertIsNotNone(self.vault.get_credential(HOST))  # not a rejection
        self._no_secret_leak(res, CAPTCHA)

    def test_otp_prompt_stops_as_login(self):
        self._cred(OTP)
        res = self._run()
        self.assertEqual((res.status, res.reason), ("needs_human", "login"))
        self.assertIn("verification code", " ".join(res.summary.notes))
        self.assertIsNotNone(self.vault.get_credential(HOST))
        self._no_secret_leak(res, OTP)

    # c
    def test_saved_login_signs_in_without_account_consent(self):
        # A112: consent is only for creating an account; a login the owner saved is used on that exact host
        self._cred(GOOD, consent=False)
        res = self._run()
        self.assertNotEqual(res.status, "needs_human", res.summary.notes)
        self._no_secret_leak(res, GOOD)

    def test_keychain_signin_off_types_nothing(self):
        self._cred(GOOD, consent=False)
        cfg = browser.LoginConfig(vault=self.vault, email=EMAIL, name="Alex Rivera", keychain_signin=False)
        res = browser.run_application(
            URL, self.root / "prof", lambda snap: FillPlan(job_id="x", page_url=snap.page_url), resume_pdf="",
            screenshot_path=self.root / "s.png", approve=lambda s: "skip", hold=lambda: None,
            headless=True, unattended=True, login=cfg)
        self.assertEqual((res.status, res.reason), ("needs_human", "login"))
        self.assertEqual(self.probes[0]["pws"], [""])
        self.assertEqual((self.probes[0]["email"], self.probes[0]["signins"]), ("", 0))
        self.assertFalse(any(a[1] in ("find-generic-password",) for a, _ in self.sec.calls))

    def test_no_login_config_is_the_old_behaviour(self):
        self._cred(GOOD)
        res = self._run(login=False)
        self.assertEqual((res.status, res.reason), ("needs_human", "login"))
        self.assertEqual(self.probes[0]["email"], "")

    def test_lookalike_host_never_matches(self):
        self._cred(GOOD)
        self.vault.save_session(HOST, {"cookies": [{"name": "sid", "value": "ok", "domain": HOST, "path": "/",
                                                    "secure": True, "httpOnly": False, "sameSite": "Lax",
                                                    "expires": -1}], "origins": []})
        for evil in (f"{HOST}.evil.test", f"evil-{HOST}", "example.test"):
            self.probes.clear()
            res = self._run(f"https://{evil}/job")
            self.assertEqual((res.status, res.reason), ("needs_human", "login"), evil)
            self.assertEqual(self.probes[0]["email"], "", evil)
            self.assertEqual(self.probes[0]["pws"], [""], evil)
            self.assertIsNone(self.vault.get_credential(evil))
        self.assertFalse(any(a[1] == "find-generic-password" for a, _ in self.sec.calls))

    # 2
    def test_account_form_filled_but_consent_untouched_and_create_not_pressed(self):
        self.vault.record_consent(HOST)
        res = self._run()
        self.assertEqual((res.status, res.reason), ("needs_human", "login"))
        note = " ".join(res.summary.notes)
        self.assertIn(f"account form filled for {HOST}: tick the consent boxes and press Create yourself, "
                      f"then run ./run account-confirm {HOST}", note)
        cred = self.vault.get_credential(HOST)  # saved before anything was submitted
        self.assertTrue(cred.pending)
        self.assertEqual(cred.email, EMAIL)
        p = self.probes[0]
        self.assertEqual(p["pws"], [cred.password, cred.password])
        self.assertEqual((p["email"], p["first"]), (EMAIL, "Alex"))
        self.assertFalse(p["terms"])
        self.assertFalse(p["created"])
        self._no_secret_leak(res, cred.password)

    def test_account_form_never_overwrites_a_confirmed_login(self):
        self._cred(GOOD)
        page = (FIX / "login_create.html").read_text()
        self.assertIn("verifyPassword", page)
        # the create form on a host that already has a confirmed login: refuse, keep the old password
        with mock.patch.object(browser, "_password_inputs", lambda p: [object(), object()]), \
                mock.patch.object(browser, "_wall_frame", lambda p: object()):
            out = browser._fill_account_form(None, browser.LoginConfig(self.vault, EMAIL), HOST)
        self.assertFalse(out.ok)
        self.assertEqual(self.vault.get_credential(HOST).password, GOOD)


class AccountCommandTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.data = Path(self.tmp.name) / "data"
        self.sec = FakeSecurity()
        real = Vault
        p = mock.patch("job_applier.apply.vault.Vault", lambda d, runner=None: real(d, runner=self.sec))
        p.start()
        self.addCleanup(p.stop)

    def _ctx(self, host=""):
        return SimpleNamespace(settings=SimpleNamespace(data_dir=self.data), args=SimpleNamespace(host=host))

    def _run(self, fn, host="", answers=()):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), mock.patch("builtins.input", side_effect=list(answers)) as inp:
            code = fn(self._ctx(host))
        return code, out.getvalue(), inp

    def test_consent_asks_plain_question_and_records_exact_host(self):
        code, out, inp = self._run(cli.cmd_account_consent, HOST, ["y"])
        self.assertEqual(code, 0)
        self.assertIn(f"let the tool fill sign-in and create-account forms on {HOST} using the profile email "
                      f"and a generated password stored in your macOS keychain", inp.call_args[0][0].lower().replace("macos", "macOS"))
        v = Vault(self.data, runner=self.sec)
        self.assertTrue(v.create_account_allowed(HOST))
        self.assertFalse(v.create_account_allowed("evil." + HOST))

    def test_consent_declined_records_nothing(self):
        code, _, _ = self._run(cli.cmd_account_consent, HOST, ["n"])
        self.assertEqual(code, 1)
        self.assertFalse(Vault(self.data, runner=self.sec).create_account_allowed(HOST))

    def test_url_is_reduced_to_host_and_asked_again(self):
        code, out, inp = self._run(cli.cmd_account_consent, f"https://{HOST}/careers/job/1?x=2", ["y", "y"])
        self.assertEqual(code, 0)
        self.assertEqual(inp.call_count, 2)
        self.assertIn(HOST, out)
        self.assertTrue(Vault(self.data, runner=self.sec).create_account_allowed(HOST))

    def test_wildcards_and_junk_refused_without_asking(self):
        for bad in ("*.myworkdayjobs.com", ".example.test", "10.0.0.1", "acme/jobs", "not a host"):
            code, _, inp = self._run(cli.cmd_account_consent, bad, [])
            self.assertEqual(code, 1, bad)
            inp.assert_not_called()

    def test_accounts_lists_status_and_no_secrets(self):
        v = Vault(self.data, runner=self.sec)
        v.record_consent(HOST)
        v.save_credential(HOST, EMAIL, "pw-fake-SECRET-123456", pending=True)
        v.save_session(HOST, {"cookies": [{"name": "sid", "value": "COOKIE-SECRET"}], "origins": []})
        code, out, _ = self._run(cli.cmd_accounts)
        self.assertEqual(code, 0)
        self.assertIn(HOST, out)
        self.assertIn("pending", out)
        for s in ("SECRET", "COOKIE", EMAIL):
            self.assertNotIn(s, out)

    def test_confirm_and_forget(self):
        v = Vault(self.data, runner=self.sec)
        v.record_consent(HOST)
        v.save_credential(HOST, EMAIL, "pw-fake-123-abcdefghij", pending=True)
        v.save_session(HOST, {"cookies": []})
        self.assertEqual(self._run(cli.cmd_account_confirm, HOST)[0], 0)
        self.assertFalse(v.get_credential(HOST).pending)
        self.assertEqual(self._run(cli.cmd_account_forget, HOST)[0], 0)
        self.assertIsNone(v.get_credential(HOST))
        self.assertIsNone(v.load_session(HOST))
        self.assertFalse(v.create_account_allowed(HOST))
        self.assertEqual(self.sec.items, {})
        self.assertEqual(self._run(cli.cmd_account_confirm, HOST)[0], 1)  # nothing left to confirm

    def test_modes(self):
        v = Vault(self.data, runner=self.sec)
        v.record_consent(HOST)
        v.save_session(HOST, {"cookies": []})
        self.assertEqual(stat.S_IMODE(v.dir.stat().st_mode), 0o700)
        for f in v.dir.glob("*.json"):
            self.assertEqual(stat.S_IMODE(f.stat().st_mode), 0o600, f.name)

    def test_parser_has_the_commands_with_plain_help(self):
        helps = cli.build_parser().format_help()
        for name in ("accounts", "account-consent", "account-confirm", "account-forget"):
            self.assertIn(name, helps)


if __name__ == "__main__":
    unittest.main()
