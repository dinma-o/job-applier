"""Phone hand-off, stage 1: wait at a human step with the page open. Local fixture pages, fake clock, fake caffeinate,
fake alert runner. No network, no real Reminders, no model calls."""

from __future__ import annotations

import stat
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from job_applier import notify
from job_applier.apply import handoff as h
from job_applier.apply.fields import FillPlan
from job_applier.config import NotifySettings

try:
    import playwright.sync_api  # noqa: F401
    from job_applier.apply import browser
    HAVE_PW = True
except ImportError:
    HAVE_PW = False

FIX = Path(__file__).parent / "fixtures"
URL = "https://acme.example.test/job"
T0 = datetime(2026, 1, 5, 12, 0, tzinfo=timezone.utc)


class _Clock:
    def __init__(self):
        self.t = T0

    def now(self):
        return self.t

    def sleep(self, s):
        self.t += timedelta(seconds=s)


class _Proc:
    def __init__(self, cmd):
        self.cmd, self.terminated = cmd, False

    def terminate(self):
        self.terminated = True

    def wait(self, timeout=None):
        return 0

    def kill(self):
        self.terminated = True


class _Runner:
    def __init__(self):
        self.procs = []

    def __call__(self, cmd, **kw):
        self.procs.append(_Proc(cmd))
        return self.procs[-1]


def _mk(tmp, clock=None, **kw):
    clock = clock or _Clock()
    runner = kw.pop("runner", None) or _Runner()
    hd = h.Handoff(data_dir=Path(tmp), wait_minutes=kw.pop("wait_minutes", 1), company="Acme Robotics", job_id="acme:1",
                   now=clock.now, sleep=kw.pop("sleep", clock.sleep), runner=runner, **kw)
    return hd, clock, runner


class WaitTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def _rows(self):
        conn = h._connect(self.tmp.name)
        try:
            return [dict(r) for r in conn.execute("SELECT * FROM handoff ORDER BY id")]
        finally:
            conn.close()

    def test_cleared_when_check_turns_true(self):
        hd, clock, runner = _mk(self.tmp.name)
        calls = []
        self.assertEqual(hd.wait("login", lambda: calls.append(1) or len(calls) >= 3), "cleared")
        self.assertEqual([r["status"] for r in self._rows()], ["resumed"])
        self.assertEqual(clock.t, T0 + timedelta(seconds=4))  # two polls of 2 s
        self.assertTrue(all(p.terminated for p in runner.procs) and len(runner.procs) == 1)
        self.assertEqual(runner.procs[0].cmd[:2], ["caffeinate", "-di"])

    def test_resume_file_signal(self):
        hd, clock, _ = _mk(self.tmp.name)
        n = []

        def sleep(s):
            n.append(1)
            if len(n) == 2:
                h.signal_resume("acme:1", self.tmp.name)
        hd.sleep = sleep
        self.assertEqual(hd.wait("login", lambda: False), "resumed")
        self.assertFalse(list((Path(self.tmp.name) / "handoff").glob("*.resume")))  # consumed
        self.assertEqual(self._rows()[0]["status"], "resumed")

    def test_skip_signal(self):
        hd, _, _ = _mk(self.tmp.name)
        hd.sleep = lambda s: h.signal_skip("acme:1", self.tmp.name)
        self.assertEqual(hd.wait("captcha", lambda: False), "skipped")
        self.assertEqual(self._rows()[0]["status"], "skipped")

    def test_expiry(self):
        hd, clock, runner = _mk(self.tmp.name, wait_minutes=1)
        self.assertEqual(hd.wait("login", lambda: False), "expired")
        self.assertEqual(self._rows()[0]["status"], "expired")
        self.assertEqual(clock.t, T0 + timedelta(minutes=1))
        self.assertTrue(runner.procs[0].terminated)

    def test_stale_signal_ignored_and_files_private(self):
        h.signal_resume("acme:1", self.tmp.name)
        hd, _, _ = _mk(self.tmp.name)
        self.assertEqual(hd.wait("login", lambda: False), "expired")  # the old resume did not end it
        mode = stat.S_IMODE((Path(self.tmp.name) / "handoff" / "handoff.sqlite").stat().st_mode)
        self.assertEqual(mode, 0o600)
        p = h.signal_skip("x:2", self.tmp.name)
        self.assertEqual(stat.S_IMODE(p.stat().st_mode), 0o600)

    def test_ctrl_c_closes_row_and_caffeinate(self):
        hd, _, runner = _mk(self.tmp.name)

        def boom(s):
            raise KeyboardInterrupt
        hd.sleep = boom
        with self.assertRaises(KeyboardInterrupt):
            hd.wait("login", lambda: False)
        self.assertEqual(self._rows()[0]["status"], "skipped")
        self.assertTrue(all(p.terminated for p in runner.procs))

    def test_check_errors_mean_not_yet(self):
        hd, _, _ = _mk(self.tmp.name)
        self.assertEqual(hd.wait("login", lambda: 1 / 0), "expired")

    def test_alert_called_once_per_handoff(self):
        seen = []
        hd, _, _ = _mk(self.tmp.name, notify=lambda who, why: seen.append((who, why)))
        hd.wait("login", lambda: False)
        self.assertEqual(seen, [("Acme Robotics", "login")])

    def test_list_waiting(self):
        hd, clock, _ = _mk(self.tmp.name, wait_minutes=10)
        seen = []

        def sleep(s):
            seen.append(h.list_waiting(self.tmp.name, now=clock.now()))
            h.signal_skip("acme:1", self.tmp.name)
        hd.sleep = sleep
        hd.wait("captcha", lambda: False)
        (item,) = seen[0]
        self.assertEqual((item["id"], item["company"], item["reason"], item["minutes_left"]),
                         ("acme:1", "Acme Robotics", "captcha", 10.0))
        self.assertEqual(h.list_waiting(self.tmp.name, now=clock.now()), [])  # finished: no longer waiting


