"""Fetch completeness: every run attempts every active company, caps and truncation flag a partial list, a canary
drop closes nothing, a failed description download leaves the job unverified. No network, no model, fake data."""

from __future__ import annotations

import json
import threading
import time
import unittest
from datetime import datetime, timezone
from unittest import mock

from job_applier import cli
from job_applier.config import IngestSettings
from job_applier.db import Database
from job_applier.fetchers import browser, jsonld, workday
from job_applier.fetchers.base import FetchError, FetchResult, MALFORMED_SKIP_LIMIT, malformed_partial
from job_applier.fetchers import greenhouse
from job_applier.models import AtsType, Company, Criteria, Job, LinkStatus, Profile, Stage
from job_applier.pipeline import ingest as I
from tests.test_pipeline import EnrichingFakeFetcher, FakeFetcher, criteria, mkjob

NOW = datetime(2026, 12, 19, 12, 0, tzinfo=timezone.utc)


def settings(**kw) -> IngestSettings:
    base = dict(close_after_missed_runs=1, canary_drop_ratio=0.0, workers=1, company_timeout_seconds=0, max_run_seconds=0)
    base.update(kw)
    return IngestSettings(**base)


class RunBase(unittest.TestCase):
    def setUp(self):
        self.db = Database(":memory:")
        self.addCleanup(self.db.close)
        self.crit = criteria(title_include=["engineer"], locations_include=["canada"])

    def add(self, cid, ats=AtsType.GREENHOUSE, **kw):
        self.db.upsert_company(Company(company_id=cid, name=cid.title(), ats_type=ats, **kw))

    def run_ingest(self, fetcher, st=None, **kw):
        with mock.patch.object(I, "get_fetcher", lambda ats: fetcher if ats == AtsType.GREENHOUSE else None):
            return I.ingest_all(self.db, object(), self.crit, st or settings(), now=NOW, **kw)


