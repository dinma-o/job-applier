"""iPhone alerts via Reminders: fake runner only, never the real osascript."""

from __future__ import annotations

import contextlib
import io
import stat
import subprocess
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from job_applier import cli, notify
from job_applier.config import NotifySettings, Settings
from job_applier.db import Database
from job_applier.models import Company, Job, QueueReason, QueueStatus

NOON = datetime(2026, 1, 5, 12, 0, tzinfo=timezone.utc)


class FakeRunner:
    def __init__(self, returncode=0, stderr="", exc=None):
        self.calls, self.returncode, self.stderr, self.exc = [], returncode, stderr, exc

    def __call__(self, cmd, **kw):
        self.calls.append((cmd, kw))
        if self.exc:
            raise self.exc
        return subprocess.CompletedProcess(cmd, self.returncode, "", self.stderr)


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.db = Database(":memory:")
        self.addCleanup(self.db.close)
        self.settings = Settings(root=self.tmp, notify=NotifySettings(iphone="reminders", quiet_hours=""))
        self.db.upsert_company(Company(company_id="acme", name="Acme"))
        self.n = 0

    def queue(self, status, reason="", detail="", title="Backend Engineer", source="workday"):
        self.n += 1
        job = Job(job_id=f"acme:{source}:{self.n}", company_id="acme", source=source, source_job_id=str(self.n),
                  title=title, url="https://example.invalid/secret?token=1")
        self.db.upsert_seen_jobs([job])
        self.db.set_queue(job.job_id, status, reason=reason, detail=detail)
        return job.job_id


class TestScript(Base):
    HOSTILE = ['Acme "quoted" \\ back', 'x"; do shell script "touch /tmp/pwn', "line1\nline2\r\n", "tab\there\x00nul"]

    def test_values_never_in_script_text(self):
        for h in self.HOSTILE:
            r = FakeRunner()
            res = notify.reminders(h, h, list_name=h, runner=r)
            self.assertTrue(res.ok)
            cmd = r.calls[0][0]
            script = [cmd[i + 1] for i, x in enumerate(cmd) if x == "-e"]
            self.assertEqual(script, notify.SCRIPT_LINES)
            self.assertNotIn("do shell script", "\n".join(script))
            self.assertEqual(len(cmd), 1 + 2 * len(script) + 3)
            self.assertNotIn("\x00", cmd[-1])
            if "shell" in h:
                self.assertIn("do shell script", cmd[-2])  # passed through as inert data

    def test_timeout_passed(self):
        r = FakeRunner()
        notify.reminders("t", "b", list_name="L", runner=r)
        self.assertEqual(r.calls[0][1]["timeout"], 10)

    def test_failures_never_raise(self):
        self.assertEqual(notify.reminders("t", "b", list_name="L",
                         runner=FakeRunner(exc=subprocess.TimeoutExpired("osascript", 10))).status, "timeout")
        self.assertEqual(notify.reminders("t", "b", list_name="L",
                         runner=FakeRunner(returncode=1, stderr="execution error: Not authorized (-1743)")).status, "denied")
        self.assertEqual(notify.reminders("t", "b", list_name="L", runner=FakeRunner(returncode=1, stderr="boom")).status, "error")
        self.assertEqual(notify.reminders("t", "b", list_name="L", runner=FakeRunner(exc=FileNotFoundError())).status, "error")
        self.assertEqual(notify.reminders("t", "b", list_name="L", runner=FakeRunner(exc=RuntimeError("x"))).status, "error")


class TestSummary(Base):
    def test_order_and_title(self):
        self.queue(QueueStatus.READY_TO_REVIEW)
        self.queue(QueueStatus.NEEDS_HUMAN, QueueReason.NEEDS_INPUT, "3 required fields")
        self.queue(QueueStatus.NEEDS_HUMAN, QueueReason.CAPTCHA)
        self.queue(QueueStatus.NEEDS_HUMAN, QueueReason.LOGIN)
        self.queue(QueueStatus.NEEDS_HUMAN, QueueReason.NO_FORM)
        self.queue(QueueStatus.READY_TO_REVIEW)
        self.queue(QueueStatus.FAILED, QueueReason.CLOSED)
        new, title, body = notify.pending_summary(self.db, self.settings)
        self.assertEqual(title, "Job applier: 4 need you now, 2 ready to review")
        lines = body.splitlines()
        self.assertEqual(lines[0], "Sign in: Acme (workday)")
        self.assertEqual(lines[1], "Captcha: Acme")
        self.assertEqual(lines[2], "Your answers needed: Acme (3 fields)")
        self.assertEqual(lines[3], "Form not found: Acme")
        self.assertEqual(lines[4], "Ready to review: Acme - Backend Engineer")
        self.assertEqual(len(lines), 6)

    def test_max_lines_plus_more(self):
        for _ in range(15):
            self.queue(QueueStatus.READY_TO_REVIEW)
        _, title, body = notify.pending_summary(self.db, self.settings)
        lines = body.splitlines()
        self.assertEqual(len(lines), 13)
        self.assertEqual(lines[-1], "+3 more")
        self.assertEqual(title, "Job applier: 15 ready to review")

    def test_no_urls_or_emails(self):
        self.queue(QueueStatus.NEEDS_HUMAN, QueueReason.LOGIN,
                   title="Dev see https://example.invalid/x mail me@example.invalid")
        self.queue(QueueStatus.READY_TO_REVIEW, title="Dev www.example.invalid/q a@b.invalid")
        _, title, body = notify.pending_summary(self.db, self.settings)
        for bad in ("http", "@", "www.", "token"):
            self.assertNotIn(bad, title + body)

    def test_include_company_false(self):
        self.queue(QueueStatus.NEEDS_HUMAN, QueueReason.CAPTCHA)
        self.settings.notify.include_company = False
        _, _, body = notify.pending_summary(self.db, self.settings)
        self.assertNotIn("Acme", body)
        self.assertEqual(body, "Captcha")


