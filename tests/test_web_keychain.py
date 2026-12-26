"""A112 server routes: save-login and create-account for a job waiting at a sign-in step. Fake page, fake Keychain."""

from __future__ import annotations

from unittest import mock

from job_applier.apply import vault as V
from job_applier.apply.vault import Vault

from .test_vault import FakeSecurity
from .test_web_live import LiveBase, RAW
from .webtest_util import wait_for

HOST = "acme.example.test"
EMAIL = "alex.rivera@example.com"
PW = "pw-fake-Zq9-secret"


class KeychainRouteTests(LiveBase):
    kind = "sign_in_needed"

    def script(self, job_id, report, hooks):
        hand = hooks.handoff
        hand.poll = 0.05
        hand.page, hand.message, hand.host = self.page, RAW, getattr(self, "host", HOST)
        got = hand.wait(self.kind, lambda: False, page_kind="sign-in")
        hand.page = None
        self.outcome.append(got)
        return ("ready_to_review", "") if got == "resumed" else ("needs_you", "x")

    def setUp(self):
        super().setUp()
        self.sec = FakeSecurity()
        p = mock.patch.object(V, "_default_runner", self.sec)
        p.start()
        self.addCleanup(p.stop)

    def test_needs_page_names_the_host_and_kind(self):
        self.go()
        text = self.request("GET", "/needs", cookie=self.token)[2].decode()
        self.assertIn(f"Save your login for {HOST}", text)
        st, _, data = self.request("GET", "/api/queue", cookie=self.token)
        self.assertEqual(st, 200)

    def test_save_login_writes_keychain_resumes_and_never_logs_the_password(self):
        self.go()
        with self.assertNoLogs("job_applier", level="DEBUG"):
            st, out = self.post(f"/api/needs/{self.ref}/save-login", {"email": EMAIL, "password": PW})
        self.assertEqual((st, out["ok"], out["host"]), (200, True, HOST))
        self.assertNotIn(PW, str(out))
        self.assertEqual(Vault(self.data).get_credential(HOST).password, PW)
        for argv, _ in self.sec.calls:
            self.assertNotIn(PW, " ".join(argv))
        self.assertTrue(wait_for(lambda: self.outcome == ["resumed"]))
        audit = (self.data / "web_audit.log").read_text()
        self.assertIn("save_login", audit)
        for bad in (PW, EMAIL):
            self.assertNotIn(bad, audit)

    def test_csrf_and_pairing_are_required(self):
        self.go()
        self.assertEqual(self.post(f"/api/needs/{self.ref}/save-login", {"email": EMAIL, "password": PW}, csrf=False)[0], 403)
        st, _, _ = self.request("POST", f"/api/needs/{self.ref}/save-login", json_body={"email": EMAIL, "password": PW})
        self.assertIn(st, (401, 403))
        self.assertEqual(self.sec.items, {})

    def test_bad_input_is_refused(self):
        self.go()
        self.assertEqual(self.post(f"/api/needs/{self.ref}/save-login", {"email": EMAIL})[0], 400)
        self.assertEqual(self.post(f"/api/needs/{self.ref}/save-login", {"email": "not an email", "password": PW})[0], 409)
        self.assertEqual(self.post(f"/api/needs/{self.ref}/create-account", {})[0], 400)
        self.assertEqual(self.sec.items, {})

    def test_create_account_records_consent_for_the_waiting_host_only(self):
        self.go()
        st, out = self.post(f"/api/needs/{self.ref}/create-account", {"confirm": True, "host": "evil.test"})
        self.assertEqual((st, out["host"]), (200, HOST))  # the host in the request is ignored
        v = Vault(self.data)
        self.assertTrue(v.create_account_allowed(HOST))
        self.assertFalse(v.create_account_allowed("evil.test"))
        self.assertTrue(wait_for(lambda: self.outcome == ["resumed"]))

    def test_refused_when_not_waiting(self):
        for path, body in (("save-login", {"email": EMAIL, "password": PW}), ("create-account", {"confirm": True})):
            self.assertEqual(self.post(f"/api/needs/{self.ref}/{path}", body)[0], 409)


class WrongKindTests(KeychainRouteTests):
    kind = "captcha"

    def test_save_login_is_refused_at_a_captcha(self):
        self.go()
        st, out = self.post(f"/api/needs/{self.ref}/save-login", {"email": EMAIL, "password": PW})
        self.assertEqual(st, 409)
        self.assertEqual(self.sec.items, {})
        self.post("/api/skip", {"ref": self.ref})

    # the inherited tests assume a sign-in step: skip them here
    test_needs_page_names_the_host_and_kind = test_save_login_writes_keychain_resumes_and_never_logs_the_password = None
    test_csrf_and_pairing_are_required = test_bad_input_is_refused = None
    test_create_account_records_consent_for_the_waiting_host_only = test_refused_when_not_waiting = None
