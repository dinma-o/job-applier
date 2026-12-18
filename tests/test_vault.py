import json
import stat
import tempfile
import unittest
from pathlib import Path

from job_applier.apply import vault as V
from job_applier.apply.vault import ConsentRequired, DomainError, Vault, VaultError

HOST = "acme.myworkdayjobs.com"
EMAIL = "alex.rivera@example.com"


class FakeSecurity:
    """Emulates the keychain; records every argv and stdin."""

    def __init__(self, fail_add=False):
        self.items = {}
        self.calls = []
        self.fail_add = fail_add

    def __call__(self, argv, stdin):
        self.calls.append((list(argv), stdin))
        if argv[1:] == ["-i"]:
            if self.fail_add:
                return 1, ""
            t = stdin.split()
            assert t[0] == "add-generic-password"
            s, a, x = t[t.index("-s") + 1], t[t.index("-a") + 1], t[t.index("-X") + 1]
            self.items[(s, a)] = bytes.fromhex(x).decode()
            return 0, ""
        cmd = argv[1]
        s, a = argv[argv.index("-s") + 1], argv[argv.index("-a") + 1]
        if cmd == "find-generic-password":
            if (s, a) not in self.items:
                return 44, ""
            return 0, self.items[(s, a)] + "\n"
        if cmd == "delete-generic-password":
            return (0, "") if self.items.pop((s, a), None) is not None else (44, "")
        raise AssertionError(argv)