class EveryCompanyIsAttempted(RunBase):
    def test_scheduled_setting_is_ignored_by_the_daily_run(self):
        for cid in ("a", "b", "c"):
            self.add(cid)
        fetcher = FakeFetcher({"a": [[]], "b": [[]], "c": [[]]})
        st = settings(scheduled=True)
        args = type("A", (), {"company": None, "force": False})()
        ctx = type("C", (), {"db": self.db, "args": args, "settings": type("S", (), {"ingest": st})(),
                             "http": lambda s: object(), "criteria": lambda s: self.crit})()
        with mock.patch.object(I, "get_fetcher", lambda ats: fetcher):
            args.force = True  # what cmd_daily sets
            report = cli._run_fetch(ctx)
        self.assertEqual(sorted(fetcher.fetch_calls), ["a", "b", "c"])
        self.assertEqual(report.attempted, 3)
        self.assertEqual(report.scope, "all")

    def test_daily_sets_force(self):
        seen = {}

        def fake_fetch(ctx):
            seen["force"] = ctx.args.force
            raise RuntimeError("stop")

        ctx = type("C", (), {"args": type("A", (), {"force": False})()})()
        with mock.patch.object(cli, "_run_fetch", fake_fetch):
            with self.assertRaises(RuntimeError):
                cli.cmd_daily(ctx)
        self.assertTrue(seen["force"])

    def test_summary_row_is_recorded_with_id_lists(self):
        for cid in ("a", "b", "c"):
            self.add(cid)
        self.add("nolink", ats=AtsType.NONE)  # a careers site with no URL
        fetcher = FakeFetcher({"a": [[mkjob("Backend Engineer", cid="a")]], "b": [FetchError("HTTP 500")], "c": [[]]})
        with mock.patch.object(I, "get_fetcher", lambda ats: fetcher if ats == AtsType.GREENHOUSE else (
                browser.BrowserFallbackFetcher() if ats == AtsType.NONE else None)):
            report = I.ingest_all(self.db, object(), self.crit, settings(), now=NOW)
        sm = self.db.last_fetch_summary(scope="all")
        self.assertEqual((sm["active"], sm["attempted"], sm["ok"], sm["empty"], sm["failed"], sm["skipped_no_source"]),
                         (4, 3, 2, 1, 1, 1))
        self.assertEqual(sm["detail"]["failed"][0][0], "b")
        self.assertEqual(sm["detail"]["empty"], ["c"])
        self.assertEqual(sm["detail"]["no_source"][0][0], "nolink")
        self.assertGreater(report.summary_id, 0)

    def test_subset_run_is_recorded_as_subset(self):
        self.add("a")
        self.add("b")
        self.run_ingest(FakeFetcher({"a": [[]], "b": [[]]}), company_ids=["a"])
        self.assertEqual(self.db.last_fetch_summary()["scope"], "subset")
        self.assertIsNone(self.db.last_fetch_summary(scope="all"))

    def test_wall_clock_cap_defers_and_names_the_rest(self):
        for cid in ("a", "b", "c"):
            self.add(cid)
        clock = iter([0.0, 0.0, 100.0, 100.0, 100.0, 100.0, 100.0, 100.0, 100.0, 100.0])
        fetcher = FakeFetcher({"a": [[]], "b": [[]], "c": [[]]})
        with mock.patch.object(I.time, "monotonic", lambda: next(clock, 100.0)):
            report = self.run_ingest(fetcher, settings(max_run_seconds=10))
        self.assertEqual(report.attempted + len(report.deferred), 3)
        self.assertTrue(report.deferred)
        self.assertEqual(self.db.last_fetch_summary()["detail"]["deferred"], report.deferred)
        self.assertIn("NOT attempted", "\n".join(report.summary_lines()))

    def test_one_hung_company_times_out_and_the_rest_continue(self):
        self.add("hang")
        self.add("fine")
        release = threading.Event()
        self.addCleanup(release.set)

        class Fetcher(FakeFetcher):
            def fetch(self, company, http, *, search_terms):
                if company.company_id == "hang":
                    release.wait(5)
                return super().fetch(company, http, search_terms=search_terms)

        t0 = time.monotonic()
        report = self.run_ingest(Fetcher({"hang": [[]], "fine": [[]]}), settings(company_timeout_seconds=1))
        self.assertLess(time.monotonic() - t0, 4)
        self.assertEqual([c for c, _ in report.companies_failed], ["hang"])
        self.assertIn("timed out", report.companies_failed[0][1])
        self.assertEqual(report.companies_ok, 1)

    def test_browser_sites_go_after_api_boards(self):
        self.add("zeta", ats=AtsType.GREENHOUSE)
        self.add("alpha", ats=AtsType.NONE, careers_url="https://careers.example.com")
        order = []

        class F(FakeFetcher):
            def fetch(self, company, http, *, search_terms):
                order.append(company.company_id)
                return []

        class B(browser.BrowserFallbackFetcher):
            def fetch(self, company, http, *, search_terms):
                order.append(company.company_id)
                return []

        with mock.patch.object(I, "get_fetcher", lambda ats: F({}) if ats == AtsType.GREENHOUSE else B()):
            I.ingest_all(self.db, object(), self.crit, settings(), now=NOW)
        self.assertEqual(order, ["zeta", "alpha"])