class TestAlert(Base):
    def send(self, r, now=NOON):
        return notify.alert_pending(self.db, self.settings, runner=r, now=now)

    def test_off_by_default(self):
        self.assertEqual(NotifySettings().iphone, "off")
        self.settings.notify.iphone = "off"
        self.queue(QueueStatus.NEEDS_HUMAN, QueueReason.LOGIN)
        r = FakeRunner()
        self.assertIsNone(self.send(r))
        self.assertEqual(r.calls, [])

    def test_nothing_new_sends_nothing(self):
        r = FakeRunner()
        self.assertIsNone(self.send(r))
        self.assertEqual(r.calls, [])

    def test_dedup_window_and_reason_change(self):
        jid = self.queue(QueueStatus.NEEDS_HUMAN, QueueReason.LOGIN)
        r = FakeRunner()
        self.assertTrue(self.send(r).ok)
        self.assertEqual(len(r.calls), 1)
        # same item 2h later (past min interval): not re-alerted
        self.assertIsNone(self.send(r, NOON + timedelta(hours=2)))
        self.assertEqual(len(r.calls), 1)
        # reason changed: alerted again
        self.db.set_queue(jid, QueueStatus.NEEDS_HUMAN, reason=QueueReason.CAPTCHA)
        self.assertTrue(self.send(r, NOON + timedelta(hours=3)).ok)
        self.assertEqual(len(r.calls), 2)
        # after 24 h the original reason alerts again
        self.db.set_queue(jid, QueueStatus.NEEDS_HUMAN, reason=QueueReason.LOGIN)
        self.assertTrue(self.send(r, NOON + timedelta(hours=26)).ok)

    def test_only_new_items_listed(self):
        self.queue(QueueStatus.NEEDS_HUMAN, QueueReason.LOGIN)
        r = FakeRunner()
        self.send(r)
        self.queue(QueueStatus.READY_TO_REVIEW)
        self.send(r, NOON + timedelta(hours=1))
        cmd = r.calls[1][0]
        self.assertEqual(cmd[-3], "Job applier: 1 ready to review")
        self.assertNotIn("Sign in", cmd[-2])

    def test_min_interval(self):
        self.queue(QueueStatus.NEEDS_HUMAN, QueueReason.LOGIN)
        r = FakeRunner()
        self.send(r)
        self.queue(QueueStatus.NEEDS_HUMAN, QueueReason.CAPTCHA)
        self.assertIsNone(self.send(r, NOON + timedelta(minutes=10)))
        self.assertTrue(self.send(r, NOON + timedelta(minutes=31)).ok)

    def test_quiet_hours(self):
        self.assertTrue(notify.in_quiet_hours("22:00-07:00", datetime(2026, 1, 5, 23, 0)))
        self.assertTrue(notify.in_quiet_hours("22:00-07:00", datetime(2026, 1, 5, 6, 59)))
        self.assertFalse(notify.in_quiet_hours("22:00-07:00", datetime(2026, 1, 5, 7, 0)))
        self.assertFalse(notify.in_quiet_hours("22:00-07:00", datetime(2026, 1, 5, 12, 0)))
        self.assertFalse(notify.in_quiet_hours("", datetime(2026, 1, 5, 3, 0)))
        self.assertFalse(notify.in_quiet_hours("garbage", datetime(2026, 1, 5, 3, 0)))
        # skipped in quiet hours, item stays pending, next run alerts
        self.queue(QueueStatus.NEEDS_HUMAN, QueueReason.LOGIN)
        self.settings.notify.quiet_hours = "00:00-23:59"
        r = FakeRunner()
        self.assertIsNone(self.send(r))
        self.assertEqual(r.calls, [])
        self.settings.notify.quiet_hours = ""
        self.assertTrue(self.send(r).ok)

    def test_failed_send_not_recorded_and_never_raises(self):
        self.queue(QueueStatus.NEEDS_HUMAN, QueueReason.LOGIN)
        for r in (FakeRunner(exc=subprocess.TimeoutExpired("o", 10)), FakeRunner(returncode=1, stderr="-1743"),
                  FakeRunner(exc=OSError())):
            self.assertFalse(self.send(r).ok)
        self.assertTrue(self.send(FakeRunner()).ok)  # still pending

    def test_state_file_mode(self):
        self.queue(QueueStatus.NEEDS_HUMAN, QueueReason.LOGIN)
        self.send(FakeRunner())
        p = self.settings.data_dir / "notify_state.json"
        self.assertEqual(stat.S_IMODE(p.stat().st_mode), 0o600)
        self.send(FakeRunner(), NOON + timedelta(days=2))
        self.assertEqual(stat.S_IMODE(p.stat().st_mode), 0o600)

    def test_broken_db_never_raises(self):
        self.assertIsNone(notify.alert_pending(SimpleNamespace(list_queue=lambda *a: 1 / 0), self.settings,
                                               runner=FakeRunner()))


