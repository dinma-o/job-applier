"""Automatic employer-account creation (D44 reversed): local fixture pages, the fake Keychain, no network, no real site."""

from __future__ import annotations

import json
import logging
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from job_applier import cli, notify
from job_applier.apply import handoff as hand
from job_applier.apply import vault as V
from job_applier.apply.fields import FillPlan
from job_applier.apply.vault import PasswordRules, Vault
from job_applier.config import AccountsSettings, NotifySettings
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
PHONE = "555-0100"
GOOD, BAD = "pw-fake-123", "pw-wrong-123"


class _EventSec(FakeSecurity):
    """Fake Keychain that also notes when a password was written (to assert save-before-fill)."""

    def __init__(self, events):
        super().__init__()
        self.events = events

    def __call__(self, argv, stdin):
        if argv[1:] == ["-i"]:
            self.events.append("save")
        return super().__call__(argv, stdin)


class _Ctx:
    def __init__(self, real, owner):
        self._real, self._owner = real, owner

        def serve(route):
            req = route.request
            path = req.url.split("//", 1)[1].split("/", 1)[1].split("?")[0]
            cookie = req.headers.get("cookie", "") or ""
            if path == "__record":
                owner.records.append(json.loads(req.post_data or "{}"))
                owner.events.append("create")
                route.fulfill(status=204, body="")
                return
            if path == "signin":
                name = "login_signin.html"
            elif (path == "job" and ("sid=ok" in cookie or owner.verified)):
                name = "mock_form.html"
            elif path == "job" and owner.scenario == "signin":
                name = "login_signin.html"
            else:
                name = "acct_create.html"
            body = (FIX / name).read_text()
            if name == "acct_create.html":
                body = f"<script>window.SCENARIO={json.dumps(owner.scenario)}</script>" + body
            route.fulfill(status=200, content_type="text/html", body=body)

        real.route("**/*", serve)  # every request is answered from fixtures: nothing leaves the machine

    def __getattr__(self, name):
        return getattr(self._real, name)


class _FakePW:
    def __init__(self, owner):
        self._owner = owner

    def __enter__(self):
        self._cm = browser._real_sync_playwright()()
        pw = self._cm.__enter__()
        owner = self._owner
        chromium = SimpleNamespace(
            launch_persistent_context=lambda *a, **k: _Ctx(pw.chromium.launch_persistent_context(*a, **k), owner))
        return SimpleNamespace(chromium=chromium)

    def __exit__(self, *exc):
        return self._cm.__exit__(*exc)


class _Capture(logging.Handler):
    def __init__(self):
        super().__init__(logging.DEBUG)
        self.lines = []

    def emit(self, record):
        self.lines.append(record.getMessage())


class _Proc:
    def terminate(self):
        pass

    def wait(self, timeout=None):
        return 0

    def kill(self):
        pass