class AlertTextTests(unittest.TestCase):
    def test_company_and_action_only(self):
        cmds = []
        st = SimpleNamespace(notify=NotifySettings(iphone="reminders", quiet_hours=""))
        res = notify.handoff_needed(st, "Acme https://evil.example/x " + "a" + "@" + "b.example", "login",
                                    runner=lambda cmd, **k: cmds.append(cmd) or SimpleNamespace(returncode=0, stderr=""))
        self.assertTrue(res.ok)
        self.assertEqual(len(cmds), 1)
        text = " ".join(cmds[0][-3:])
        for bad in ("http", "@", "evil", "a@b"):
            self.assertNotIn(bad, text)
        self.assertIn("Acme", text)

    def test_off_sends_nothing(self):
        st = SimpleNamespace(notify=NotifySettings(iphone="off"))
        self.assertIsNone(notify.handoff_needed(st, "Acme", "login", runner=lambda *a, **k: self.fail("sent")))


class _Ctx:
    """Real persistent context answered from fixtures; remembers whether it was closed."""

    def __init__(self, real, serve_name, holder):
        self._real = real
        self.closed = False
        holder.append(self)
        real.route("**/*", lambda route: route.fulfill(
            status=200, content_type="text/html", body=(FIX / serve_name()).read_text()))

    def close(self):
        self.closed = True
        self._real.close()

    def __getattr__(self, name):
        return getattr(self._real, name)


class _FakePW:
    def __init__(self, serve_name, holder):
        self._serve, self._holder = serve_name, holder

    def __enter__(self):
        self._cm = browser._real_sync_playwright()()
        pw = self._cm.__enter__()
        serve, holder = self._serve, self._holder
        return SimpleNamespace(chromium=SimpleNamespace(
            launch_persistent_context=lambda *a, **k: _Ctx(pw.chromium.launch_persistent_context(*a, **k), serve, holder)))

    def __exit__(self, *exc):
        return self._cm.__exit__(*exc)


