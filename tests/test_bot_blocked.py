"""A site that refuses plain HTTP (401/403/429 or a bot wall) is LEARNED, not reported: it gets link_status
'bot_blocked' and fetch_mode browser, and later runs go straight to the browser. Fake data, no network."""

from __future__ import annotations

import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

from job_applier.db import Database
from job_applier.discovery import validate as V
from job_applier.fetchers import browser as B
from job_applier.fetchers.base import FetchError
from job_applier.models import AtsType, Company, LinkStatus, browser_mode
from job_applier.net import HttpResponse
from job_applier.pipeline import ingest as I
from job_applier.sheets.sync import import_companies
from tests.test_outage_guard import st
from tests.test_pipeline import criteria, mkjob

NOW = datetime(2026, 12, 22, 12, 0, tzinfo=timezone.utc)


def resp(status, body=b"", url="https://acme.example/careers"):
    return HttpResponse(status=status, url=url, headers={}, body=body)


class FakeHttp:
    def __init__(self, r):
        self.r, self.calls = r, 0

    def get(self, url, **kw):
        self.calls += 1
        return self.r


class ValidatorLearningTests(unittest.TestCase):
    def company(self, **kw):
        return Company(company_id="acme", name="Acme", careers_url="https://acme.example/careers", **kw)

    def test_403_429_401_and_a_cloudflare_wall_are_learned(self):
        walls = [resp(403), resp(429), resp(401), resp(200, b"<html><title>Just a moment...</title> cf-chl-bypass"),
                 resp(503, b"Attention Required! | Cloudflare")]
        for r in walls:
            out = V.validate_company(self.company(), FakeHttp(r), None)
            self.assertEqual(out.link_status, LinkStatus.BOT_BLOCKED, r.status)
            self.assertTrue(browser_mode(out))
            self.assertRegex(out.ats_config["learned_at"], r"^\d{4}-\d{2}-\d{2}$")

    def test_plain_http_is_not_tried_again_and_nothing_is_logged(self):
        learned = V.validate_company(self.company(), FakeHttp(resp(403)), None)
        http = FakeHttp(resp(403))
        with self.assertNoLogs("job_applier", level="INFO"):
            again = V.validate_company(learned, http, None)
        self.assertEqual(http.calls, 0)
        self.assertEqual(again.link_status, LinkStatus.BOT_BLOCKED)
        self.assertEqual(again.ats_config["learned_at"], learned.ats_config["learned_at"])

    def test_it_is_not_a_problem_in_the_validation_report(self):
        db = Database(":memory:")
        self.addCleanup(db.close)
        db.upsert_company(self.company())
        rep = V.validate_all(db, FakeHttp(resp(403)), None)
        self.assertEqual(rep.by_status, {"bot_blocked": 1})
        self.assertEqual(rep.problems, [])  # not stale, not needs-review

    def test_a_normal_page_is_not_mistaken_for_a_wall(self):
        out = V.validate_company(self.company(), FakeHttp(resp(200, b"<html>We are hiring</html>")), None)
        self.assertEqual(out.link_status, LinkStatus.OK)
        self.assertFalse(browser_mode(out))


