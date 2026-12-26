"""Fetch order: companies that gave passing roles recently first, then any jobs, then the rest; fewer failures first."""

from __future__ import annotations

import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from job_applier.db import Database
from job_applier.models import Company, Job, Stage
from job_applier.pipeline import ingest


class FetchOrderTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db = Database(Path(self.tmp.name) / "jobs.db")
        self.addCleanup(self.db.close)
        self.now = datetime.now(timezone.utc)

    def company(self, cid):
        c = Company(company_id=cid, name=cid.upper())
        self.db.upsert_company(c)
        return c

    def job(self, cid, n, stage, age_days=1):
        j = Job(Job.make_id(cid, "greenhouse", str(n)), cid, "greenhouse", str(n), "Engineer", location="Toronto, ON")
        self.db.upsert_seen_jobs([j])
        first = (self.now - timedelta(days=age_days)).replace(microsecond=0).isoformat()
        self.db.conn.execute("UPDATE jobs SET stage=?, first_seen=? WHERE job_id=?", (stage.value, first, j.job_id))
        self.db.conn.commit()

    def fail(self, cid, n):
        for _ in range(n):
            self.db.conn.execute("INSERT INTO fetch_runs (company_id, started_at, finished_at, ok, job_count, error) "
                                 "VALUES (?, 'x', 'x', 0, 0, 'boom')", (cid,))
        self.db.conn.commit()

    def ok(self, cid, n=1):
        for _ in range(n):
            self.db.conn.execute("INSERT INTO fetch_runs (company_id, started_at, finished_at, ok, job_count, error) "
                                 "VALUES (?, 'x', 'x', 1, 0, '')", (cid,))
        self.db.conn.commit()

    def test_a_company_never_fetched_goes_first(self):
        old, new = self.company("old"), self.company("newco")
        self.job("old", 1, Stage.SCORED, 2)
        self.ok("old")
        self.assertEqual([c.company_id for c in ingest.order_by_value(self.db, [old, new], self.now)], ["newco", "old"])
        self.ok("newco")  # once it has been read it ranks by value like the others
        self.assertEqual([c.company_id for c in ingest.order_by_value(self.db, [old, new], self.now)], ["old", "newco"])

    def test_value_then_failures_then_name(self):
        cs = {k: self.company(k) for k in ("zed", "amy", "bob", "cat", "dan", "eve")}
        for k in cs:
            self.ok(k)
        self.job("zed", 1, Stage.SCORED, 5)            # passing role this week
        self.job("bob", 1, Stage.PASSED_FILTER, 30)    # passing role this month
        self.job("cat", 1, Stage.PASSED_FILTER, 90)    # passing, but 90 days ago -> only "has jobs"
        self.job("dan", 1, Stage.FILTERED_OUT, 2)      # has jobs, none passing
        self.job("amy", 1, Stage.PASSED_FILTER, 1)
        self.fail("amy", 3)                            # same tier as zed and bob but failing
        order = [c.company_id for c in ingest.order_by_value(self.db, list(cs.values()), self.now)]
        self.assertEqual(order, ["bob", "zed", "amy", "cat", "dan", "eve"])

    def test_only_recent_runs_count_as_failures(self):
        a, b = self.company("aaa"), self.company("bbb")
        self.ok("aaa", 2)
        self.ok("bbb", 2)
        self.job("aaa", 1, Stage.SCORED)
        self.job("bbb", 1, Stage.SCORED)
        self.fail("aaa", 1)
        self.assertEqual([c.company_id for c in ingest.order_by_value(self.db, [a, b], self.now)], ["bbb", "aaa"])


if __name__ == "__main__":
    unittest.main()
