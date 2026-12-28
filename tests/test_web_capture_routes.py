"""UI reorg: Discover's Mark as applied (/api/roles/<ref>/applied) and + Add an application (/api/applications/add)."""

import unittest

from job_applier.web import board
from tests.webtest_util import WebBase


class CaptureRouteTests(WebBase):
    def setUp(self):
        super().setUp()
        self.token, self.csrf = self.pair()

    def test_mark_as_applied_records_once_and_needs_csrf(self):
        j = self.add_job()
        ref = board.job_ref(j.job_id)
        st, _, _ = self.request("POST", f"/api/roles/{ref}/applied", json_body={}, cookie=self.token)
        self.assertEqual(st, 403)  # no CSRF token
        st, out = self.api(f"/api/roles/{ref}/applied", {}, self.token, self.csrf)
        self.assertEqual((st, out["ok"]), (200, True))
        a = self.db.get_application(j.job_id)
        self.assertEqual(a.status.value, "applied")
        ev = self.db.conn.execute("SELECT source FROM application_events WHERE application_id=?", (j.job_id,)).fetchall()
        self.assertEqual([e[0] for e in ev], ["manual"])
        st, out = self.api(f"/api/roles/{ref}/applied", {}, self.token, self.csrf)
        self.assertIn("Already", out["message"])
        self.assertEqual(self.api("/api/roles/00000000/applied", {}, self.token, self.csrf)[0], 404)

    def test_mark_as_applied_refuses_a_pick_in_flight(self):
        j = self.add_job()
        self.db.select_job(j.job_id)
        self.db.set_selection(j.job_id, "filling", "")
        st, out = self.api(f"/api/roles/{board.job_ref(j.job_id)}/applied", {}, self.token, self.csrf)
        self.assertEqual((st, out["ok"]), (409, False))
        self.assertIsNone(self.db.get_application(j.job_id))

    def test_add_application_validates_and_saves(self):
        st, out = self.api("/api/applications/add", {"company": "", "title": "Dev"}, self.token, self.csrf)
        self.assertEqual(st, 400)
        st, out = self.api("/api/applications/add", {"company": "Globex", "title": "Dev", "url": "javascript:alert(1)"}, self.token, self.csrf)
        self.assertEqual(st, 400)
        st, out = self.api("/api/applications/add", {"company": "Globex", "title": "Dev", "date": "2026-12-01"}, self.token, self.csrf)
        self.assertEqual((st, out["ok"]), (200, True))
        rows = self.db.conn.execute("SELECT company, source, date_applied FROM applications").fetchall()
        self.assertEqual([tuple(r) for r in rows], [("Globex", "manual", "2026-12-01")])


if __name__ == "__main__":
    unittest.main()


class RolesMemoTests(unittest.TestCase):
    def test_memo_reuses_until_the_jobs_change(self):
        import tempfile
        from pathlib import Path
        from unittest import mock
        from job_applier import dashboard
        from job_applier.db import Database
        from job_applier.models import Company, Criteria, Job, Stage
        from job_applier.web import board
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        db = Database(Path(d.name) / "jobs.db")
        self.addCleanup(db.close)
        db.upsert_company(Company(company_id="acme", name="Acme"))
        j = Job(Job.make_id("acme", "greenhouse", "1"), "acme", "greenhouse", "1", "Software Engineer", location="Toronto, ON",
                description_text="x", url="https://example.com/1")
        db.upsert_seen_jobs([j])
        db.conn.execute("UPDATE jobs SET stage=? WHERE job_id=?", (Stage.PASSED_FILTER.value, j.job_id))
        db.conn.commit()
        board._ROLES_MEMO.clear()
        crit = Criteria(title_include=["engineer"])
        real = dashboard.counted_roles
        with mock.patch.object(dashboard, "counted_roles", side_effect=real) as spy:
            board.board_rows(db, crit)
            board.board_rows(db, crit)
            self.assertEqual(spy.call_count, 1)  # unchanged data: reused
            db.hide_job(j.job_id, "test")
            board.board_rows(db, crit)
            self.assertEqual(spy.call_count, 2)  # a hide changes the fingerprint
            rows, _ = board.board_rows(db, crit)
            rows.clear()  # callers may mutate what they get; the memo keeps its own copy
            self.assertEqual(spy.call_count, 2)
