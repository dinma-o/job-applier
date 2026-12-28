"""P4: mail events link to applications, only 'applied' acts alone, the rest wait for the owner. Fixture feed, fake names."""
import json
import tempfile
import unittest
from datetime import date, datetime, timezone
from pathlib import Path

from job_applier.db import Database
from job_applier.mailtrack import apply, sync
from job_applier.models import Application, AppStatus

FEED = json.loads((Path(__file__).parent / "fixtures" / "mailtrack" / "feed.json").read_text())
NOW = datetime(2027, 3, 4, 9, tzinfo=timezone.utc)
ENV = {"MAILTRACK_URL": "https://script.example.com/x", "MAILTRACK_TOKEN": "tok-secret"}


class Resp:
    status = 200

    def __init__(self, b):
        self.b = b

    def read(self, n=-1):
        return self.b


class Opener:
    def __init__(self, data):
        self.data = data

    def open(self, req, timeout=None):
        return Resp(json.dumps(self.data).encode())


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db = Database(Path(self.tmp.name) / "jobs.db")
        self.addCleanup(self.db.close)
        for aid, co, role, st in (("z1", "Zephyr Works", "Backend Engineer", AppStatus.DRAFT),
                                  ("q1", "Quillon Labs", "Data Engineer", AppStatus.APPLIED),
                                  ("b1", "Brindle Co", "Web Developer", AppStatus.APPLIED)):
            self.db.upsert_application(Application(application_id=aid, job_id=aid, company=co, role=role, status=st,
                                                   date_applied="2027-02-20"))

    def sync(self, data=None):
        return apply.run_sync(self.db, ENV, Opener(data or FEED), NOW)

    def status(self, aid):
        return self.db.get_application(aid).status.value

    def decision(self, mid):
        return self.db.conn.execute("SELECT decision FROM mail_events WHERE message_id=?", (mid,)).fetchone()[0]