class CanaryAndPartial(RunBase):
    def setUp(self):
        super().setUp()
        self.add("acme")
        self.jobs = [mkjob(f"Engineer {i}", cid="acme") for i in range(10)]

    def test_canary_drop_suppresses_mark_missing(self):
        st = settings(canary_drop_ratio=0.5)
        fetcher = FakeFetcher({"acme": [self.jobs, self.jobs[:2]]})
        self.run_ingest(fetcher, st)
        report = self.run_ingest(fetcher, st)
        self.assertEqual(report.closed_jobs, 0)
        self.assertEqual(report.suppressed_closures, ["acme"])
        self.assertTrue(all(self.db.get_job(j.job_id).is_open for j in self.jobs))
        self.assertNotIn("closed", " ".join(report.canary_warnings).lower())

    def test_a_drop_that_persists_is_believed_after_three_runs(self):
        st = settings(canary_drop_ratio=0.5)
        fetcher = FakeFetcher({"acme": [self.jobs] + [self.jobs[:2]] * 4})
        self.run_ingest(fetcher, st)
        results = [self.run_ingest(fetcher, st) for _ in range(4)]
        self.assertEqual([r.suppressed_closures for r in results], [["acme"], ["acme"], [], []])
        self.assertGreater(results[2].closed_jobs, 0)

    def test_partial_result_closes_nothing(self):
        fetcher = FakeFetcher({"acme": [self.jobs, FetchResult(self.jobs[:3], partial=True)]})
        self.run_ingest(fetcher)
        report = self.run_ingest(fetcher)
        self.assertEqual(report.partial_companies, ["acme"])
        self.assertEqual(report.closed_jobs, 0)

    def test_description_failure_leaves_job_unverified_and_retried(self):
        job = mkjob("Backend Engineer", cid="acme")
        fetcher = EnrichingFakeFetcher({"acme": [[job], [job]]}, {"Backend Engineer": FetchError("HTTP 500")})
        report = self.run_ingest(fetcher)
        self.assertEqual(self.db.get_job(job.job_id).stage, Stage.NEW)
        self.assertEqual(report.unverified, 1)
        self.assertEqual(report.passed_filter, 0)
        fetcher.details["Backend Engineer"] = "Three years of experience."
        report = self.run_ingest(fetcher)  # retried next run
        self.assertEqual(self.db.get_job(job.job_id).stage, Stage.PASSED_FILTER)
        self.assertEqual(fetcher.enrich_calls.count(job.job_id), 2)

    def test_empty_detail_text_is_unverified_too(self):
        job = mkjob("Backend Engineer", cid="acme")
        fetcher = EnrichingFakeFetcher({"acme": [[job]]}, {"Backend Engineer": ""})
        self.run_ingest(fetcher)
        self.assertEqual(self.db.get_job(job.job_id).stage, Stage.NEW)

    def test_scoring_skips_jobs_whose_years_rule_never_ran(self):
        from job_applier.scoring import scorer

        job = mkjob("Backend Engineer", cid="acme")  # no description
        self.db.upsert_seen_jobs([job], now="2026-12-19T00:00:00+00:00")
        self.db.set_stage(job.job_id, Stage.PASSED_FILTER)

        class Boom:
            def complete_json(self, *a, **k):
                raise AssertionError("the model must not be called")

        rep = scorer.score_pending(self.db, Boom(), Profile(name='Test Person'), criteria(), max_input_chars=1000)
        self.assertEqual(rep.no_description, 1)