@unittest.skipUnless(HAVE_PW, "playwright not installed")
class AutoCreateTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.events, self.records, self.alerts = [], [], []
        self.scenario, self.verified = "ok", False
        self.sec = _EventSec(self.events)
        self.vault = Vault(self.root / "data", runner=self.sec)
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
        base = dict(vault=self.vault, email=EMAIL, name="Alex Rivera", phone=PHONE, auto_create=True)
        base.update(kw)
        return browser.LoginConfig(**base)

    def _handoff(self, on_alert):
        def notify_cb(company, reason):
            self.alerts.append((company, reason))
            on_alert(reason)
        return hand.Handoff(data_dir=self.root / "data", wait_minutes=1, notify=notify_cb, company="Acme Corp",
                            job_id="job1", sleep=lambda s: None, runner=lambda *a, **k: _Proc(), poll=0)

    def _run(self, scenario="ok", cfg=None, handoff=None):
        self.scenario = scenario
        return browser.run_application(
            URL, self.root / "prof", lambda snap: FillPlan(job_id="x", page_url=snap.page_url), resume_pdf="",
            screenshot_path=self.root / "s.png", approve=lambda s: "skip", hold=lambda: None,
            headless=True, unattended=True, login=cfg or self._cfg(), handoff=handoff)

    def _no_leak(self, res, *secrets):
        blob = "\n".join(res.summary.notes + self.log.lines + [res.reason, res.status] + [f"{a}" for a in self.alerts])
        for s in secrets + (EMAIL,):
            self.assertNotIn(s, blob)
        for argv, _ in self.sec.calls:
            for s in secrets:
                self.assertNotIn(s, " ".join(argv))

    # ------------------------------------------------------------- the happy path
    def test_full_creation_saves_first_ticks_required_only_and_signs_in(self):
        res = self._run("ok")
        self.assertNotEqual(res.status, "needs_human", res.summary.notes)
        self.assertEqual(len(self.records), 1)
        r = self.records[0]
        # saved to the Keychain before any field was typed, and before Create
        self.assertEqual(self.events[0], "save")
        self.assertLess(self.events.index("save"), self.events.index("fill"))
        self.assertLess(self.events.index("save"), self.events.index("create"))
        cred = self.vault.get_credential(HOST)
        self.assertEqual((r["pw"], r["vp"]), (cred.password, cred.password))
        self.assertGreaterEqual(len(cred.password), 12)
        self.assertEqual((r["first"], r["last"], r["email"], r["phone"]), ("Alex", "Rivera", EMAIL, PHONE))
        self.assertTrue(r["terms"] and r["priv"])
        for k in ("mk", "nl", "sh", "tc", "sms", "rm"):
            self.assertFalse(r[k], k)
        self.assertFalse(cred.pending)  # created: marked as a live account
        self.assertEqual(self.vault.created_today(), 1)
        self.assertIn("sid", [c["name"] for c in self.vault.load_session(HOST)["cookies"]])
        self._no_leak(res, cred.password)

    def test_password_follows_visible_rules(self):
        self._run("ok")
        pw = self.records[0]["pw"]
        self.assertTrue(any(c.islower() for c in pw) and any(c.isupper() for c in pw)
                        and any(c.isdigit() for c in pw) and any(not c.isalnum() for c in pw))
        self.assertGreaterEqual(len(pw), 12)
        r = V.parse_password_hints("Password must be between 10 and 16 characters, include a special character such as !@#")
        self.assertEqual((r.min_len, r.max_len, r.symbols), (10, 16, "!#@"))
        for _ in range(20):
            p = V.generate_for_rules(r)
            self.assertTrue(10 <= len(p) <= 16 and set(p) & set("!#@"))
        self.assertEqual(V.parse_password_hints("letters and numbers only").symbols, "")
        self.assertTrue(V.generate_for_rules(PasswordRules(symbols="")).isalnum())
        self.assertGreaterEqual(len(V.generate_for_rules()), 20)  # no rule found: 20+ mixed

    # --------------------------------------------------------- validation errors
    def test_validation_error_retries_once_with_keychain_updated_first(self):
        res = self._run("pwlen")
        self.assertNotEqual(res.status, "needs_human", res.summary.notes)
        self.assertEqual(len(self.records), 2)
        first, second = self.records
        self.assertGreater(len(first["pw"]), 16)
        self.assertLessEqual(len(second["pw"]), 16)
        self.assertEqual(self.vault.get_credential(HOST).password, second["pw"])  # Keychain holds the final one
        self.assertEqual(len(self.sec.items), 1)
        saves = [i for i, e in enumerate(self.events) if e == "save"]
        creates = [i for i, e in enumerate(self.events) if e == "create"]
        self.assertEqual(len(saves), 2)
        self.assertLess(saves[0], creates[0])
        self.assertTrue(creates[0] < saves[1] < creates[1])  # updated BEFORE the retry was pressed
        self.assertIn("fill", self.events[saves[1]:creates[1]])
        self._no_leak(res, first["pw"], second["pw"])

    # ----------------------------------------------------------------- hand-offs
    def test_captcha_hands_off_and_is_not_solved(self):
        h = self._handoff(lambda reason: hand.signal_skip("job1", self.root / "data"))
        res = self._run("captcha", handoff=h)
        self.assertEqual((res.status, res.reason), ("needs_human", "captcha"))
        self.assertEqual(self.alerts, [("Acme Corp", "captcha")])
        self.assertEqual(len(self.records), 1)  # pressed once, never retried around the challenge
        self.assertTrue(self.vault.get_credential(HOST).pending)
        self._no_leak(res, self.records[0]["pw"])

    def test_email_verification_hands_off_then_resumes_and_signs_in(self):
        def on_alert(reason):
            self.verified = True  # the owner verified from the phone
            hand.signal_resume("job1", self.root / "data")
        res = self._run("verify", handoff=self._handoff(on_alert))
        self.assertEqual(self.alerts, [("Acme Corp", "verify")])
        self.assertNotEqual(res.status, "needs_human", res.summary.notes)
        self.assertFalse(self.vault.get_credential(HOST).pending)
        self.assertEqual(len(self.records), 1)  # no second account
        self._no_leak(res, self.records[0]["pw"])

    def test_verify_alert_text_is_company_and_action_only(self):
        sent = []
        st = SimpleNamespace(notify=NotifySettings(iphone="reminders", quiet_hours=""))
        notify.handoff_needed(st, "Acme Corp", "verify", runner=lambda argv, **k: sent.append(argv) or SimpleNamespace(returncode=0, stdout="", stderr=""))
        blob = " ".join(sent[0])
        self.assertIn("Verify email: Acme Corp", blob)
        for bad in ("@", "http", "password"):
            self.assertNotIn(bad, blob.lower())
        self.assertIn("verify", hand.HANDOFF_REASONS)

    def test_verify_without_handoff_parks_as_login(self):
        res = self._run("verify")
        self.assertEqual((res.status, res.reason), ("needs_human", "login"))
        self.assertIn("Verify email", " ".join(res.summary.notes))

    def test_existing_account_without_saved_login_asks_for_a_reset(self):
        h = self._handoff(lambda reason: hand.signal_skip("job1", self.root / "data"))
        res = self._run("exists", handoff=h)
        self.assertEqual((res.status, res.reason), ("needs_human", "login"))
        self.assertIn("existing account", " ".join(res.summary.notes))
        self.assertIn("password unknown", " ".join(res.summary.notes))
        self.assertEqual(self.alerts, [("Acme Corp", "login")])
        self.assertIsNone(self.vault.get_credential(HOST))  # the unusable new password was dropped
        self.assertEqual(self.sec.items, {})
        self._no_leak(res, self.records[0]["pw"])

    def test_existing_account_with_saved_login_switches_to_sign_in(self):
        self.vault.save_credential(HOST, EMAIL, GOOD)
        self.events.clear()
        res = self._run("ok")
        self.assertNotEqual(res.status, "needs_human", res.summary.notes)
        self.assertEqual(self.records, [])  # Create was never pressed
        self.assertEqual(self.vault.created_today(), 0)
        self.assertIn("sid", [c["name"] for c in self.vault.load_session(HOST)["cookies"]])
        self._no_leak(res, GOOD)

    # --------------------------------------------------------------- safety rails
    def test_daily_brake_stops_creation(self):
        self.vault.record_creation("other.example.test")
        res = self._run("ok", cfg=self._cfg(max_new_per_day=1))
        self.assertEqual((res.status, res.reason), ("needs_human", "login"))
        self.assertIn("daily limit", " ".join(res.summary.notes))
        self.assertEqual((self.records, self.events, self.sec.items), ([], [], {}))

    def test_site_rejection_deletes_the_saved_login(self):
        self.vault.save_credential(HOST, EMAIL, BAD)
        self.vault.save_session(HOST, {"cookies": [], "origins": []})
        res = self._run("signin")
        self.assertEqual((res.status, res.reason), ("needs_human", "login"))
        self.assertIsNone(self.vault.get_credential(HOST))
        self.assertIsNone(self.vault.load_session(HOST))
        self.assertEqual(self.sec.items, {})
        self._no_leak(res, BAD)

    def test_auto_create_off_keeps_the_old_stop_before_create(self):
        self.vault.record_consent(HOST)
        res = self._run("ok", cfg=self._cfg(auto_create=False))
        self.assertEqual((res.status, res.reason), ("needs_human", "login"))
        self.assertIn("press Create yourself", " ".join(res.summary.notes))
        self.assertEqual(self.records, [])
        self.assertTrue(self.vault.get_credential(HOST).pending)

    def test_auto_create_off_without_consent_does_nothing(self):
        res = self._run("ok", cfg=self._cfg(auto_create=False))
        self.assertEqual((res.status, res.reason), ("needs_human", "login"))
        self.assertEqual((self.records, self.sec.items), ([], {}))

    def test_allowed_false_does_nothing(self):
        res = self._run("ok", cfg=self._cfg(allowed=False))
        self.assertEqual(res.status, "needs_human")
        self.assertEqual((self.records, self.events), ([], []))


