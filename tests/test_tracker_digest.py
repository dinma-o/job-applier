"""Tests for the tracker and the digest (no network, SMTP never reached)."""

from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from job_applier import digest, tracker
from job_applier.config import EmailSettings, PathSettings, Settings
from job_applier.db import Database
from job_applier.models import AppStatus, Company, Stage, Tier
from job_applier.scoring.scorer import score_job
from job_applier.models import Criteria, ReqStatus
from tests.test_scoring import StubLLM, assess, load_profile, make_job, req


class TrackerTests(unittest.TestCase):
    def setUp(self):
        self.db = Database(":memory:")
        self.addCleanup(self.db.close)
        self.addCleanup(self.db.close)
        self.db.upsert_company(Company(company_id="acme", name="Acme"))
        self.job = make_job()
        self.db.upsert_seen_jobs([self.job])
        self.jid = self.job.job_id

    def test_mark_applied_creates(self):
        app = tracker.mark_applied(self.db, self.jid, date="2026-03-01", resume_version="v1", notes="n")
        self.assertEqual(app.application_id, self.jid)
        self.assertEqual(app.company, "Acme")
        self.assertEqual(app.role, "Software Engineer")
        self.assertEqual(app.status, AppStatus.APPLIED)
        self.assertEqual(app.next_action, "Follow up")
        self.assertEqual(app.next_action_date, "2026-03-08")
        self.assertEqual(self.db.get_job(self.jid).stage, Stage.APPLIED)
        self.assertEqual(len(self.db.list_applications()), 1)

    def test_followup_days_and_month_rollover(self):
        app = tracker.mark_applied(self.db, self.jid, date="2026-01-28", followup_days=5)
        self.assertEqual(app.next_action_date, "2026-02-02")

    def test_mark_applied_twice_updates(self):
        tracker.mark_applied(self.db, self.jid, date="2026-03-01", notes="first")
        app = tracker.mark_applied(self.db, self.jid, date="2026-03-05", notes="second")
        self.assertEqual(len(self.db.list_applications()), 1)
        self.assertEqual(app.date_applied, "2026-03-05")
        self.assertEqual(app.notes, "second")
        self.assertEqual(app.next_action_date, "2026-03-12")

    def test_mark_applied_unknown_job_and_bad_date(self):
        with self.assertRaises(ValueError):
            tracker.mark_applied(self.db, "nope")
        with self.assertRaises(ValueError):
            tracker.mark_applied(self.db, self.jid, date="03/01/2026")

    def test_due_followups(self):
        tracker.mark_applied(self.db, self.jid, date="2026-03-01")
        self.assertEqual(tracker.due_followups(self.db, "2026-03-07"), [])
        self.assertEqual([a.job_id for a in tracker.due_followups(self.db, "2026-03-08")], [self.jid])
        tracker.update_status(self.db, self.jid, AppStatus.REJECTED)
        self.assertEqual(tracker.due_followups(self.db, "2026-12-31"), [])

    def test_update_status(self):
        tracker.mark_applied(self.db, self.jid, date="2026-03-01")
        app = tracker.update_status(self.db, self.jid, AppStatus.INTERVIEW, next_action="Prep", next_action_date="2026-03-20")
        self.assertEqual(app.status, AppStatus.INTERVIEW)
        self.assertEqual(self.db.get_application(self.jid).next_action, "Prep")
        self.assertEqual(self.db.get_application(self.jid).notes, "")
        with self.assertRaises(ValueError):
            tracker.update_status(self.db, "nope", AppStatus.OFFER)

    def test_shortlist_skip_guards(self):
        self.assertEqual(tracker.shortlist(self.db, self.jid).stage, Stage.SHORTLISTED)
        self.assertEqual(tracker.skip(self.db, self.jid).stage, Stage.SKIPPED)
        with self.assertRaises(ValueError):
            tracker.shortlist(self.db, "nope")
        tracker.mark_applied(self.db, self.jid)
        with self.assertRaises(ValueError):
            tracker.skip(self.db, self.jid)
        with self.assertRaises(ValueError):
            tracker.shortlist(self.db, self.jid)
        self.assertEqual(self.db.get_job(self.jid).stage, Stage.APPLIED)