class CapsFlagPartial(unittest.TestCase):
    def test_malformed_threshold(self):
        self.assertFalse(malformed_partial(MALFORMED_SKIP_LIMIT))
        self.assertTrue(malformed_partial(MALFORMED_SKIP_LIMIT + 1))

    def test_browser_cap_sets_partial(self):
        co = Company(company_id="acme", name="Acme", careers_url="https://careers.example.com")
        anchors = [{"href": f"/jobs/{1000 + i}/software-engineer-{i}", "text": f"Software Engineer {i}", "context": ""}
                   for i in range(browser.MAX_JOBS + 5)]
        res = browser.extract_jobs(co, browser.Rendered(url="https://careers.example.com/", anchors=anchors))
        self.assertEqual(len(res), browser.MAX_JOBS)
        self.assertTrue(res.partial)

    def test_browser_below_cap_is_complete(self):
        co = Company(company_id="acme", name="Acme", careers_url="https://careers.example.com")
        anchors = [{"href": "/jobs/1001/software-engineer", "text": "Software Engineer", "context": ""}]
        res = browser.extract_jobs(co, browser.Rendered(url="https://careers.example.com/", anchors=anchors))
        self.assertFalse(res.partial)

    def test_greenhouse_skipped_records_flag_partial(self):
        co = Company(company_id="acme", name="Acme", ats_config={"token": "acme"})
        good = [{"id": i, "title": f"Engineer {i}", "absolute_url": f"https://example.com/{i}"} for i in range(1, 4)]
        bad = [{"id": 100 + i} for i in range(MALFORMED_SKIP_LIMIT + 1)]

        class Http:
            def __init__(self, payload):
                self.payload = payload

        for raw, expect in ((good + bad[:MALFORMED_SKIP_LIMIT], False), (good + bad, True)):
            with mock.patch.object(greenhouse, "get_json", lambda *a, **k: {"jobs": raw}):
                res = greenhouse.GreenhouseFetcher().fetch(co, None, search_terms=[])
            self.assertEqual(len(res), 3)
            self.assertEqual(res.partial, expect)

    def test_workday_search_term_mode_is_partial(self):
        co = Company(company_id="acme", name="Acme", ats_type=AtsType.WORKDAY,
                     ats_config={"host": "acme.wd3.myworkdayjobs.com", "tenant": "acme", "site": "Careers"})
        page = {"total": 0, "jobPostings": [], "facets": []}
        with mock.patch.object(workday, "_page", lambda *a, **k: page), \
                mock.patch.object(workday, "_paged", lambda *a, **k: ([], False)):
            res = workday.WorkdayFetcher().fetch(co, None, search_terms=["engineer"])
        self.assertTrue(res.partial)


class ClosesAt(unittest.TestCase):
    def test_closes_at_survives_a_reseen_job_without_one(self):
        db = Database(":memory:")
        self.addCleanup(db.close)
        db.upsert_company(Company(company_id="acme", name="Acme"))
        job = Job(Job.make_id("acme", "workday", "/1"), "acme", "workday", "/1", "Engineer", closes_at="2026-12-24")
        db.upsert_seen_jobs([job], now="2026-12-19T00:00:00+00:00")
        db.upsert_seen_jobs([Job(job.job_id, "acme", "workday", "/1", "Engineer")], now="2026-12-20T00:00:00+00:00")
        self.assertEqual(db.get_job(job.job_id).job.closes_at, "2026-12-24")

    def test_iso_date_only_from_real_dates(self):
        from job_applier.fetchers._common import iso_date

        self.assertEqual(iso_date("2026-12-24T23:59:00Z"), "2026-12-24")
        self.assertEqual(iso_date("soon"), "")
        self.assertEqual(iso_date(None), "")

    def test_greenhouse_metadata_deadline(self):
        co = Company(company_id="acme", name="Acme", ats_config={"token": "acme"})
        r = {"id": 1, "title": "Engineer", "metadata": [{"name": "Application Deadline", "value": "2026-12-30"}]}
        self.assertEqual(greenhouse._to_job(co, r).closes_at, "2026-12-30")
        self.assertEqual(greenhouse._to_job(co, {"id": 2, "title": "E", "metadata": None}).closes_at, "")


class OldDatabaseMigrates(unittest.TestCase):
    def test_closes_at_column_added(self):
        import sqlite3
        import tempfile
        from pathlib import Path

        from job_applier.db import SCHEMA

        with tempfile.TemporaryDirectory() as t:
            p = Path(t) / "old.db"
            c = sqlite3.connect(p)
            c.executescript("\n".join(ln for ln in SCHEMA.splitlines() if "closes_at" not in ln))
            c.close()
            db = Database(p)
            self.addCleanup(db.close)
            cols = {r["name"] for r in db.conn.execute("PRAGMA table_info(jobs)")}
            self.assertIn("closes_at", cols)


if __name__ == "__main__":
    unittest.main()
