"""A112: Keychain sign-in, sign_in_needed / sign_in_failed parks, save_login, the confirm-before-create flow, session
reuse and the daily cap. Fake Keychain, fake local pages (every request is answered from fixtures), no network."""

from __future__ import annotations

import json
import logging
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from job_applier.apply import handoff as hand
from job_applier.apply import vault as V
from job_applier.apply.fields import FillPlan
from job_applier.apply.vault import Vault
from tests.test_account_auto import _EventSec, _Proc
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
GOOD, BAD, OTP = "pw-fake-123", "pw-wrong-123", "pw-otp-123"
PROBE_JS = """() => ({signins: window.__signins || 0,
  pws: Array.from(document.querySelectorAll('input[type=password]')).map(e => e.value),
  boxes: Array.from(document.querySelectorAll('input[type=checkbox]')).filter(e => e.checked).map(e => e.id)})"""


class _Ctx:
    """Real persistent context whose network is the fixtures; page state is recorded when the context closes."""

    def __init__(self, real, owner):
        self._real, self._owner = real, owner

        def serve(route):
            req = route.request
            path = req.url.split("//", 1)[1].split("/", 1)[1].split("?")[0]
            cookie = req.headers.get("cookie", "") or ""
            sc = owner.scenario
            if path == "__record":
                owner.records.append(json.loads(req.post_data or "{}"))
                owner.events.append("create")
                route.fulfill(status=204, body="")
                return
            if path == "job" and "sid=ok" in cookie:
                name = "mock_form.html"
            elif sc == "modal":
                name = "login_modal.html"
            elif sc == "modal_over_create":
                name = "login_modal_over_create.html"
            elif sc == "signin":
                name = "login_signin.html"
            else:
                name = "acct_create.html"
            body = (FIX / name).read_text()
            if name == "acct_create.html":
                body = f"<script>window.SCENARIO={json.dumps(sc)}</script>" + body
            route.fulfill(status=200, content_type="text/html", body=body)

        real.route("**/*", serve)

    def close(self):
        for p in self._real.pages:
            try:
                self._owner.probes.append(p.evaluate(PROBE_JS))
            except Exception:  # noqa: BLE001
                pass
        self._real.close()

    def __getattr__(self, name):
        return getattr(self._real, name)


class _FakePW:
    def __init__(self, owner):
        self._owner = owner

    def __enter__(self):
        self._cm = browser._real_sync_playwright()()
        pw = self._cm.__enter__()
        owner = self._owner
        return SimpleNamespace(chromium=SimpleNamespace(
            launch_persistent_context=lambda *a, **k: _Ctx(pw.chromium.launch_persistent_context(*a, **k), owner)))

    def __exit__(self, *exc):
        return self._cm.__exit__(*exc)


class _Capture(logging.Handler):
    def __init__(self):
        super().__init__(logging.DEBUG)
        self.lines = []

    def emit(self, record):
        self.lines.append(record.getMessage())