class FetchLearningTests(unittest.TestCase):
    def setUp(self):
        self.db = Database(":memory:")
        self.addCleanup(self.db.close)
        self.db.upsert_company(Company(company_id="acme", name="Acme", careers_url="https://acme.example/careers", ats_type=AtsType.UNKNOWN))
        self.fetcher = B.BrowserFallbackFetcher(ats_type=AtsType.UNKNOWN)

    def run_ingest(self):
        with mock.patch.object(I, "get_fetcher", lambda ats: self.fetcher):
            return I.ingest_all(self.db, object(), criteria(), st(), now=NOW)

    def test_learns_on_403_then_skips_plain_http(self):
        job = mkjob("Backend Engineer", cid="acme")
        with mock.patch.object(self.fetcher._jsonld, "fetch", side_effect=FetchError("HTTP 403 for https://acme.example/careers")) as plain, \
             mock.patch.object(self.fetcher, "_render", return_value=object()), mock.patch.object(B, "extract_jobs", return_value=[job]):
            first = self.run_ingest()
            self.assertEqual(plain.call_count, 1)
            c = self.db.get_company("acme")
            self.assertEqual(c.link_status, LinkStatus.BOT_BLOCKED)
            self.assertEqual(c.ats_config["fetch_mode"], "browser")
            self.assertEqual(first.companies_failed, [])
            with self.assertNoLogs("job_applier", level="WARNING"):  # no warning on later runs
                second = self.run_ingest()
            self.assertEqual(plain.call_count, 1)  # no plain-HTTP attempt on the second run
        self.assertEqual((second.companies_ok, second.companies_failed), (1, []))

    def test_a_site_that_is_merely_empty_is_not_marked(self):
        with mock.patch.object(self.fetcher._jsonld, "fetch", side_effect=FetchError("HTTP 500 for x")), \
             mock.patch.object(self.fetcher, "_render", return_value=object()), mock.patch.object(B, "extract_jobs", return_value=[]), \
             mock.patch.object(B, "listing_link", return_value=None):
            self.run_ingest()
        self.assertEqual(self.db.get_company("acme").link_status, LinkStatus.UNCHECKED)

    def test_browser_failure_still_counts_as_a_failure(self):
        c = self.db.get_company("acme")
        from dataclasses import replace
        self.db.upsert_company(replace(c, link_status=LinkStatus.BOT_BLOCKED, ats_config={"fetch_mode": "browser", "learned_at": "2026-12-01"}))
        with mock.patch.object(self.fetcher._jsonld, "fetch") as plain, \
             mock.patch.object(self.fetcher, "_render", side_effect=FetchError("browser could not open https://acme.example/careers: HTTP 403")):
            rep = self.run_ingest()
        plain.assert_not_called()
        self.assertEqual([x for x, _ in rep.companies_failed], ["acme"])
        self.assertEqual(self.db.conn.execute("SELECT ok FROM fetch_runs").fetchone()[0], 0)


class ImportHintTests(unittest.TestCase):
    def test_link_notes_and_keep_browser_set_fetch_mode(self):
        db = Database(":memory:")
        self.addCleanup(db.close)
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "s.csv"
            p.write_text("Company,Careers URL,Link Notes,Decision\n"
                         "Acme,https://acme.example/jobs,Needs browser fetcher (403),\n"
                         "Beta,https://beta.example/jobs,,keep_browser\n"
                         "Gamma,https://gamma.example/jobs,fine,\n")
            rep = import_companies(db, p)
            self.assertEqual(sorted(rep.browser_hint), ["Acme", "Beta"])
            for cid in ("acme", "beta"):
                c = db.get_company(cid)
                self.assertTrue(browser_mode(c), cid)
                self.assertEqual(c.link_status, LinkStatus.BOT_BLOCKED)
            self.assertFalse(browser_mode(db.get_company("gamma")))
            import_companies(db, p)  # re-import keeps it
            self.assertTrue(browser_mode(db.get_company("acme")))


class LinkReportTests(unittest.TestCase):
    def test_works_browser_only_when_the_browser_returned_jobs(self):
        db = Database(":memory:")
        self.addCleanup(db.close)
        for cid, jobs in (("acme", 4), ("beta", 0)):
            db.upsert_company(Company(company_id=cid, name=cid, careers_url="https://x.example", link_status=LinkStatus.BOT_BLOCKED,
                                      ats_config={"fetch_mode": "browser"}))
            db.record_fetch_run(cid, started_at="2026-12-20T10:00:00+00:00", ok=True, job_count=jobs)
        db.upsert_company(Company(company_id="gamma", name="gamma", careers_url="https://x.example", link_status=LinkStatus.BOT_BLOCKED,
                                  ats_config={"fetch_mode": "browser"}))
        v = {r["company"]: r["verdict"] for r in V.build_link_report(db)}
        self.assertEqual(v, {"acme": "works (browser)", "beta": "loads_no_jobs", "gamma": "unknown"})
        # a browser fetch that fails is a real failure, not a pass
        db.record_fetch_run("beta", started_at="2026-12-21T10:00:00+00:00", ok=False, error="browser could not open x: HTTP 403")
        self.assertEqual(V.link_verdict(db, db.get_company("beta"))["verdict"], "blocked")


if __name__ == "__main__":
    unittest.main()
