"""verify_live closes only on a definite 404/410 and never on errors or mass 404s."""

from __future__ import annotations

import unittest
from datetime import datetime, timezone

from job_applier.db import Database
from job_applier.models import AtsType, Company, Job, Stage
from job_applier.net import HttpError
from job_applier.pipeline.liveness import verify_live

NOW = datetime(2026, 12, 1, tzinfo=timezone.utc).isoformat()


class FakeResp:
    def __init__(self, status: int):
        self.status = status
        self.ok = 200 <= status < 300


class FakeHttp:
    def __init__(self, codes):
        self.codes, self.urls = codes, []

    def get(self, url, **kw):
        self.urls.append(url)
        code = self.codes(url) if callable(self.codes) else self.codes
        if code is None:
            raise HttpError("boom")
        return FakeResp(code)


class LivenessTest(unittest.TestCase):
    def setUp(self):
        self.db = Database(":memory:")
        self.db.upsert_company(Company(company_id="acme", name="Acme", ats_type=AtsType.GREENHOUSE,
                                       ats_config={"token": "acme"}))

    def add(self, n):
        ids = []
        for i in range(n):
            j = Job(job_id=Job.make_id("acme", "greenhouse", str(100 + i)), company_id="acme", source="greenhouse",
                    source_job_id=str(100 + i), title="Engineer", url="https://x/1")
            self.db.upsert_seen_jobs([j], now=NOW)
            self.db.set_stage(j.job_id, Stage.SCORED)
            ids.append(j.job_id)
        return ids

    def is_open(self, jid):
        return self.db.get_job(jid).is_open

    def test_404_closes_one_job(self):
        ids = self.add(2)
        http = FakeHttp(lambda u: 404 if u.endswith("/100") else 200)
        r = verify_live(self.db, http)
        self.assertEqual(r.closed, [ids[0]])
        self.assertFalse(self.is_open(ids[0]))
        self.assertTrue(self.is_open(ids[1]))

    def test_closing_a_job_moves_its_queue_and_pick_out_of_the_owners_lists(self):
        ids = self.add(2)
        for i in ids:
            self.db.set_queue(i, "ready_to_review")
            self.db.select_job(i)
            self.db.set_selection(i, "ready_to_review", "filled")
        verify_live(self.db, FakeHttp(lambda u: 404 if u.endswith("/100") else 200))
        self.assertEqual(self.db.get_queue(ids[0])["status"], "skipped")
        self.assertEqual(self.db.get_queue(ids[0])["reason"], "posting_closed")
        self.assertEqual(self.db.get_selection(ids[0])["status"], "skipped")
        self.assertEqual(self.db.get_queue(ids[1])["status"], "ready_to_review")  # still live: untouched
        self.assertEqual(self.db.get_selection(ids[1])["status"], "ready_to_review")

    def test_errors_and_5xx_leave_jobs_open(self):
        for code in (None, 500, 429):
            ids = self.add(1)
            r = verify_live(self.db, FakeHttp(code))
            self.assertEqual(r.closed, [])
            self.assertEqual(r.unknown, 1)
            self.assertTrue(self.is_open(ids[0]))

    def test_mass_404_is_not_trusted(self):
        ids = self.add(6)
        r = verify_live(self.db, FakeHttp(404))
        self.assertEqual(r.closed, [])
        self.assertEqual(r.suspect, ["acme"])
        self.assertTrue(all(self.is_open(i) for i in ids))

    def test_unknown_ats_is_skipped(self):
        j = Job(job_id="acme:other:1", company_id="acme", source="other", source_job_id="1", title="E", url="u")
        self.db.upsert_seen_jobs([j], now=NOW)
        self.db.set_stage(j.job_id, Stage.SCORED)
        r = verify_live(self.db, FakeHttp(404))
        self.assertEqual((r.checked, r.closed), (0, []))


if __name__ == "__main__":
    unittest.main()