@unittest.skipUnless(HAVE_PW, "playwright not installed")
class KeychainSigninTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.data = self.root / "data"
        self.events, self.records, self.alerts, self.probes, self.waiting = [], [], [], [], []
        self.scenario = "signin"
        self.sec = _EventSec(self.events)
        self.vault = Vault(self.data, runner=self.sec)
        browser._real_sync_playwright = browser._sync_playwright
        for p in (mock.patch.object(browser, "_sync_playwright", lambda: (lambda: _FakePW(self))),
                  mock.patch.object(browser, "LOGIN_WAIT_SECONDS", 4)):
            p.start()
            self.addCleanup(p.stop)
        real_fill = browser._fill_quiet

        def spy(loc, value):
            self.events.append("fill")
            return real_fill(loc, value)
        p = mock.patch.object(browser, "_fill_quiet", spy)
        p.start()
        self.addCleanup(p.stop)
        self.log = _Capture()
        logging.getLogger().addHandler(self.log)
        self.addCleanup(logging.getLogger().removeHandler, self.log)
        old = logging.getLogger().level
        logging.getLogger().setLevel(logging.DEBUG)
        self.addCleanup(logging.getLogger().setLevel, old)

    def _cfg(self, **kw):
        base = dict(vault=self.vault, email=EMAIL, name="Alex Rivera", phone="555-0100")
        base.update(kw)
        return browser.LoginConfig(**base)

    def _handoff(self, on_alert):
        def notify_cb(company, reason):
            self.alerts.append(reason)
            self.waiting.append(hand.list_waiting(self.data))
            on_alert(reason)
        return hand.Handoff(data_dir=self.data, wait_minutes=1, notify=notify_cb, company="Acme Corp", job_id="job1",
                            sleep=lambda s: None, runner=lambda *a, **k: _Proc(), poll=0)

    def _skip(self, reason):
        hand.signal_skip("job1", self.data)

    def _run(self, scenario, url=URL, cfg=None, on_alert=None):
        self.scenario = scenario
        return browser.run_application(
            url, self.root / "prof", lambda snap: FillPlan(job_id="x", page_url=snap.page_url), resume_pdf="",
            screenshot_path=self.root / "s.png", approve=lambda s: "skip", hold=lambda: None, headless=True,
            unattended=True, login=cfg or self._cfg(), handoff=self._handoff(on_alert or self._skip))

    def _no_leak(self, res, *secrets):
        """The password is in no note, log line, alert, audit file, exception text or Keychain argv."""
        blob = "\n".join(res.summary.notes + self.log.lines + [res.reason, res.status] + [str(a) for a in self.alerts]
                         + [str(w) for w in self.waiting])
        for f in self.data.rglob("*"):
            if f.is_file() and f.name != "vault-index.json" and not f.name.endswith(".session.json") and f.suffix != ".sqlite":
                blob += f.read_text(errors="ignore")
        for s in secrets:
            self.assertNotIn(s, blob)
            for argv, _ in self.sec.calls:
                self.assertNotIn(s, " ".join(argv))
        self.assertNotIn(EMAIL, "\n".join(self.log.lines))

    # --------------------------------------------------------------- 1. sign in from the Keychain
    def test_auto_sign_in_success_saves_the_session(self):
        self.vault.save_credential(HOST, EMAIL, GOOD)
        res = self._run("signin")
        self.assertNotEqual(res.status, "needs_human", res.summary.notes)
        self.assertEqual(self.alerts, [])
        self.assertIn("sid", [c["name"] for c in self.vault.load_session(HOST)["cookies"]])
        self._no_leak(res, GOOD)

    def test_modal_sign_in_over_the_application(self):
        self.vault.save_credential(HOST, EMAIL, GOOD)
        res = self._run("modal")
        self.assertNotEqual(res.status, "needs_human", res.summary.notes)
        self.assertEqual(self.alerts, [])
        self.assertIn("sid", [c["name"] for c in self.vault.load_session(HOST)["cookies"]])  # it really signed in
        self._no_leak(res, GOOD)

    def test_modal_sign_in_laid_over_a_create_account_form(self):
        # BDO's Workday: a Sign In dialog (one password box) over the create-account form (two password boxes)
        self.vault.save_credential(HOST, EMAIL, GOOD)
        res = self._run("modal_over_create")
        self.assertNotEqual(res.status, "needs_human", res.summary.notes)
        self.assertNotIn("sign-in view was not found", res.summary.notes or "")
        self.assertIn("sid", [c["name"] for c in self.vault.load_session(HOST)["cookies"]])  # it really signed in
        self._no_leak(res, GOOD)

    def test_saved_session_is_reused_and_a_stale_one_deleted(self):
        self.vault.save_session(HOST, {"cookies": [{"name": "sid", "value": "ok", "domain": HOST, "path": "/"}], "origins": []})
        res = self._run("signin")
        self.assertNotEqual(res.status, "needs_human", res.summary.notes)
        self.assertEqual(self.sec.calls, [])  # no Keychain read: the session was enough
        self.vault.save_session(HOST, {"cookies": [{"name": "other", "value": "x", "domain": HOST, "path": "/"}], "origins": []})
        self._run("signin")  # the site does not accept it
        self.assertIsNone(self.vault.load_session(HOST))

    # --------------------------------------------------------------- 2. nothing saved, then save_login
    def test_no_credentials_parks_as_sign_in_needed_with_the_host(self):
        res = self._run("signin")
        self.assertEqual((res.status, res.reason), ("needs_human", "login"))
        self.assertEqual(self.alerts, ["sign_in_needed"])
        self.assertEqual(self.waiting[0][0]["host"], HOST)
        self.assertEqual(self.waiting[0][0]["reason"], "sign_in_needed")
        self.assertEqual(self.probes[0]["pws"], [""])  # nothing was typed

    def test_save_login_resumes_the_parked_page_and_signs_in(self):
        calls = []

        def on_alert(reason):
            calls.append(hand.save_login("job1", EMAIL, GOOD, self.data, vault=self.vault))
        res = self._run("signin", on_alert=on_alert)
        self.assertEqual(calls, [HOST])
        self.assertEqual(self.alerts, ["sign_in_needed"])  # one park, then it signed in
        self.assertNotEqual(res.status, "needs_human", res.summary.notes)
        self.assertEqual(self.vault.get_credential(HOST).password, GOOD)
        for argv, stdin in self.sec.calls:
            self.assertNotIn(GOOD, " ".join(argv))  # stdin only, hex-encoded
        self._no_leak(res, GOOD)

    def test_save_login_only_fits_a_waiting_sign_in(self):
        with self.assertRaises(hand.HandoffError):
            hand.save_login("nobody", EMAIL, GOOD, self.data, vault=self.vault)
        self.assertEqual(self.sec.items, {})

    # --------------------------------------------------------------- 3. rejection
    def test_wrong_password_is_sign_in_failed_session_deleted_no_retry(self):
        self.vault.save_credential(HOST, EMAIL, BAD)
        self.vault.save_session(HOST, {"cookies": [], "origins": []})
        res = self._run("signin")
        self.assertEqual((res.status, res.reason), ("needs_human", "login"))
        self.assertEqual(self.alerts, ["sign_in_failed"])  # exactly one park, no loop
        self.assertEqual(self.probes[0]["signins"], 1)  # the site saw one attempt
        self.assertIsNone(self.vault.load_session(HOST))
        self.assertIsNone(self.vault.get_credential(HOST))
        self.assertEqual(self.sec.items, {})
        self._no_leak(res, BAD)

    def test_a_new_login_after_sign_in_failed_gets_one_more_try(self):
        self.vault.save_credential(HOST, EMAIL, BAD)

        def on_alert(reason):
            if reason == "sign_in_failed":
                hand.save_login("job1", EMAIL, GOOD, self.data, vault=self.vault)
        res = self._run("signin", on_alert=on_alert)
        self.assertEqual(self.alerts, ["sign_in_failed"])
        self.assertNotEqual(res.status, "needs_human", res.summary.notes)
        self._no_leak(res, GOOD, BAD)

    def test_emailed_code_after_sign_in_is_parked_as_email_code(self):
        self.vault.save_credential(HOST, EMAIL, OTP)
        res = self._run("signin")
        self.assertEqual(self.alerts, ["email_code"])
        self.assertEqual(res.status, "needs_human")
        self.assertIsNotNone(self.vault.get_credential(HOST))  # not a rejection: nothing deleted
        self._no_leak(res, OTP)

    # --------------------------------------------------------------- 4. exact host only
    def test_lookalike_host_never_gets_the_login(self):
        self.vault.save_credential(HOST, EMAIL, GOOD)
        self.sec.calls.clear()
        for look in (f"{HOST}.evil.test", "acme-example.test", f"evil.{HOST}", "xacme.example.test"):
            self.alerts.clear()
            res = self._run("signin", url=f"https://{look}/job")
            self.assertEqual(self.alerts, ["sign_in_needed"], look)
            self.assertEqual(self.probes[-1]["signins"], 0, look)
            self.assertEqual(res.status, "needs_human")
        self.assertFalse([a for a, _ in self.sec.calls if "find-generic-password" in a and f"job-applier:{HOST}" in a])
        self.assertIsNone(self.vault.get_credential(f"{HOST}.evil.test"))
        self.assertIsNone(self.vault.get_credential(f"evil.{HOST}"))
        with self.assertRaises(V.DomainError):
            V.normalize_domain(f"https://{HOST}@evil.test/")

    # --------------------------------------------------------------- 5. account creation asks first
    def test_create_account_asks_then_saves_before_filling_and_never_ticks(self):
        def on_alert(reason):
            if reason == "create_account_confirm":
                hand.allow_account("job1", self.data, vault=self.vault)
            else:
                hand.signal_skip("job1", self.data)
        res = self._run("ok", on_alert=on_alert)
        self.assertEqual(self.alerts, ["create_account_confirm", "consent_boxes"])
        self.assertEqual(self.waiting[0][0]["host"], HOST)
        self.assertTrue(self.vault.create_account_allowed(HOST))
        cred = self.vault.get_credential(HOST)
        self.assertTrue(cred.pending)
        self.assertGreaterEqual(len(cred.password), 20)
        self.assertEqual(self.events.index("save"), 0)  # Keychain first
        self.assertLess(self.events.index("save"), self.events.index("fill"))
        self.assertNotIn("create", self.events)  # Create was never pressed
        self.assertEqual(self.records, [])
        self.assertEqual(self.probes[0]["boxes"], [])  # no consent or marketing box was ticked
        self.assertEqual(self.vault.created_today(), 1)
        self._no_leak(res, cred.password)

    def test_consent_already_recorded_goes_straight_to_the_form(self):
        self.vault.record_consent(HOST)
        res = self._run("ok")
        self.assertEqual(self.alerts, ["consent_boxes"])
        self.assertEqual(self.probes[0]["boxes"], [])
        self.assertEqual(res.status, "needs_human")

    def test_captcha_is_parked_never_solved(self):
        self.vault.record_consent(HOST)
        res = self._run("captcha_present")
        self.assertEqual(self.alerts, ["captcha"])
        self.assertEqual((res.status, res.reason), ("needs_human", "captcha"))
        self.assertEqual(self.records, [])
        self.assertEqual(self.probes[0]["boxes"], [])

    def test_declined_or_skipped_confirm_creates_nothing(self):
        res = self._run("ok")
        self.assertEqual(self.alerts, ["create_account_confirm"])
        self.assertEqual((self.sec.items, self.records, self.vault.created_today()), ({}, [], 0))
        self.assertFalse(self.vault.create_account_allowed(HOST))
        self.assertEqual(res.status, "needs_human")

    def test_daily_cap_stops_creation(self):
        self.vault.record_consent(HOST)
        self.vault.record_creation("other.example.test")
        res = self._run("ok", cfg=self._cfg(max_new_per_day=1))
        self.assertIn("daily limit", " ".join(res.summary.notes))
        self.assertEqual((self.sec.items, self.records, self.events), ({}, [], []))
        self.assertEqual(self.vault.created_today(), 1)

    def test_keychain_signin_off_is_the_plain_hand_off(self):
        self.vault.save_credential(HOST, EMAIL, GOOD)
        self.sec.calls.clear()
        res = self._run("signin", cfg=self._cfg(keychain_signin=False))
        self.assertEqual(self.alerts, ["login"])
        self.assertEqual(self.probes[0]["signins"], 0)
        self.assertEqual(self.sec.calls, [])
        self.assertEqual(res.status, "needs_human")