class ApplyTests(Base):
    def test_applied_mail_auto_confirms_and_undo_reverts(self):
        r = self.sync()
        self.assertTrue(r["ok"])
        self.assertEqual(self.decision("a1"), "auto")
        self.assertEqual(self.status("z1"), "applied")
        self.assertEqual(apply.confirmation(self.db, "z1", ENV), "confirmed")
        ev = self.db.conn.execute("SELECT source,note,mail_message_id FROM application_events WHERE mail_message_id='a1'").fetchone()
        self.assertEqual(tuple(ev), ("mail", "confirmed by email", "a1"))
        self.assertTrue(apply.undo(self.db, "a1")["ok"])
        self.assertEqual(self.status("z1"), "draft")
        self.assertIsNone(apply.confirmation(self.db, "z1", ENV, date(2027, 2, 21)))

    def test_suggestions_never_move_until_confirmed(self):
        self.sync()
        self.assertEqual(self.status("q1"), "applied")
        self.assertEqual(self.decision("a2"), "pending")
        rows = apply.email_rows(self.db)
        self.assertEqual({r["message_id"] for r in rows}, {"a2", "a3", "a4"})
        self.assertTrue(apply.confirm(self.db, "a2")["ok"])
        self.assertEqual(self.status("q1"), "interview")
        self.assertTrue(apply.confirm(self.db, "a3")["ok"])
        self.assertEqual(self.status("b1"), "assessment")
        self.assertEqual(self.db.conn.execute("SELECT kind,approx FROM calendar_events").fetchone()[0], "assessment")
        self.assertFalse(apply.confirm(self.db, "a3")["ok"])  # not twice
        self.assertTrue(apply.undo(self.db, "a2")["ok"])
        self.assertEqual(self.status("q1"), "applied")

    def test_dismiss_and_undo_dismiss(self):
        self.sync()
        self.assertTrue(apply.dismiss(self.db, "a2")["ok"])
        self.assertEqual(self.status("q1"), "applied")
        self.assertNotIn("a2", {r["message_id"] for r in apply.email_rows(self.db)})
        apply.undo(self.db, "a2")
        self.assertIn("a2", {r["message_id"] for r in apply.email_rows(self.db)})

    def test_no_downgrade(self):
        self.db.conn.execute("UPDATE applications SET status='interview' WHERE application_id='b1'")
        self.db.conn.commit()
        self.sync()
        self.assertEqual(self.decision("a3"), "skipped")  # assessment after interview
        self.assertNotIn("a3", {r["message_id"] for r in apply.email_rows(self.db)})

    def test_rejection_closes_only_on_confirm(self):
        self.sync()
        self.assertEqual(self.decision("a4"), "pending")
        apply.confirm(self.db, "a4")
        self.assertEqual(self.status("z1"), "rejected")

    def test_idempotent_rerun(self):
        self.sync()
        n = self.db.conn.execute("SELECT COUNT(*) FROM application_events").fetchone()[0]
        r = self.sync()
        self.assertEqual((r["new"], r["auto"], r["pending"]), (0, 0, 0))
        self.assertEqual(self.db.conn.execute("SELECT COUNT(*) FROM application_events").fetchone()[0], n)

    def test_unmatched_is_listed_not_moved(self):
        self.sync()
        self.assertEqual(self.decision("a5"), "")
        self.assertEqual(apply.inbox_summary(self.db, ENV)["unmatched"], 1)
        self.assertEqual(apply.email_status(None, self.db, ENV, NOW)["unmatched"], 1)

    def test_heartbeat_and_status(self):
        self.sync()
        st = apply.email_status(None, self.db, ENV, NOW)
        self.assertTrue(st["configured"])
        self.assertEqual((st["status"], st["items"]), ("ok", 5))
        self.assertIn("hours ago", st["heartbeat_age"])

    def test_failure_is_recorded_without_secrets(self):
        r = apply.run_sync(self.db, ENV, Opener({"version": 9}), NOW)
        self.assertFalse(r["ok"])
        self.assertEqual(apply.email_status(None, self.db, ENV, NOW)["status"], "schema_mismatch")
        self.assertNotIn("tok-secret", json.dumps(apply.email_status(None, self.db, ENV, NOW)))

    def test_not_configured(self):
        self.assertIsNone(apply.inbox_summary(self.db, {}))
        st = apply.email_status(None, self.db, {})
        self.assertFalse(st["configured"])
        self.assertTrue(st["steps"])
        self.assertIsNone(apply.confirmation(self.db, "q1", {}))

    def test_none_after_two_days_only_when_configured(self):
        self.assertEqual(apply.confirmation(self.db, "q1", ENV, date(2027, 3, 1)), "none_after_2d")
        self.assertIsNone(apply.confirmation(self.db, "q1", ENV, date(2027, 2, 21)))

    def test_annotate_sets_sent_flags(self):
        self.sync()
        rows = [{"id": a, "key": "applied"} for a in ("z1", "q1", "b1")]
        apply.annotate(self.db, rows, ENV, date(2027, 3, 4))
        by = {r["id"]: r for r in rows}
        self.assertTrue(by["z1"]["confirmed_by_email"])
        self.assertFalse(by["z1"]["no_confirmation"])
        self.assertTrue(by["q1"]["no_confirmation"])
        self.assertEqual(by["q1"]["email_suggestion"], "interview invite")
        self.assertEqual(by["q1"]["email_message_id"], "a2")
        off = [{"id": "q1", "key": "applied"}]
        apply.annotate(self.db, off, {})
        self.assertEqual((off[0]["email_configured"], off[0]["no_confirmation"]), (False, False))

    def test_apply_never_imports_mailtrack(self):
        for f in (Path(__file__).parents[1] / "src" / "job_applier" / "apply").glob("*.py"):
            self.assertNotIn("mailtrack", f.read_text(), f.name)


if __name__ == "__main__":
    unittest.main()
