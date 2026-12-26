"""Web app: bind, pairing, cookies, CSRF, headers, audit log. Fake data only; a real server on 127.0.0.1:0."""

from __future__ import annotations

import json
import os
import stat
import unittest
from datetime import datetime, timedelta, timezone

from job_applier.web import auth, server

from .webtest_util import WebBase

NOW = datetime(2026, 12, 20, 12, 0, tzinfo=timezone.utc)


class BindTests(WebBase):
    def test_refuses_any_other_host(self):
        for host in ("0.0.0.0", "", "localhost", "192.168.1.5", "::"):
            with self.assertRaises(server.BindRefused):
                server.make_server(self.app, host, 0)

    def test_listens_on_loopback_only(self):
        self.assertEqual(self.srv.server_address[0], "127.0.0.1")

    def test_wrong_host_header_refused(self):
        st, _, _ = self.request("GET", "/pair", headers={"Host": "evil.example"})
        self.assertEqual(st, 421)
        st, _, _ = self.request("GET", "/pair", headers={"Host": "mac.tail1234.ts.net"})
        self.assertEqual(st, 200)


class PairingTests(unittest.TestCase):
    def test_success_single_use_and_expiry(self):
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            clock = [NOW]
            p = auth.Pairing(d, now=lambda: clock[0])
            code = p.new_code()
            self.assertRegex(code, r"^\d{6}$")
            self.assertEqual(stat.S_IMODE(os.stat(p.path).st_mode), 0o600)
            self.assertNotIn(code, p.path.read_text())  # only a hash is stored
            self.assertFalse(p.consume("000000" if code != "000000" else "111111"))
            self.assertTrue(p.consume(code))
            self.assertFalse(p.consume(code))  # single use
            code = p.new_code()
            clock[0] = NOW + timedelta(minutes=10, seconds=1)
            self.assertFalse(p.consume(code))  # expired
            code = p.new_code()
            clock[0] += timedelta(minutes=9)
            self.assertTrue(p.consume(code))

    def test_limiter_locks_after_five_and_unlocks(self):
        t = [0.0]
        lim = auth.PairLimiter(clock=lambda: t[0])
        for _ in range(4):
            lim.fail()
        self.assertFalse(lim.locked())
        lim.fail()
        self.assertTrue(lim.locked())
        t[0] = 599
        self.assertTrue(lim.locked())
        t[0] = 601
        self.assertFalse(lim.locked())

    def test_old_failures_age_out(self):
        t = [0.0]
        lim = auth.PairLimiter(clock=lambda: t[0])
        for _ in range(4):
            lim.fail()
        t[0] = 700
        lim.fail()
        self.assertFalse(lim.locked())

    def test_device_expiry_slides(self):
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            clock = [NOW]
            store = auth.DeviceStore(d, now=lambda: clock[0])
            _, token = store.add("iPhone Safari")
            self.assertEqual(stat.S_IMODE(os.stat(store.path).st_mode), 0o600)
            self.assertNotIn(token, store.path.read_text())
            clock[0] = NOW + timedelta(days=10)
            self.assertIsNotNone(store.lookup(token))  # renews last_seen
            clock[0] = NOW + timedelta(days=20)
            self.assertIsNotNone(store.lookup(token))  # 10 days since the renewal
            clock[0] = NOW + timedelta(days=40)
            self.assertIsNone(store.lookup(token))  # idle for more than 14 days
            self.assertIsNone(store.lookup("x" * 64))

    def test_absolute_limit_since_pairing(self):
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            clock = [NOW]
            store = auth.DeviceStore(d, now=lambda: clock[0])
            _, token = store.add("iPhone Safari")
            for day in range(10, 90, 10):  # used every 10 days: always renewed
                clock[0] = NOW + timedelta(days=day)
                store._last_write.clear()  # the test clock jumps; real renewals are throttled to one write a minute
                self.assertIsNotNone(store.lookup(token), day)
            clock[0] = NOW + timedelta(days=91)
            self.assertIsNone(store.lookup(token))  # 90 days after pairing, even though used 11 days ago

    def test_revoke_all_refuses_every_token(self):
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            store = auth.DeviceStore(d, now=lambda: NOW)
            tokens = [store.add(f"d{i}")[1] for i in range(3)]
            self.assertEqual(store.revoke_all(), 3)
            self.assertEqual(store.list(), [])
            self.assertTrue(all(store.lookup(t) is None for t in tokens))

    def test_revoke(self):
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            store = auth.DeviceStore(d)
            a, ta = store.add("one")
            b, tb = store.add("two")
            self.assertTrue(store.revoke(a))
            self.assertIsNone(store.lookup(ta))
            self.assertIsNotNone(store.lookup(tb))
            self.assertFalse(store.revoke("nope"))
            self.assertEqual(store.revoke_all(), 1)
            self.assertIsNone(store.lookup(tb))


