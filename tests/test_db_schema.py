"""Round 0 schema: idempotent migration, new accessors, WAL and concurrent writers (A103)."""
from __future__ import annotations

import sqlite3
import tempfile
import threading
import unittest
from pathlib import Path

from job_applier.db import Database

ROOT = Path(__file__).resolve().parent.parent
REAL_DB = ROOT / "data" / "jobs.db"

NEW_TABLES = {"daily_runs", "hidden_jobs", "rescues", "meta", "lead_suggestions", "lead_dismissed"}
NEW_SUMMARY_COLS = {"trigger", "phase", "slept_seconds", "state"}

# The schema as it was before Round 0 (used when the real DB is not present)
OLD_SCHEMA_FIXTURE = """
CREATE TABLE fetch_run_summaries (id INTEGER PRIMARY KEY AUTOINCREMENT, started_at TEXT NOT NULL,
  finished_at TEXT NOT NULL, scope TEXT NOT NULL DEFAULT 'all', active INTEGER NOT NULL DEFAULT 0,
  attempted INTEGER NOT NULL DEFAULT 0, ok INTEGER NOT NULL DEFAULT 0, empty INTEGER NOT NULL DEFAULT 0,
  failed INTEGER NOT NULL DEFAULT 0, skipped_no_source INTEGER NOT NULL DEFAULT 0,
  deferred INTEGER NOT NULL DEFAULT 0, detail_json TEXT NOT NULL DEFAULT '{}');
CREATE TABLE enrich_attempts (job_id TEXT PRIMARY KEY, attempts INTEGER NOT NULL DEFAULT 0,
  last_attempt_at TEXT NOT NULL DEFAULT '');
"""


def _snapshot(path: Path) -> list[tuple]:
    c = sqlite3.connect(str(path))
    try:
        return sorted(c.execute("SELECT type, name, sql FROM sqlite_master WHERE name NOT LIKE 'sqlite_%'").fetchall(),
                      key=lambda r: (r[0], r[1]))
    finally:
        c.close()


def _cols(db: Database, table: str) -> set[str]:
    return {r["name"] for r in db.conn.execute(f"PRAGMA table_info({table})")}