class DigestTests(unittest.TestCase):
    def setUp(self):
        self.db = Database(":memory:")
        self.addCleanup(self.db.close)
        self.addCleanup(self.db.close)
        self.db.upsert_company(Company(company_id="acme", name="Acme"))
        self.profile = load_profile()
        self.since = "2026-03-01T00:00:00+00:00"

    def add_scored(self, n, answer, now="2026-03-02T00:00:00+00:00", title=None):
        job = make_job(job_id=f"acme:greenhouse:{n}", title=title or f"Job {n}")
        self.db.upsert_seen_jobs([job], now=now)
        self.db.set_stage(job.job_id, Stage.PASSED_FILTER)
        llm = StubLLM({"score": answer})
        self.db.save_score(score_job(llm, job, None, self.profile, Criteria(), max_input_chars=1000))
        return job.job_id

    def test_sections_and_grouping(self):
        fit = assess(req("C#"), req("Docker"))
        stretch = assess(req("C#"), req("Kubernetes ops", status=ReqStatus.GAP), req("Terraform", status=ReqStatus.GAP))
        stretch.requirements[1].status = ReqStatus.GAP
        self.add_scored(1, assess(req("C#"), req("Kubernetes ops", status=ReqStatus.GAP)), title="Stretch Job")
        self.add_scored(2, fit, title="Fit Job")
        self.add_scored(3, fit, now="2026-01-01T00:00:00+00:00", title="Old Job")
        waiting = make_job(job_id="acme:greenhouse:9", title="Waiting")
        self.db.upsert_seen_jobs([waiting], now="2026-03-02T00:00:00+00:00")
        self.db.set_stage(waiting.job_id, Stage.PASSED_FILTER)
        out = make_job(job_id="acme:greenhouse:10", title="Filtered")
        self.db.upsert_seen_jobs([out], now="2026-03-02T00:00:00+00:00")
        self.db.set_stage(out.job_id, Stage.FILTERED_OUT, filter_reason="title")
        self.db.record_fetch_run("acme", started_at="2026-03-02T01:00:00", ok=False, error="HTTP 500")

        text = digest.build_digest(
            self.db, since=self.since, today="2026-03-03",
            extra_sections=[("Canary warnings", ["acme board dropped to 0 jobs"]), ("Empty extra", [])],
        )
        self.assertIn("# Job digest 2026-03-03", text)
        self.assertLess(text.index("### Fit"), text.index("Fit Job"))
        self.assertLess(text.index("Fit Job"), text.index("### Stretch"))
        self.assertLess(text.index("### Stretch"), text.index("Stretch Job"))
        self.assertNotIn("Old Job", text)
        self.assertIn("Kubernetes ops", text)  # top gap shown
        self.assertIn("Waiting for scoring: 1", text)
        self.assertIn("Newly filtered out: 1", text)
        self.assertIn("HTTP 500", text)
        self.assertIn("## Canary warnings", text)
        self.assertIn("acme board dropped to 0 jobs", text)
        self.assertIn("## Follow-ups due\n\nNone", text)
        self.assertIn("## Empty extra\n\nNone", text)

    def test_empty_digest_says_none(self):
        text = digest.build_digest(self.db, since=self.since, today="2026-03-03")
        self.assertIn("## Top matches\n\nNone", text)
        self.assertIn("## Fetch problems\n\nNone", text)

    def test_followups_listed(self):
        job = make_job()
        self.db.upsert_seen_jobs([job])
        tracker.mark_applied(self.db, job.job_id, date="2026-03-01")
        text = digest.build_digest(self.db, since=self.since, today="2026-03-09")
        self.assertIn("Acme - Software Engineer - Follow up (due 2026-03-08)", text)


class OutputTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def settings(self, **email):
        return Settings(root=Path(self.tmp.name), paths=PathSettings(digests_dir="digests"),
                        email=EmailSettings(**email))

    def test_write_digest_path(self):
        s = self.settings()
        p = digest.write_digest("hello", s, "2026-03-03")
        self.assertEqual(p, (Path(self.tmp.name) / "digests" / "digest-2026-03-03.md").resolve())
        self.assertEqual(p.read_text(), "hello")

    def test_write_digest_cannot_escape(self):
        p = digest.write_digest("x", self.settings(), "../../evil")
        self.assertTrue(p.is_relative_to((Path(self.tmp.name) / "digests").resolve()))

    def test_email_disabled(self):
        with mock.patch("smtplib.SMTP_SSL") as smtp:
            self.assertFalse(digest.send_digest_email(self.settings(enabled=False), "t", "d"))
            smtp.assert_not_called()

    def test_email_missing_creds(self):
        env = {k: v for k, v in os.environ.items() if not k.startswith("DIGEST_")}
        with mock.patch.dict(os.environ, env, clear=True), mock.patch("smtplib.SMTP_SSL") as smtp:
            self.assertFalse(digest.send_digest_email(self.settings(enabled=True), "t", "d"))
            smtp.assert_not_called()

    def test_email_sent_and_password_not_logged(self):
        env = {"DIGEST_SMTP_USER": "me@example.com", "DIGEST_SMTP_PASSWORD": "s3cret-pw", "DIGEST_TO": "you@example.com"}
        with mock.patch.dict(os.environ, env), mock.patch("smtplib.SMTP_SSL") as smtp:
            with self.assertNoLogs("job_applier.digest", level="DEBUG"):
                ok = digest.send_digest_email(self.settings(enabled=True), "body", "2026-03-03")
        self.assertTrue(ok)
        conn = smtp.return_value.__enter__.return_value
        conn.login.assert_called_once_with("me@example.com", "s3cret-pw")
        msg = conn.send_message.call_args.args[0]
        self.assertEqual(msg["To"], "you@example.com")
        self.assertIn("body", msg.get_content())

    def test_email_failure_returns_false_without_secret_in_log(self):
        import smtplib
        env = {"DIGEST_SMTP_USER": "me@example.com", "DIGEST_SMTP_PASSWORD": "s3cret-pw", "DIGEST_TO": "you@example.com"}
        with mock.patch.dict(os.environ, env), mock.patch("smtplib.SMTP_SSL", side_effect=smtplib.SMTPException("bad s3cret-pw")):
            with self.assertLogs("job_applier.digest", level="WARNING") as cm:
                ok = digest.send_digest_email(self.settings(enabled=True), "body", "d")
        self.assertFalse(ok)
        self.assertNotIn("s3cret-pw", "\n".join(cm.output))


if __name__ == "__main__":
    unittest.main()