class VaultTest(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self.addCleanup(self._td.cleanup)
        self.sec = FakeSecurity()
        self.v = Vault(Path(self._td.name), runner=self.sec)

    def test_roundtrip_and_no_secret_in_argv(self):
        self.v.save_credential(HOST, EMAIL, "Tr0ub4dor&3-fake-pw")
        c = self.v.get_credential(HOST)
        self.assertEqual((c.domain, c.email, c.password), (HOST, EMAIL, "Tr0ub4dor&3-fake-pw"))
        self.assertNotIn("Tr0ub4dor", repr(c))
        for argv, _ in self.sec.calls:
            self.assertNotIn("Tr0ub4dor&3-fake-pw", " ".join(argv))
            self.assertNotIn("Tr0ub4dor&3-fake-pw".encode().hex(), " ".join(argv))
        self.assertEqual(self.sec.calls[0][0][1:], ["-i"])
        self.assertIn(f"-s job-applier:{HOST} ", self.sec.calls[0][1])

    def test_lookalike_domains_rejected(self):
        self.v.save_credential(HOST, EMAIL, "x" * 24)
        for bad in ("evil.com", HOST + ".evil.com", "myworkdayjobs.com", "x." + HOST,
                    "acme.myworkdayjobs.com.evil.com"):
            self.assertIsNone(self.v.get_credential(bad), bad)
        self.assertEqual(self.v.get_credential("https://ACME.myworkdayjobs.com./x").email, EMAIL)

    def test_userinfo_trick_raises(self):
        with self.assertRaises(DomainError):
            self.v.get_credential("https://" + HOST + "@evil.com/")

    def test_bad_domains(self):
        for bad in ("", "localhost", "1.2.3.4", "a b.com", "http://a.example.com", "https://u:p@a.example.com"):
            with self.assertRaises(DomainError):
                self.v.get_credential(bad)

    def test_bad_email_and_failed_write(self):
        with self.assertRaises(VaultError):
            self.v.save_credential(HOST, "a b@example.com", "x" * 24)
        v = Vault(Path(self._td.name), runner=FakeSecurity(fail_add=True))
        with self.assertRaises(VaultError):
            v.save_credential(HOST, EMAIL, "x" * 24)
        self.assertEqual(v.status()["credentials"], [])

    def test_delete(self):
        self.v.save_credential(HOST, EMAIL, "x" * 24)
        self.assertTrue(self.v.delete_credential(HOST))
        self.assertFalse(self.v.delete_credential(HOST))
        self.assertIsNone(self.v.get_credential(HOST))
        self.assertEqual(self.sec.items, {})

    def test_generator(self):
        for _ in range(50):
            p = V.generate_password()
            self.assertGreaterEqual(len(p), 20)
            self.assertTrue(any(c.islower() for c in p) and any(c.isupper() for c in p))
            self.assertTrue(any(c.isdigit() for c in p))
            self.assertTrue(any(c in V.DEFAULT_SYMBOLS for c in p))
            self.assertFalse(set(p) & set("\"'\\`<>& 0O1lI"))
        self.assertNotEqual(V.generate_password(), V.generate_password())
        with self.assertRaises(ValueError):
            V.generate_password(10)
        with self.assertRaises(ValueError):
            V.generate_password(24, "\"'")
        self.assertTrue(any(c in "$" for c in V.generate_password(40, "$")))

    def test_consent_gate_and_pending_flow(self):
        self.assertFalse(self.v.create_account_allowed(HOST))
        with self.assertRaises(ConsentRequired):
            self.v.create_pending_credential(HOST, EMAIL)
        self.assertEqual(self.sec.items, {})
        self.v.record_consent(HOST)
        self.assertTrue(self.v.create_account_allowed(HOST))
        self.assertFalse(self.v.create_account_allowed("evil.com"))
        pw = self.v.create_pending_credential(HOST, EMAIL)
        c = self.v.get_credential(HOST)
        self.assertTrue(c.pending)
        self.assertEqual(c.password, pw)
        self.v.confirm_account(HOST)
        self.assertFalse(self.v.get_credential(HOST).pending)
        self.assertFalse(self.v.discard_pending(HOST))  # confirmed ones stay
        self.v.revoke_consent(HOST)
        self.assertFalse(self.v.create_account_allowed(HOST))

    def test_discard_pending(self):
        self.v.record_consent(HOST)
        self.v.create_pending_credential(HOST, EMAIL)
        self.assertTrue(self.v.discard_pending(HOST))
        self.assertIsNone(self.v.get_credential(HOST))

    def test_sessions_private_scoped_and_rejected(self):
        state = {"cookies": [{"name": "a", "value": "b"}], "origins": []}
        path = self.v.save_session(HOST, state)
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(path.parent.stat().st_mode), 0o700)
        self.assertEqual(self.v.load_session(HOST), state)
        self.assertIsNone(self.v.load_session("evil.com"))
        self.assertIsNone(self.v.load_session(HOST + ".evil.com"))
        self.assertTrue(self.v.mark_rejected(HOST))
        self.assertIsNone(self.v.load_session(HOST))
        self.assertFalse(self.v.mark_rejected(HOST))

    def test_mark_rejected_deletes_credential_and_session_but_keeps_consent(self):
        self.v.record_consent(HOST)
        self.v.save_credential(HOST, EMAIL, "Fake-pw-1234567890abc")
        self.v.save_session(HOST, {"cookies": []})
        self.assertTrue(self.v.mark_rejected(HOST))
        self.assertIsNone(self.v.get_credential(HOST))
        self.assertIsNone(self.v.load_session(HOST))
        self.assertEqual(self.sec.items, {})
        self.assertTrue(self.v.create_account_allowed(HOST))
        self.assertFalse(self.v.mark_rejected(HOST))

    def test_status_names_only(self):
        self.v.save_credential(HOST, EMAIL, "SecretPw-fake-1234567", pending=True)
        self.v.save_session("jobs.example.com", {"cookies": [{"value": "COOKIEVAL"}]})
        self.v.record_consent(HOST)
        st = self.v.status()
        self.assertEqual(st["credentials"], [{"domain": HOST, "email": EMAIL, "pending": True}])
        self.assertEqual(st["sessions"], ["jobs.example.com"])
        self.assertEqual(st["consent"], [HOST])
        blob = json.dumps(st) + (self.v.dir / "vault-index.json").read_text()
        self.assertNotIn("SecretPw", blob)
        self.assertNotIn("COOKIEVAL", blob)


if __name__ == "__main__":
    unittest.main()
