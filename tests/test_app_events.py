"""application_events, the P0b schema, backfill, manual capture and WebSettings.weekly_target."""

from __future__ import annotations

import sqlite3
import tempfile
import unittest
from pathlib import Path

from job_applier import app_events
from job_applier.config import WebSettings, load_settings
from job_applier.db import Database
from job_applier.mailtrack import sync
from job_applier.models import AppStatus, Application, Company, Job
from job_applier.web import outcomes

OLD_DDL = """
CREATE TABLE applications (application_id TEXT PRIMARY KEY, job_id TEXT NOT NULL, company TEXT NOT NULL,
  role TEXT NOT NULL, url TEXT NOT NULL DEFAULT '', date_applied TEXT NOT NULL DEFAULT '',
  resume_version TEXT NOT NULL DEFAULT '', packet_path TEXT NOT NULL DEFAULT '', status TEXT NOT NULL DEFAULT 'applied',
  referral TEXT NOT NULL DEFAULT '', contact TEXT NOT NULL DEFAULT '', next_action TEXT NOT NULL DEFAULT '',
  next_action_date TEXT NOT NULL DEFAULT '', notes TEXT NOT NULL DEFAULT '');
INSERT INTO applications(application_id, job_id, company, role, date_applied, status)
  VALUES('a1','a1','Acme','Dev','2026-12-01','interview'), ('a2','a2','Initech','QA','2026-12-02','rejected'),
        ('a3','a3','Hooli','Draft','2026-12-03','draft');
"""


def cols(db, table):
    return {r["name"] for r in db.conn.execute(f"PRAGMA table_info({table})")}


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "jobs.db"

    def app(self, db, app_id="x1", status=AppStatus.APPLIED, day="2026-12-01"):
        db.upsert_application(Application(application_id=app_id, job_id=app_id, company="Acme", role="Dev",
                                          status=status, date_applied=day))


class SchemaTests(Base):
    def test_new_tables_and_columns_and_idempotent(self):
        for _ in range(2):
            db = Database(self.path)
            db.close()
        db = Database(self.path)
        for t in ("application_events", "calendar_events", "skills", "skill_aliases", "job_skills", "profile_skills"):
            self.assertTrue(cols(db, t), t)
        self.assertGreaterEqual(cols(db, "applications"), {"closed_at", "last_event_at", "outcome", "source"})
        idx = {r["name"] for r in db.conn.execute("SELECT name FROM sqlite_master WHERE type='index'")}
        self.assertLessEqual({"application_events_app", "job_skills_skill"}, idx)

    def test_old_db_gets_columns_and_mail_events_columns(self):
        con = sqlite3.connect(self.path)
        con.executescript(OLD_DDL)
        con.close()
        db = Database(self.path)  # no mail_events yet: must not fail
        self.assertIn("source", cols(db, "applications"))
        self.assertEqual(cols(db, "mail_events"), set())
        sync.ensure_tables(db.conn)
        sync.ensure_tables(db.conn)
        self.assertGreaterEqual(cols(db, "mail_events"), {"application_id", "needs_review", "applied_at", "subtype"})
        db.close()
        db = Database(self.path)  # mail_events now exists with old+new columns: reopen is fine
        self.assertIn("subtype", cols(db, "mail_events"))

    def test_mail_events_old_table_is_altered_on_open(self):
        con = sqlite3.connect(self.path)
        con.executescript(OLD_DDL + "CREATE TABLE mail_events (message_id TEXT PRIMARY KEY, type TEXT NOT NULL);")
        con.close()
        db = Database(self.path)
        self.assertGreaterEqual(cols(db, "mail_events"), {"application_id", "needs_review", "applied_at", "subtype"})


class BackfillTests(Base):
    def test_backfill_seeds_once_and_skips_drafts(self):
        con = sqlite3.connect(self.path)
        con.executescript(OLD_DDL)
        con.close()
        db = Database(self.path)
        ev = app_events.list_events(db, "a1")
        self.assertEqual([(e["to_status"], e["source"], e["at"]) for e in ev], [("interview", "auto", "2026-12-01")])
        self.assertEqual(app_events.list_events(db, "a3"), [])
        row = db.conn.execute("SELECT closed_at, last_event_at FROM applications WHERE application_id='a2'").fetchone()
        self.assertEqual((row["closed_at"], row["last_event_at"]), ("2026-12-02", "2026-12-02"))
        db.close()
        db = Database(self.path)
        self.assertEqual(len(app_events.list_events(db, "a1")), 1)
        self.assertEqual(app_events.backfill(db), 0)