class Base(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.dir = Path(self._tmp.name)
        self.db = Database(self.dir / "t.db")
        self.addCleanup(self.db.close)


class MigrationTests(unittest.TestCase):
    def _check_idempotent(self, path: Path):
        Database(path).close()
        first = _snapshot(path)
        db = Database(path)
        try:
            self.assertTrue(NEW_TABLES <= {r[1] for r in first if r[0] == "table"})
            self.assertTrue(NEW_SUMMARY_COLS <= _cols(db, "fetch_run_summaries"))
            self.assertTrue({"reason", "first_attempt_at"} <= _cols(db, "enrich_attempts"))
        finally:
            db.close()
        Database(path).close()
        self.assertEqual(first, _snapshot(path))

    def test_old_fixture_migrates_twice_without_row_changes(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "old.db"
            c = sqlite3.connect(str(path))
            c.executescript(OLD_SCHEMA_FIXTURE)
            c.execute("INSERT INTO fetch_run_summaries (started_at, finished_at) VALUES ('a', 'b')")
            c.execute("INSERT INTO enrich_attempts (job_id, attempts, last_attempt_at) VALUES ('j1', 2, 'x')")
            c.commit()
            c.close()
            self._check_idempotent(path)
            db = Database(path)
            try:
                r = db.conn.execute("SELECT * FROM fetch_run_summaries").fetchall()
                self.assertEqual(len(r), 1)
                self.assertEqual(r[0]["state"], "done")  # old rows count as finished
                self.assertEqual(db.enrich_attempts("j1"), 2)
                self.assertEqual(db.conn.execute("SELECT COUNT(*) FROM enrich_attempts").fetchone()[0], 1)
            finally:
                db.close()

    @unittest.skipUnless(REAL_DB.exists(), "real DB not present")
    def test_real_schema_copy_migrates_twice(self):
        # schema only, read-only: never the data, never writes to data/
        src = sqlite3.connect(f"file:{REAL_DB}?mode=ro", uri=True)
        try:
            ddl = [r[0] for r in src.execute(
                "SELECT sql FROM sqlite_master WHERE sql IS NOT NULL AND name NOT LIKE 'sqlite_%' "
                "AND type IN ('table', 'index')")]
        finally:
            src.close()
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "copy.db"
            c = sqlite3.connect(str(path))
            for s in ddl:
                c.execute(s)
            c.commit()
            self.assertEqual(c.execute("SELECT COUNT(*) FROM fetch_run_summaries").fetchone()[0], 0)
            c.close()
            self._check_idempotent(path)

    def test_memory_db_works(self):
        db = Database(":memory:")
        db.set_meta("a", "b")
        self.assertEqual(db.get_meta("a"), "b")
        db.close()


class PragmaTests(Base):
    def test_wal_and_busy_timeout_on_file_db(self):
        self.assertEqual(self.db.conn.execute("PRAGMA journal_mode").fetchone()[0].lower(), "wal")
        self.assertEqual(self.db.conn.execute("PRAGMA busy_timeout").fetchone()[0], 30000)

    def test_two_connections_write_concurrently(self):
        errors: list[Exception] = []

        def work(db: Database, tag: str):
            try:
                for i in range(150):
                    db.add_daily_run(trigger=tag, outcome="ran", pid=i)
                    db.set_meta(f"{tag}{i}", "v")
            except Exception as e:  # noqa: BLE001
                errors.append(e)

        def thread_main(tag: str):
            db = Database(self.dir / "t.db")
            try:
                work(db, tag)
            finally:
                db.close()

        ts = [threading.Thread(target=thread_main, args=(t,)) for t in ("a", "b")]
        for t in ts:
            t.start()
        for t in ts:
            t.join()
        self.assertEqual(errors, [])
        db = Database(self.dir / "t.db")
        self.addCleanup(db.close)
        self.assertEqual(len(db.recent_daily_runs(1000)), 300)

    def test_reader_not_blocked_by_open_writer(self):
        w = sqlite3.connect(str(self.dir / "t.db"))
        w.execute("BEGIN IMMEDIATE")
        w.execute("INSERT INTO meta (k, v) VALUES ('x', 'y')")
        try:
            self.assertEqual(self.db.get_meta("x", "none"), "none")  # WAL: reader sees committed state
        finally:
            w.rollback()
            w.close()


class AccessorTests(Base):
    def test_fetch_summary_lifecycle(self):
        rid = self.db.start_fetch_summary(started_at="2026-01-01T00:00:00+00:00", scope="all", trigger="launchd",
                                          phase=1, active=5)
        row = self.db.conn.execute("SELECT * FROM fetch_run_summaries WHERE id=?", (rid,)).fetchone()
        self.assertEqual((row["state"], row["finished_at"], row["trigger"], row["phase"]), ("running", "", "launchd", 1))
        self.db.add_slept_seconds(rid, 100)
        self.db.add_slept_seconds(rid, 20)
        self.assertEqual(self.db.conn.execute("SELECT slept_seconds FROM fetch_run_summaries").fetchone()[0], 120)
        self.db.finish_fetch_summary(rid, attempted=5, ok=4, failed=1, slept_seconds=120, detail={"x": 1})
        row = self.db.conn.execute("SELECT * FROM fetch_run_summaries WHERE id=?", (rid,)).fetchone()
        self.assertEqual((row["state"], row["ok"], row["slept_seconds"]), ("done", 4, 120))
        self.assertNotEqual(row["finished_at"], "")

    def test_abandon_running(self):
        a = self.db.start_fetch_summary(started_at="t", scope="all")
        b = self.db.start_fetch_summary(started_at="t", scope="all")
        self.assertEqual(self.db.abandon_running_summaries(except_id=b), 1)
        states = {r["id"]: r["state"] for r in self.db.conn.execute("SELECT id, state FROM fetch_run_summaries")}
        self.assertEqual(states, {a: "abandoned", b: "running"})

    def test_old_record_fetch_summary_still_done(self):
        rid = self.db.record_fetch_summary(started_at="t", scope="all", active=1, attempted=1, ok=1, empty=0,
                                           failed=0, skipped_no_source=0, deferred=0, detail={})
        self.assertEqual(self.db.last_fetch_summary()["state"], "done")
        self.assertEqual(self.db.last_fetch_summary()["id"], rid)

    def test_daily_runs(self):
        self.db.add_daily_run(trigger="launchd", outcome="skipped: offline", pid=7, note="n")
        self.db.add_daily_run(trigger="web", outcome="ran")
        rows = self.db.recent_daily_runs()
        self.assertEqual([r["outcome"] for r in rows], ["ran", "skipped: offline"])
        self.assertEqual(rows[1]["pid"], 7)

    def test_hide(self):
        self.db.hide_job("j1", "not for me")
        self.db.hide_job("j1")  # idempotent
        self.db.hide_job("j2")
        self.assertEqual(self.db.hidden_ids(), {"j1", "j2"})
        self.db.unhide_job("j1")
        self.assertEqual(self.db.hidden_ids(), {"j2"})

    def test_rescue(self):
        self.db.add_rescue("j1", code="TITLE_NOT_INCLUDED", phrase="x", title="Widget Analyst")
        self.db.add_rescue("j1", code="OTHER")  # idempotent: first one wins
        self.assertEqual(self.db.rescued_ids(), {"j1"})
        rows = self.db.list_rescues()
        self.assertEqual((len(rows), rows[0]["code"], rows[0]["title"]), (1, "TITLE_NOT_INCLUDED", "Widget Analyst"))

    def test_meta(self):
        self.assertEqual(self.db.get_meta("fp", "none"), "none")
        self.db.set_meta("fp", "abc")
        self.db.set_meta("fp", "def")
        self.assertEqual(self.db.get_meta("fp"), "def")

    def test_leads(self):
        self.db.upsert_lead_suggestion("acme", "Acme Test Corp", reason="2 Canada roles", ats="greenhouse",
                                       role_count=2, sample=["New Grad SWE"])
        self.db.upsert_lead_suggestion("zeta", "Zeta Test Inc", role_count=5)
        self.db.upsert_lead_suggestion("acme", "Acme Test Corp", role_count=3, sample=["A", "B"])
        got = self.db.lead_suggestions()
        self.assertEqual([g["name_key"] for g in got], ["zeta", "acme"])
        self.assertEqual(got[1]["sample"], ["A", "B"])
        self.db.dismiss_lead("zeta")
        self.db.dismiss_lead("zeta")
        self.assertEqual([g["name_key"] for g in self.db.lead_suggestions()], ["acme"])
        self.assertEqual(self.db.dismissed_leads(), {"zeta"})
        self.db.clear_lead_suggestions()
        self.db.upsert_lead_suggestion("zeta", "Zeta Test Inc")
        self.assertEqual(self.db.lead_suggestions(), [])  # dismissal survives a re-suggest

    def test_enrich_attempt_reason_and_first_attempt(self):
        self.assertIsNone(self.db.enrich_attempt_info("j"))
        self.db.record_enrich_attempt("j", when="2026-01-01T00:00:00+00:00")
        self.db.record_enrich_attempt("j", when="2026-01-05T00:00:00+00:00", reason="dns")
        info = self.db.enrich_attempt_info("j")
        self.assertEqual(info, {"attempts": 2, "last_attempt_at": "2026-01-05T00:00:00+00:00",
                                "first_attempt_at": "2026-01-01T00:00:00+00:00", "reason": "dns"})
        self.assertEqual(self.db.enrich_attempts("j"), 2)
        self.assertEqual(self.db.recent_enrich_attempts("2026-01-04"), {"j"})


if __name__ == "__main__":
    unittest.main()