class FlowTests(WebBase):
    def test_pair_page_open_and_everything_else_redirects(self):
        st, _, body = self.request("GET", "/pair")
        self.assertEqual(st, 200)
        self.assertIn(b"pairing code", body.lower())
        for path in ("/", "/queue", "/needs", "/manual", "/live/abcdef12"):
            st, hd, _ = self.request("GET", path)
            self.assertEqual((st, hd["location"]), (303, "/pair"), path)

    def test_api_without_session_is_401(self):
        for method, path in (("GET", "/api/status"), ("POST", "/api/select"), ("POST", "/api/start")):
            st, _, _ = self.request(method, path, json_body={} if method == "POST" else None)
            self.assertEqual(st, 401, path)

    def test_wrong_and_right_code(self):
        self.app.pairing.new_code()
        st, hd, _ = self.request("POST", "/pair", form={"code": "abcdef"})
        self.assertEqual(st, 403)
        self.assertNotIn("set-cookie", hd)
        token, _ = self.pair()
        st, _, _ = self.request("GET", "/", cookie=token)
        self.assertEqual(st, 200)

    def test_lockout_blocks_even_the_right_code(self):
        code = self.app.pairing.new_code()
        wrong = "000000" if code != "000000" else "111111"
        for _ in range(5):
            st, _, _ = self.request("POST", "/pair", form={"code": wrong})
            self.assertEqual(st, 403)
        st, hd, _ = self.request("POST", "/pair", form={"code": code})
        self.assertEqual(st, 429)
        self.assertNotIn("set-cookie", hd)

    def test_code_cannot_be_reused(self):
        code = self.app.pairing.new_code()
        self.assertEqual(self.request("POST", "/pair", form={"code": code})[0], 303)
        self.assertEqual(self.request("POST", "/pair", form={"code": code})[0], 403)

    def test_cookie_flags(self):
        code = self.app.pairing.new_code()
        _, hd, _ = self.request("POST", "/pair", form={"code": code}, headers={"User-Agent": "Mozilla/5.0 (iPhone) Safari"})
        c = hd["set-cookie"]
        for flag in ("HttpOnly", "SameSite=Strict", "Path=/", f"Max-Age={14 * 86400}"):
            self.assertIn(flag, c)
        self.assertNotIn("Secure", c)
        code = self.app.pairing.new_code()
        _, hd, _ = self.request("POST", "/pair", form={"code": code}, headers={"X-Forwarded-Proto": "https"})
        self.assertIn("Secure", hd["set-cookie"])
        self.assertEqual(self.app.devices.list()[0].label, "iPhone Safari")

    def test_cookie_renewed_on_use(self):
        token, _ = self.pair()
        _, hd, _ = self.request("GET", "/queue", cookie=token)
        self.assertIn(f"Max-Age={14 * 86400}", hd["set-cookie"])

    def test_csrf_required_on_post(self):
        token, csrf = self.pair()
        body = {"refs": []}
        st, _, _ = self.request("POST", "/api/select", json_body=body, cookie=token)
        self.assertEqual(st, 403)
        st, _, _ = self.request("POST", "/api/select", json_body=body, cookie=token, csrf="0" * 40)
        self.assertEqual(st, 403)
        st, _, _ = self.request("POST", "/api/select", json_body=body, cookie=token, csrf=csrf)
        self.assertEqual(st, 200)
        st, _, page = self.request("GET", "/", cookie=token)
        self.assertIn(csrf.encode(), page)  # embedded in the page for the script

    def test_origin_checked(self):
        token, csrf = self.pair()
        host = f"127.0.0.1:{self.port}"
        st, _, _ = self.request("POST", "/api/select", json_body={"refs": []}, cookie=token, csrf=csrf,
                                headers={"Origin": "https://evil.example"})
        self.assertEqual(st, 403)
        st, _, _ = self.request("POST", "/api/select", json_body={"refs": []}, cookie=token, csrf=csrf,
                                headers={"Origin": "null"})
        self.assertEqual(st, 403)  # null origin without the browser's same-origin vouching
        st, _, _ = self.request("POST", "/api/select", json_body={"refs": []}, cookie=token, csrf=csrf,
                                headers={"Origin": "null", "Sec-Fetch-Site": "cross-site"})
        self.assertEqual(st, 403)
        st, _, _ = self.request("POST", "/api/select", json_body={"refs": []}, cookie=token, csrf=csrf,
                                headers={"Origin": "null", "Sec-Fetch-Site": "same-origin"})
        self.assertEqual(st, 200)  # Safari: same-site form post with Origin null
        st, _, _ = self.request("POST", "/api/select", json_body={"refs": []}, cookie=token, csrf=csrf,
                                headers={"Origin": f"http://{host}"})
        self.assertEqual(st, 200)
        code = self.app.pairing.new_code()
        st, _, _ = self.request("POST", "/pair", form={"code": code}, headers={"Origin": "https://evil.example"})
        self.assertEqual(st, 403)

    def test_tailscale_serve_origin_accepted(self):
        """Behind `tailscale serve`: Safari sends Origin https://<name>.ts.net (no port); Host may be the ts.net
        name (sometimes with :443) or 127.0.0.1 with X-Forwarded-Host carrying the ts.net name."""
        ts = "macbook.tailexample.ts.net"
        fwd = {"X-Forwarded-Proto": "https", "Origin": f"https://{ts}"}
        for extra in ({"Host": ts}, {"Host": f"{ts}:443"}, {"X-Forwarded-Host": ts}):
            code = self.app.pairing.new_code()
            st, hd, _ = self.request("POST", "/pair", form={"code": code}, headers={**fwd, **extra})
            self.assertEqual(st, 303, extra)
            self.assertIn("Secure", hd.get("set-cookie", ""), extra)
        code = self.app.pairing.new_code()
        st, _, _ = self.request("POST", "/pair", form={"code": code},
                                headers={"Origin": "https://evil.example", "X-Forwarded-Host": "evil.example"})
        self.assertEqual(st, 403)

    def test_security_headers_everywhere(self):
        token, _ = self.pair()
        for method, path, ck in (("GET", "/pair", None), ("GET", "/", token), ("GET", "/static/app.css", None),
                                 ("GET", "/nope", token), ("GET", "/api/status", None), ("GET", "/", None)):
            _, hd, _ = self.request(method, path, cookie=ck)
            self.assertEqual(hd["content-security-policy"], server.CSP, path)
            self.assertIn("script-src 'self'", hd["content-security-policy"])
            self.assertIn("frame-ancestors 'none'", hd["content-security-policy"])
            self.assertEqual(hd["x-content-type-options"], "nosniff")
            self.assertEqual(hd["referrer-policy"], "same-origin")
            self.assertEqual(hd["cache-control"], "no-store")

    def test_pages_have_no_inline_script(self):
        token, _ = self.pair()
        for path in ("/pair", "/", "/queue", "/needs", "/manual"):
            _, _, body = self.request("GET", path, cookie=token)
            text = body.decode()
            self.assertNotIn("onclick=", text)
            for tag in text.split("<script")[1:]:
                self.assertIn("src=", tag.split(">")[0])

    def test_pair_new_only_for_truly_local_requests(self):
        st, _, body = self.request("GET", "/pair/new")
        self.assertEqual(st, 200)
        st, _, body = self.request("POST", "/pair/new")
        self.assertEqual(st, 200)
        code = __import__("re").search(rb'class="code">(\d{6})<', body).group(1).decode()
        self.assertTrue(self.app.pairing.consume(code))
        for extra in ({"X-Forwarded-For": "100.64.0.1"}, {"Tailscale-User-Login": "x@example.com"},
                      {"X-Forwarded-Proto": "https"}, {"Host": "mac.tail1234.ts.net"}):
            st, _, _ = self.request("POST", "/pair/new", headers=extra)
            self.assertEqual(st, 404, extra)
        self.assertFalse(self.app.pairing.path.exists())

    def test_revoked_device_is_refused_at_once(self):
        token, _ = self.pair()
        dev = self.app.devices.list()[0]
        self.app.devices.revoke(dev.id)
        self.assertEqual(self.request("GET", "/queue", cookie=token)[0], 303)

    def test_audit_log_has_no_secrets(self):
        code = self.app.pairing.new_code()
        self.request("POST", "/pair", form={"code": "999999"})
        _, hd, _ = self.request("POST", "/pair", form={"code": code})
        token = hd["set-cookie"].split(";")[0].split("=", 1)[1]
        csrf = auth.csrf_for(token)
        j = self.add_job()
        ref = __import__("job_applier.web.board", fromlist=["x"]).job_ref(j.job_id)
        self.api("/api/select", {"refs": [ref]}, token, csrf)
        log = self.app.audit.path
        self.assertEqual(stat.S_IMODE(os.stat(log).st_mode), 0o600)
        text = log.read_text()
        for secret in (code, token, csrf, "999999", "Acme", "Software", "@"):
            self.assertNotIn(secret, text)
        actions = [line.split()[2] for line in text.splitlines()]
        self.assertEqual(actions[:2], ["pair_fail", "pair"])
        self.assertIn("select", actions)
        with self.assertRaises(ValueError):
            self.app.audit.write("x", "password")

    def test_devices_file_has_hash_only(self):
        token, _ = self.pair()
        raw = (self.data / "web_devices.json").read_text()
        self.assertNotIn(token, raw)
        self.assertIn(auth._hash(token), raw)
        self.assertEqual(stat.S_IMODE(os.stat(self.data / "web_devices.json").st_mode), 0o600)
        json.loads(raw)


if __name__ == "__main__":
    unittest.main()