@unittest.skipUnless(HAVE_PW, "playwright not installed")
class BoxClassificationTests(unittest.TestCase):
    def test_only_unclassifiable_consent_boxes_park(self):
        boxes = [dict(visible=True, checked=False, required=True, label="Accept"),
                 dict(visible=True, checked=False, required=False, label="Send me promotional emails"),
                 dict(visible=True, checked=False, required=False, label="Remember me"),
                 dict(visible=True, checked=False, required=False, label="I consent to the processing of my data by recruiters")]
        frame = SimpleNamespace(evaluate=lambda js: boxes)
        self.assertEqual(browser._unclassified_boxes(frame), 1)
        self.assertTrue(browser._consent_decision("I agree to the Terms of Use", False))
        self.assertFalse(browser._consent_decision("Subscribe to our newsletter", True))  # marketing: never, even if required


class PlainWordsAndCliTests(unittest.TestCase):
    def test_owner_facing_words(self):
        from job_applier.web import plain
        h = "acme.example.test"
        self.assertEqual(plain.plain_reason("sign_in_needed", "Acme", host=h), f"Save your login for {h}")
        self.assertEqual(plain.plain_reason("sign_in_failed", "Acme", host=h), f"{h} rejected the saved login")
        self.assertEqual(plain.plain_reason("create_account_confirm", "Acme", host=h), f"Create an account on {h}?")
        self.assertEqual(plain.plain_reason("consent_boxes", "Acme", host=h), f"Tick the consent boxes on {h}")
        self.assertEqual(plain.plain_reason("email_code", "Acme", host=h), f"Enter the emailed code for {h}")
        self.assertEqual(plain.plain_reason("captcha", "Acme", host=h), "Captcha on Acme")
        self.assertNotIn("<", plain.plain_reason("sign_in_needed", "Acme", host="<script>"))

    def test_accounts_allow_records_one_exact_host(self):
        from job_applier import cli
        with tempfile.TemporaryDirectory() as d:
            ctx = SimpleNamespace(settings=SimpleNamespace(data_dir=Path(d)), args=SimpleNamespace(action="allow", host="https://Acme.Example.test/jobs/1"))
            self.assertEqual(cli.cmd_accounts(ctx), 0)
            v = Vault(Path(d))
            self.assertTrue(v.create_account_allowed("acme.example.test"))
            self.assertFalse(v.create_account_allowed("evil.acme.example.test"))
            ctx.args.host = "*.example.test"
            self.assertEqual(cli.cmd_accounts(ctx), 1)

    def test_parser_has_accounts_allow(self):
        from job_applier import cli
        args = cli.build_parser().parse_args(["accounts", "allow", "acme.example.test"])
        self.assertEqual((args.action, args.host), ("allow", "acme.example.test"))


if __name__ == "__main__":
    unittest.main()