@unittest.skipUnless(HAVE_PW, "playwright not installed")
class BrowserHandoffTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.ctxs = []
        self.cleared = False
        browser._real_sync_playwright = browser._sync_playwright
        fake = lambda: (lambda: _FakePW(lambda: "mock_form.html" if self.cleared else "login_signin.html", self.ctxs))  # noqa: E731
        p = mock.patch.object(browser, "_sync_playwright", fake)
        p.start()
        self.addCleanup(p.stop)
        self.clock = _Clock()
        self.runner = _Runner()

    def _hand(self, sleep=None, wait_minutes=1, alerts=None):
        return h.Handoff(data_dir=self.root / "data", wait_minutes=wait_minutes, company="Acme Robotics", job_id="acme:1",
                         notify=(lambda who, why: alerts.append((who, why))) if alerts is not None else None,
                         now=self.clock.now, sleep=sleep or self.clock.sleep, runner=self.runner)

    def _run(self, handoff):
        return browser.run_application(
            URL, self.root / "prof", lambda snap: FillPlan(job_id="x", page_url=snap.page_url), resume_pdf="",
            screenshot_path=self.root / "s.png", approve=lambda s: "skip", hold=lambda: None,
            headless=True, unattended=True, handoff=handoff)

    def _statuses(self):
        return [r["status"] for r in self._rows()]

    def _rows(self):
        conn = h._connect(self.root / "data")
        try:
            return [dict(r) for r in conn.execute("SELECT * FROM handoff ORDER BY id")]
        finally:
            conn.close()

    def _assert_clean(self):
        self.assertTrue(self.ctxs and all(c.closed for c in self.ctxs), "browser left open")
        self.assertTrue(all(p.terminated for p in self.runner.procs), "caffeinate left running")

    def test_default_off_parks_and_closes_as_before(self):
        res = self._run(None)
        self.assertEqual((res.status, res.reason), ("needs_human", "login"))
        self._assert_clean()
        self.assertFalse((self.root / "data" / "handoff").exists())  # nothing recorded, nothing spawned
        self.assertEqual(self.runner.procs, [])

    def test_waits_then_continues_when_wall_clears(self):
        alerts, n = [], []

        def sleep(s):
            self.clock.sleep(s)
            n.append(1)
            if len(n) == 2:  # the owner signed in: the job page now shows the form
                self.cleared = True
                self.ctxs[0].pages[0].goto(URL)
        res = self._run(self._hand(sleep, alerts=alerts))
        self.assertEqual(res.status, "ready_to_review", res.summary.notes)
        self.assertEqual(self._statuses(), ["resumed"])
        self.assertEqual(alerts, [("Acme Robotics", "login")])
        self.assertEqual(len(self.runner.procs), 1)
        self._assert_clean()

    def test_resume_signal_reruns_flow(self):
        n = []

        def sleep(s):
            self.clock.sleep(s)
            n.append(1)
            if len(n) == 1:
                h.signal_resume("acme:1", self.root / "data")  # wall still up: a second wait follows
            if len(n) == 3:
                self.cleared = True
                self.ctxs[0].pages[0].goto(URL)
        res = self._run(self._hand(sleep))
        self.assertEqual(res.status, "ready_to_review", res.summary.notes)
        self.assertEqual(self._statuses(), ["resumed", "resumed"])
        self._assert_clean()

    def test_skip_signal_parks_needs_human(self):
        def sleep(s):
            h.signal_skip("acme:1", self.root / "data")
        res = self._run(self._hand(sleep))
        self.assertEqual((res.status, res.reason), ("needs_human", "login"))
        self.assertTrue(any("hand-off skipped" in n for n in res.summary.notes))
        self.assertEqual(self._statuses(), ["skipped"])
        self._assert_clean()

    def test_expiry_parks_needs_human_and_closes(self):
        alerts = []
        res = self._run(self._hand(wait_minutes=1, alerts=alerts))
        self.assertEqual((res.status, res.reason), ("needs_human", "login"))
        self.assertTrue(any("hand-off expired" in n for n in res.summary.notes))
        self.assertEqual(self._statuses(), ["expired"])
        self.assertEqual(len(alerts), 1)
        self._assert_clean()

    def test_ctrl_c_leaves_no_orphans(self):
        def sleep(s):
            raise KeyboardInterrupt
        with self.assertRaises(KeyboardInterrupt):
            self._run(self._hand(sleep))
        self._assert_clean()
        self.assertEqual(self._statuses(), ["skipped"])

    def test_check_failure_inside_page_still_closes(self):
        with mock.patch.object(browser, "_handoff_cleared", side_effect=RuntimeError("boom")):
            res = self._run(self._hand(wait_minutes=1))
        self.assertEqual(res.status, "needs_human")
        self._assert_clean()


class SettingsAndCliTests(unittest.TestCase):
    def test_default_off(self):
        from job_applier.config import HandoffSettings
        s = HandoffSettings()
        self.assertEqual((s.enabled, s.wait_minutes), (False, 30))

    def test_cli_returns_none_when_disabled(self):
        from job_applier import cli
        ctx = SimpleNamespace(settings=SimpleNamespace(handoff=SimpleNamespace(enabled=False, wait_minutes=30)))
        self.assertIsNone(cli._handoff_for(ctx, "acme:1", "Acme"))


if __name__ == "__main__":
    unittest.main()