class ConsentRuleTests(unittest.TestCase):
    def test_ticked(self):
        for label, req in [("I agree to the Terms of Use and Privacy Policy", False), ("Terms and Conditions", False),
                           ("I have read the privacy notice", False), ("I agree", False), ("I accept the privacy policy", False),
                           ("Candidate agreement *", True), ("I confirm I am over 18", True), ("Something unusual", True)]:
            self.assertTrue(browser._consent_decision(label, req), label)

    def test_never_ticked(self):
        for label, req in [("Send me promotional emails", False), ("Subscribe to our newsletter", False),
                           ("I agree to receive marketing emails", True), ("I agree to receive emails about jobs", False),
                           ("Share my data with partners", False), ("Share my information with third parties", True),
                           ("Join our talent community", False), ("Text me job alerts by SMS", False),
                           ("I agree to the terms and to receive text messages", True), ("Remember me on this device", False),
                           ("Something unusual", False)]:
            self.assertFalse(browser._consent_decision(label, req), label)


class VaultAccountTests(unittest.TestCase):
    def test_daily_counter_rolls_over_and_holds_hosts_only(self):
        from datetime import datetime, timedelta, timezone
        with tempfile.TemporaryDirectory() as d:
            v = Vault(Path(d), runner=FakeSecurity())
            now = datetime(2026, 1, 5, 12, tzinfo=timezone.utc)
            v.record_creation(HOST, now - timedelta(hours=30))
            v.record_creation(HOST, now - timedelta(hours=2))
            v.record_creation("b.example.test", now)
            self.assertEqual(v.created_today(now), 2)
            self.assertNotIn("@", (Path(d) / "sessions" / "vault-index.json").read_text())

    def test_pending_credential_without_consent_for_auto_create(self):
        with tempfile.TemporaryDirectory() as d:
            v = Vault(Path(d), runner=FakeSecurity())
            with self.assertRaises(V.ConsentRequired):
                v.create_pending_credential(HOST, EMAIL)
            self.assertTrue(v.create_pending_credential(HOST, EMAIL, require_consent=False))


class SettingsTests(unittest.TestCase):
    def test_defaults(self):
        a = AccountsSettings()
        self.assertEqual((a.allowed, a.auto_create, a.max_new_per_day, a.keychain_signin), (True, True, 10, True))

    def test_login_config_follows_settings(self):
        prof = SimpleNamespace(email=EMAIL, name="Alex Rivera", phone=PHONE)
        for acct, want in ((AccountsSettings(), (True, True, 10)), (AccountsSettings(auto_create=False, max_new_per_day=5), (False, True, 5))):
            with tempfile.TemporaryDirectory() as d:
                ctx = SimpleNamespace(settings=SimpleNamespace(data_dir=Path(d), accounts=acct), profile=lambda: prof)
                cfg = cli._login_config(ctx)
                self.assertEqual((cfg.auto_create, cfg.allowed, cfg.max_new_per_day), want)
                self.assertEqual(cfg.phone, PHONE)


if __name__ == "__main__":
    unittest.main()