class EventTests(Base):
    def test_record_event_updates_application(self):
        db = Database(self.path)
        self.app(db)
        app_events.record_event(db, "x1", "rejected", from_status="applied", source="mail", mail_message_id="m1")
        r = db.conn.execute("SELECT closed_at, last_event_at FROM applications WHERE application_id='x1'").fetchone()
        self.assertTrue(r["closed_at"] and r["last_event_at"])
        e = app_events.list_events(db, "x1")[-1]
        self.assertEqual((e["source"], e["mail_message_id"], e["undone"]), ("mail", "m1", 0))
        app_events.record_event(db, "x1", "interview", source="web")
        self.assertIsNone(db.conn.execute("SELECT closed_at FROM applications").fetchone()[0])

    def test_stage_post_and_cli_path_write_events(self):
        db = Database(self.path)
        self.app(db)  # backfill has already run on open, so seed its event by hand
        app_events.record_event(db, "x1", "applied", source="auto")
        ref = outcomes.app_ref("x1")
        st, out = outcomes.handle_stage_post(db, ref, {"stage": "Interview"})
        self.assertEqual(st, 200)
        e = app_events.list_events(db, "x1")[-1]
        self.assertEqual((e["from_status"], e["to_status"], e["source"]), ("applied", "interview", "web"))
        # same stage again: no new event
        n = len(app_events.list_events(db, "x1"))
        outcomes.handle_stage_post(db, ref, {"stage": "Interview"})
        self.assertEqual(len(app_events.list_events(db, "x1")), n)
        # a bad stage changes nothing
        self.assertEqual(outcomes.handle_stage_post(db, ref, {"stage": "Nonsense"})[0], 400)
        self.assertEqual(len(app_events.list_events(db, "x1")), n)
        outcomes.update_stage(db, ref, "Rejected", source="cli")
        e = app_events.list_events(db, "x1")[-1]
        self.assertEqual((e["to_status"], e["source"]), ("rejected", "cli"))
        self.assertTrue(db.conn.execute("SELECT closed_at FROM applications").fetchone()[0])

    def test_mark_applied_writes_one_event(self):
        from job_applier import tracker
        db = Database(self.path)
        db.upsert_company(Company(company_id="acme", name="Acme", careers_url="https://example.com"))
        job = Job(Job.make_id("acme", "greenhouse", "1"), "acme", "greenhouse", "1", "Dev", url="https://example.com/1")
        db.upsert_seen_jobs([job])
        tracker.mark_applied(db, job.job_id, source="cli")
        tracker.mark_applied(db, job.job_id)  # a second call adds no event
        ev = app_events.list_events(db, job.job_id)
        self.assertEqual([(e["to_status"], e["source"]) for e in ev], [("applied", "cli")])


class ManualTests(Base):
    def test_add_manual_application(self):
        db = Database(self.path)
        a = app_events.add_manual_application(db, " Globex ", "Engineer", url="https://example.com/j", date_applied="2026-12-05")
        r = db.conn.execute("SELECT * FROM applications WHERE application_id=?", (a.application_id,)).fetchone()
        self.assertEqual((r["source"], r["company"], r["date_applied"], r["status"]), ("manual", "Globex", "2026-12-05", "applied"))
        ev = app_events.list_events(db, a.application_id)
        self.assertEqual([(e["source"], e["to_status"], e["at"]) for e in ev], [("manual", "applied", "2026-12-05")])
        self.assertEqual(len(outcomes.list_applications(db)), 1)
        b = app_events.add_manual_application(db, "Globex", "Engineer", status="rejected")
        self.assertNotEqual(a.application_id, b.application_id)
        self.assertTrue(db.conn.execute("SELECT closed_at FROM applications WHERE application_id=?", (b.application_id,)).fetchone()[0])
        db.close()
        self.assertEqual(Database(self.path).conn.execute("SELECT source FROM applications WHERE application_id=?", (a.application_id,)).fetchone()[0], "manual")

    def test_bad_input(self):
        db = Database(self.path)
        for kw in ({"company": ""}, {"date_applied": "12/05"}, {"status": "nonsense"}, {"status": "draft"}):
            args = {"company": "A", "title": "T", **kw}
            with self.assertRaises(ValueError):
                app_events.add_manual_application(db, **args)


class WeeklyTargetTests(unittest.TestCase):
    def test_default_and_override(self):
        self.assertEqual(WebSettings().weekly_target, 5)
        with tempfile.TemporaryDirectory() as d:
            (Path(d) / "config").mkdir()
            (Path(d) / "config" / "settings.toml").write_text("[web]\nweekly_target = 9\n", encoding="utf-8")
            self.assertEqual(load_settings(Path(d)).web.weekly_target, 9)


if __name__ == "__main__":
    unittest.main()