class TestHooks(Base):
    def ctx(self):
        return SimpleNamespace(db=self.db, settings=self.settings)

    def test_helper_calls_alert_and_swallows(self):
        with mock.patch.object(notify, "alert_pending", return_value=notify.Result("ok")) as m:
            with contextlib.redirect_stdout(io.StringIO()):
                cli._notify_iphone(self.ctx())
        m.assert_called_once()
        with mock.patch.object(notify, "alert_pending", side_effect=RuntimeError("x")):
            cli._notify_iphone(self.ctx())  # no raise

    def test_apply_all_and_daily_end_with_hook(self):
        for unattended in (True, False):
            with mock.patch.object(cli, "_drop_closed", side_effect=lambda c, s: s), \
                 mock.patch.object(cli, "_apply_one"), mock.patch.object(cli, "_notify_iphone") as hook, \
                 contextlib.redirect_stdout(io.StringIO()):
                ctx = SimpleNamespace(db=self.db, settings=self.settings, llm=lambda t: None)
                cli._apply_all(ctx, [SimpleNamespace(job=SimpleNamespace(job_id="x"))], unattended=unattended)
            hook.assert_called_once_with(ctx)
        with mock.patch.object(cli, "_run_fetch", return_value=SimpleNamespace(summary_lines=lambda: [], canary_warnings=[])), \
             mock.patch.object(cli, "_network_ok", return_value=True), \
             mock.patch.object(cli, "_run_liveness", return_value=SimpleNamespace(summary_lines=lambda: [])), \
             mock.patch.object(cli, "_run_score", return_value=SimpleNamespace(stopped_reason="")), \
             mock.patch.object(cli, "_print_score_report"), mock.patch.object(cli, "_run_sync"), \
             mock.patch.object(cli, "_run_digest"), mock.patch.object(cli, "_run_dashboard"), \
             mock.patch.object(cli, "_notify_iphone") as hook, contextlib.redirect_stdout(io.StringIO()):
            ctx = SimpleNamespace(db=self.db, settings=self.settings, args=SimpleNamespace(score_limit=None))
            cli.cmd_daily(ctx)
        hook.assert_called_once_with(ctx)


class TestNotifyTestCommand(Base):
    def run_cmd(self, **kw):
        out = io.StringIO()
        ctx = SimpleNamespace(db=self.db, settings=self.settings, args=SimpleNamespace(dry_run=kw.get("dry_run", False)))
        with contextlib.redirect_stdout(out):
            code = cli.cmd_notify_test(ctx)
        return code, out.getvalue()

    def test_dry_run_sends_nothing(self):
        self.queue(QueueStatus.NEEDS_HUMAN, QueueReason.LOGIN)
        with mock.patch.object(subprocess, "run") as run:
            code, out = self.run_cmd(dry_run=True)
        run.assert_not_called()
        self.assertEqual(code, 0)
        self.assertIn("tell application \"Reminders\"", out)
        self.assertIn("Sign in: Acme (workday)", out)

    def test_send_uses_runner_path(self):
        r = FakeRunner()
        with mock.patch.object(subprocess, "run", r):
            real = notify.reminders
            with mock.patch.object(notify, "reminders", lambda *a, **k: real(*a, runner=r, **k)):
                code, out = self.run_cmd()
        self.assertEqual(code, 0)
        self.assertIn("Terminal wants to control Reminders", out)
        self.assertEqual(r.calls[0][0][-3], "Job applier test: if you see this on your iPhone, alerts work")


if __name__ == "__main__":
    unittest.main()
