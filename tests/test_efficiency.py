"""Regression tests for the fetch-speed work: thread-safe throttling, Retry-After, canary, timings."""

from __future__ import annotations

import threading
import time
import unittest
from unittest import mock

from job_applier import net
from job_applier.net import HttpClient


class ThrottleTests(unittest.TestCase):
    def test_simultaneous_requests_to_one_host_are_spaced(self):
        h = HttpClient(min_interval_per_host=0.1)
        stamps: list[float] = []
        barrier = threading.Barrier(6)

        def go():
            barrier.wait()
            h._throttle("https://same.example/x")
            stamps.append(time.monotonic())

        threads = [threading.Thread(target=go) for _ in range(6)]
        [t.start() for t in threads]
        [t.join() for t in threads]
        stamps.sort()
        gaps = [b - a for a, b in zip(stamps, stamps[1:])]
        self.assertTrue(all(g >= 0.08 for g in gaps), gaps)  # a little slack for timer jitter

    def test_different_hosts_do_not_wait_for_each_other(self):
        h = HttpClient(min_interval_per_host=5)
        h._throttle("https://a.example/")
        start = time.monotonic()
        h._throttle("https://b.example/")
        self.assertLess(time.monotonic() - start, 0.5)


class RetryAfterTests(unittest.TestCase):
    def _delay(self, header):
        slept: list[float] = []
        with mock.patch.object(net.time, "sleep", lambda d: slept.append(d)):
            HttpClient()._sleep_before_retry(1, header)
        return slept[0]

    def test_seconds_header(self):
        self.assertEqual(self._delay("7"), 7.0)

    def test_http_date_header_is_honoured_and_capped(self):
        self.assertEqual(self._delay("Wed, 21 Oct 2037 07:28:00 GMT"), 60.0)  # far future: capped at 60s

    def test_past_date_or_junk_falls_back_to_backoff(self):
        self.assertEqual(self._delay("Wed, 21 Oct 2015 07:28:00 GMT"), 1.5)
        self.assertEqual(self._delay("soon"), 1.5)
        self.assertEqual(self._delay(None), 1.5)


if __name__ == "__main__":
    unittest.main()


from job_applier.pipeline.ingest import ingest_all  # noqa: E402
from tests.test_pipeline import FakeFetcher, IngestTestBase, NOW, mkjob  # noqa: E402


class CanaryTests(IngestTestBase):
    def test_zero_result_does_not_disarm_the_canary(self):
        """After one suspicious zero, the next zero must still be suspicious (it used to be accepted as normal)."""
        a, b = mkjob("Backend Engineer"), mkjob("Data Engineer")
        fetcher = FakeFetcher({"acme": [[a, b], [], []]})
        self.run_ingest(fetcher)
        r2 = self.run_ingest(fetcher)
        r3 = self.run_ingest(fetcher)
        self.assertEqual(len(r2.canary_warnings), 1)
        self.assertEqual(len(r3.canary_warnings), 1)
        self.assertEqual(r3.closed_jobs, 0)
        self.assertEqual(self.db.last_successful_job_count("acme"), 2)

    def test_a_board_that_stays_empty_is_eventually_believed(self):
        a = mkjob("Backend Engineer")
        fetcher = FakeFetcher({"acme": [[a], [], [], [], [], []]})
        self.run_ingest(fetcher)
        reports = [self.run_ingest(fetcher) for _ in range(5)]
        self.assertTrue(reports[0].canary_warnings and reports[1].canary_warnings)
        self.assertEqual(reports[3].canary_warnings, [])  # after 3 suspicious zeros the empty board is accepted
        self.assertEqual(self.db.last_successful_job_count("acme"), 0)


class PartialResultTests(IngestTestBase):
    def test_partial_list_stores_jobs_but_never_closes_any(self):
        from job_applier.fetchers.base import FetchResult
        a, b = mkjob("Backend Engineer"), mkjob("Data Engineer")
        fetcher = FakeFetcher({"acme": [[a, b], FetchResult([a], partial=True), FetchResult([a], partial=True),
                                        FetchResult([a], partial=True)]})
        self.run_ingest(fetcher)
        for _ in range(3):
            self.run_ingest(fetcher)
        self.assertEqual((self.state(b).is_open, self.state(b).missed_runs), (True, 0))

    def test_complete_list_still_closes_missing_jobs(self):
        a, b = mkjob("Backend Engineer"), mkjob("Data Engineer")
        fetcher = FakeFetcher({"acme": [[a, b], [a], [a]]})
        for _ in range(3):
            self.run_ingest(fetcher)
        self.assertFalse(self.state(b).is_open)


class FetchTimingTests(IngestTestBase):
    def test_each_company_records_its_own_start_time(self):
        """fetch_runs.started_at used to be the whole run's start (here: the fake NOW), so no timings were possible."""
        self.add_company("beta")
        fetcher = FakeFetcher({"acme": [[mkjob("Backend Engineer")]], "beta": [[mkjob("Data Engineer", cid="beta")]]})
        self.run_ingest(fetcher)
        rows = self.db.conn.execute("SELECT started_at, finished_at FROM fetch_runs").fetchall()
        self.assertEqual(len(rows), 2)
        for r in rows:
            self.assertGreater(r["started_at"], "2026-12-01")  # real clock, not the fake NOW of 2026-11-30
            self.assertLessEqual(r["started_at"], r["finished_at"])


# ------------------------------------------------------------------ native APIs (no browser)

from dataclasses import replace  # noqa: E402
from datetime import datetime, timedelta, timezone  # noqa: E402

from job_applier.fetchers.smartrecruiters import SmartRecruitersFetcher  # noqa: E402
from job_applier.fetchers.workable import WorkableFetcher  # noqa: E402
from job_applier.models import AtsType, Company, LinkStatus, Remote  # noqa: E402
from tests.test_fetchers import FakeHttp, resp  # noqa: E402


class SmartRecruitersTests(unittest.TestCase):
    CO = Company(company_id="ifs", name="IFS", ats_type=AtsType.SMARTRECRUITERS, ats_config={"token": "IFS1"})
    URL = "https://api.smartrecruiters.com/v1/companies/IFS1/postings"

    def item(self, i, **kw):
        base = {"id": f"7440{i:08d}", "name": f"Engineer {i}", "releasedDate": "2026-12-02T15:56:13.835Z",
                "location": {"city": "Ottawa", "region": "Ontario", "country": "ca", "remote": False, "hybrid": True,
                             "fullLocation": "Ottawa, Ontario, Canada"},
                "department": {"label": "R&D"}, "typeOfEmployment": {"label": "Full-time"}}
        base.update(kw)
        return base

    def test_maps_postings_and_asks_only_for_canada(self):
        http = FakeHttp({f"{self.URL}?limit=100&offset=0&country=ca": {"totalFound": 2, "content": [self.item(1), self.item(2)]}})
        jobs = SmartRecruitersFetcher().fetch(self.CO, http, search_terms=[])
        self.assertEqual([j.title for j in jobs], ["Engineer 1", "Engineer 2"])
        j = jobs[0]
        self.assertEqual((j.location, j.remote, j.department, j.employment_type), ("Ottawa, Ontario, Canada", Remote.HYBRID, "R&D", "Full-time"))
        self.assertEqual(j.url, f"https://jobs.smartrecruiters.com/IFS1/{j.source_job_id}")
        self.assertFalse(jobs.partial)

    def test_pages_until_a_short_page_and_failure_on_page_two_is_partial(self):
        full = [self.item(i) for i in range(100)]
        routes = {f"{self.URL}?limit=100&offset=0&country=ca": {"content": full},
                  f"{self.URL}?limit=100&offset=100&country=ca": resp(b"", 500)}
        jobs = SmartRecruitersFetcher().fetch(self.CO, FakeHttp(routes), search_terms=[])
        self.assertEqual((len(jobs), jobs.partial), (100, True))

    def test_unsafe_ids_and_bad_shapes(self):
        http = FakeHttp({f"{self.URL}?limit=100&offset=0&country=ca": {"content": [self.item(1, id="../x"), self.item(2)]}})
        self.assertEqual(len(SmartRecruitersFetcher().fetch(self.CO, http, search_terms=[])), 1)
        bad = FakeHttp({f"{self.URL}?limit=100&offset=0&country=ca": {"nope": 1}})
        with self.assertRaises(Exception):
            SmartRecruitersFetcher().fetch(self.CO, bad, search_terms=[])

    def test_enrich_reads_the_job_ad_sections(self):
        job = SmartRecruitersFetcher().fetch(
            self.CO, FakeHttp({f"{self.URL}?limit=100&offset=0&country=ca": {"content": [self.item(1)]}}), search_terms=[])[0]
        detail = {"postingUrl": "https://jobs.smartrecruiters.com/IFS1/x-engineer", "applyUrl": "https://jobs.smartrecruiters.com/IFS1/x?oga=true",
                  "jobAd": {"sections": {"jobDescription": {"text": "<p>Build <b>APIs</b></p>"}, "qualifications": {"text": "<ul><li>Python</li></ul>"}}}}
        out = SmartRecruitersFetcher().enrich(job, self.CO, FakeHttp({f"{self.URL}/{job.source_job_id}": detail}))
        self.assertIn("Build APIs", out.description_text)
        self.assertIn("Python", out.description_text)
        self.assertEqual(out.url, "https://jobs.smartrecruiters.com/IFS1/x-engineer")


class WorkableTests(unittest.TestCase):
    CO = Company(company_id="nuvei", name="Nuvei", ats_type=AtsType.WORKABLE, ats_config={"token": "nuvei"})
    LIST = "https://apply.workable.com/api/v3/accounts/nuvei/jobs"

    def item(self, code, **kw):
        base = {"shortcode": code, "title": f"Analyst {code}", "remote": False, "workplace": "on_site", "published": "2026-12-11T00:00:00.000Z",
                "location": {"display": "Montreal, Quebec, Canada"}, "department": ["Finance"]}
        base.update(kw)
        return base

    def test_asks_for_canada_follows_next_page_and_maps(self):
        calls = []

        def handler(payload):
            calls.append(payload)
            if payload.get("token") == "p2":
                return {"results": [self.item("BBB22222")], "nextPage": None}
            return {"results": [self.item("AAA11111")], "nextPage": "p2"}

        jobs = WorkableFetcher().fetch(self.CO, FakeHttp({self.LIST: handler}), search_terms=[])
        self.assertEqual([j.source_job_id for j in jobs], ["AAA11111", "BBB22222"])
        self.assertEqual(calls[0]["location"], [{"country": "Canada"}])
        self.assertEqual(calls[1]["token"], "p2")
        self.assertEqual((jobs[0].url, jobs[0].department), ("https://apply.workable.com/nuvei/j/AAA11111/", "Finance"))
        self.assertFalse(jobs.partial)

    def test_remote_flag_and_later_page_failure(self):
        def handler(payload):
            if payload.get("token"):
                return resp(b"", 500)
            return {"results": [self.item("AAA11111", remote=True)], "nextPage": "p2"}
        jobs = WorkableFetcher().fetch(self.CO, FakeHttp({self.LIST: handler}), search_terms=[])
        self.assertEqual((jobs[0].remote, jobs.partial), (Remote.REMOTE, True))

    def test_enrich_joins_description_requirements_benefits(self):
        job = WorkableFetcher().fetch(self.CO, FakeHttp({self.LIST: {"results": [self.item("AAA11111")]}}), search_terms=[])[0]
        detail = {"description": "<p>Do things</p>", "requirements": "<p>Know things</p>", "benefits": "<p>Snacks</p>"}
        out = WorkableFetcher().enrich(job, self.CO, FakeHttp({"https://apply.workable.com/api/v2/accounts/nuvei/jobs/AAA11111": detail}))
        for word in ("Do things", "Know things", "Snacks"):
            self.assertIn(word, out.description_text)


# ------------------------------------------------------------------ schedule

from job_applier.pipeline.ingest import due_companies  # noqa: E402
from job_applier.config import IngestSettings  # noqa: E402
from job_applier.db import Database  # noqa: E402

REAL_NOW = datetime(2026, 12, 14, 9, 0, tzinfo=timezone.utc)


class ScheduleTests(unittest.TestCase):
    def setUp(self):
        self.db = Database(":memory:")
        self.addCleanup(self.db.close)
        self.s = IngestSettings(scheduled=True)

    def co(self, cid, ats=AtsType.NONE, priority="P1", link=LinkStatus.OK):
        c = Company(company_id=cid, name=cid, ats_type=ats, priority=priority, link_status=link)
        self.db.upsert_company(c)
        return c

    def ran(self, c, days_ago, ok=True, count=3):
        started = (REAL_NOW - timedelta(days=days_ago)).replace(microsecond=0).isoformat()
        self.db.record_fetch_run(c.company_id, started_at=started, ok=ok, job_count=count)

    def due(self, *companies):
        due, skipped = due_companies(self.db, list(companies), self.s, REAL_NOW)
        return [c.company_id for c in due], dict(skipped)

    def test_api_boards_are_always_due(self):
        g = self.co("g", AtsType.GREENHOUSE)
        self.ran(g, 0)
        self.assertEqual(self.due(g)[0], ["g"])

    def test_never_fetched_is_due(self):
        self.assertEqual(self.due(self.co("new"))[0], ["new"])

    def test_p1_site_waits_two_days_p2_four_p3_seven(self):
        for cid, pr in (("a", "P1"), ("b", "P2"), ("c", "P3")):
            self.ran(self.co(cid, priority=pr), 1)
        self.assertEqual(self.due(*[self.db.get_company(x) for x in "abc"])[0], [])
        self.db.conn.execute("DELETE FROM fetch_runs"); self.db.conn.commit()
        for cid, ago in (("a", 2.1), ("b", 3), ("c", 8)):
            self.ran(self.db.get_company(cid), ago)
        due, skipped = self.due(*[self.db.get_company(x) for x in "abc"])
        self.assertEqual(due, ["a", "c"])
        self.assertIn("b", skipped)

    def test_a_site_that_keeps_returning_nothing_backs_off(self):
        c = self.co("quiet", priority="P1")
        for ago in (9, 8, 7):
            self.ran(c, ago, count=0)  # three empty runs
        self.ran(c, 3, count=0)
        self.assertEqual(self.due(c)[0], [])  # 3 days ago: inside the doubled 4-day wait
        self.db.conn.execute("DELETE FROM fetch_runs"); self.db.conn.commit()
        for ago in (9, 8, 4.5):
            self.ran(c, ago, count=0)
        self.assertEqual(self.due(c)[0], ["quiet"])  # 4.5 days: past it

    def test_a_site_that_returns_jobs_does_not_back_off(self):
        c = self.co("busy", priority="P1")
        for ago in (9, 7, 2.2):
            self.ran(c, ago, count=5)
        self.assertEqual(self.due(c)[0], ["busy"])

    def test_dead_link_is_skipped_with_a_reason(self):
        c = self.co("dead", link=LinkStatus.STALE)
        due, skipped = self.due(c)
        self.assertEqual(due, [])
        self.assertIn("dead", skipped["dead"])


# ------------------------------------------------------------------ parallel ingest and the shared browser

class ParallelIngestTests(IngestTestBase):
    def test_workers_give_the_same_result_as_sequential(self):
        def build():
            return FakeFetcher({"acme": [[mkjob("Backend Engineer"), mkjob("Chef")]],
                                "b": [[mkjob("Data Engineer", cid="b")]], "c": [[mkjob("Platform Engineer", cid="c")]]})
        for cid in ("b", "c"):
            self.add_company(cid)
        seq = self.run_ingest(build())
        # same data, fresh database, four workers
        self.setUp()
        for cid in ("b", "c"):
            self.add_company(cid)
        self.settings = replace(self.settings, workers=4)
        par = self.run_ingest(build())
        for attr in ("companies_ok", "new_jobs", "passed_filter", "filtered_out"):
            self.assertEqual(getattr(seq, attr), getattr(par, attr), attr)
        self.assertEqual(par.companies_failed, [])

    def test_one_failing_company_does_not_stop_the_others_in_parallel(self):
        for cid in ("b", "c"):
            self.add_company(cid)
        self.settings = replace(self.settings, workers=3)
        fetcher = FakeFetcher({"acme": [[mkjob("Backend Engineer")]], "b": [RuntimeError("boom")], "c": [[mkjob("Data Engineer", cid="c")]]})
        report = self.run_ingest(fetcher)
        self.assertEqual(report.companies_ok, 2)
        self.assertEqual([c for c, _ in report.companies_failed], ["b"])


class RenderServiceTests(unittest.TestCase):
    def test_one_service_renders_many_pages_concurrently_in_tabs(self):
        try:
            from playwright.sync_api import sync_playwright  # noqa: F401
        except ImportError:
            self.skipTest("playwright not installed")
        import http.server
        from concurrent.futures import ThreadPoolExecutor
        from job_applier.fetchers.browser import RenderService

        class H(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                body = f'<html><body><a href="/jobs/{abs(hash(self.path)) % 9000 + 1000}/x">Role for {self.path}</a><img src="/pic.png"></body></html>'
                self.send_response(200); self.send_header("Content-Type", "text/html"); self.end_headers()
                self.wfile.write(body.encode())

            def log_message(self, *a):
                pass

        srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.shutdown)
        svc = RenderService(workers=2, allow_private=True).start()
        self.addCleanup(svc.close)
        urls = [f"http://127.0.0.1:{srv.server_port}/p{i}" for i in range(6)]
        with ThreadPoolExecutor(4) as pool:
            pages = list(pool.map(lambda u: svc.render(u, timeout_ms=15000, load_more=0), urls))
        self.assertEqual(svc.renders, 6)
        self.assertEqual(sorted(p.url for p in pages), sorted(urls))
        self.assertTrue(all(any("Role for" in a["text"] for a in p.anchors) for p in pages))


# ------------------------------------------------------------------ liveness for every source, browser enrich

from job_applier.pipeline.liveness import _url as live_url  # noqa: E402
from job_applier.models import JobState, Stage  # noqa: E402


class LivenessSourcesTests(unittest.TestCase):
    def state(self, source, sid, url="", **cfg):
        job = mkjob("Backend Engineer", sid=sid)
        job = replace(job, source=source, url=url or job.url)
        return JobState(job=job, stage=Stage.PASSED_FILTER), Company(company_id="acme", name="Acme", ats_config=cfg)

    def test_native_apis_and_careers_pages_each_get_a_url_to_check(self):
        st, co = self.state("smartrecruiters", "744000164829319", token="IFS1")
        self.assertEqual(live_url(st, co), "https://api.smartrecruiters.com/v1/companies/IFS1/postings/744000164829319")
        st, co = self.state("workable", "AAA11111", token="nuvei")
        self.assertEqual(live_url(st, co), "https://apply.workable.com/api/v2/accounts/nuvei/jobs/AAA11111")
        st, co = self.state("browser", "abc", url="https://acme.example/jobs/1234/dev")
        self.assertEqual(live_url(st, co), "https://acme.example/jobs/1234/dev")
        st, co = self.state("browser", "abc", url="javascript:alert(1)")
        self.assertIsNone(live_url(st, co))


class BrowserEnrichTests(unittest.TestCase):
    def test_description_comes_from_json_ld_else_the_main_text(self):
        from job_applier.fetchers.browser import BrowserFallbackFetcher
        co = Company(company_id="acme", name="Acme", careers_url="https://acme.example/careers")
        job = replace(mkjob("Backend Engineer", sid="x1"), source="browser", url="https://acme.example/jobs/1234/dev")
        long_text = "You will design and run services for our customers every day with a team that reviews your work. " * 4
        ld = ('<script type="application/ld+json">{"@type":"JobPosting","title":"Backend Engineer","description":"<p>Build APIs in Python. ' + long_text + 'Requirements: experience.</p>"}</script>')
        out = BrowserFallbackFetcher().enrich(job, co, FakeHttp({job.url: ld}))
        self.assertIn("Build APIs in Python", out.description_text)
        main = "<nav>Menu Menu</nav><main>" + "<p>You will design services and own reliability for the whole platform with your team.</p>" * 20 + "</main><footer>Cookies</footer>"
        out = BrowserFallbackFetcher().enrich(job, co, FakeHttp({job.url: main}))
        self.assertIn("design services", out.description_text)
        self.assertNotIn("Cookies", out.description_text)
        other = replace(job, source="greenhouse")
        self.assertEqual(BrowserFallbackFetcher().enrich(other, co, FakeHttp({})).description_text, "")


# ------------------------------------------------------------------ problems found by the first parallel run

class CleanUrlTests(unittest.TestCase):
    def test_spaces_and_control_characters_in_scraped_links(self):
        from job_applier.net import clean_url
        self.assertEqual(clean_url("https://x.example/bio/jaqueline san jose/"), "https://x.example/bio/jaqueline%20san%20jose/")
        self.assertEqual(clean_url("https://x.example/a\tb\n.pdf "), "https://x.example/ab.pdf")


class RateLimitRetryTests(IngestTestBase):
    def test_a_rate_limited_company_is_retried_once_at_the_end_and_recorded_once(self):
        from job_applier.pipeline import ingest as I
        for cid in ("b",):
            self.add_company(cid)
        self.settings = replace(self.settings, workers=2)
        fetcher = FakeFetcher({"acme": [[mkjob("Backend Engineer")]],
                               "b": [RuntimeError("HTTP 429 for https://x"), [mkjob("Data Engineer", cid="b")]]})
        with mock.patch.object(I, "RETRY_COOLDOWN_SECONDS", 0), mock.patch.object(I, "RETRY_SPACING_SECONDS", 0):
            report = self.run_ingest(fetcher)
        self.assertEqual((report.companies_ok, report.companies_failed), (2, []))
        runs = self.db.conn.execute("SELECT ok FROM fetch_runs WHERE company_id='b'").fetchall()
        self.assertEqual([r["ok"] for r in runs], [1])  # the first attempt was not logged as a failure

    def test_still_limited_after_the_retry_is_a_failure(self):
        from job_applier.pipeline import ingest as I
        self.settings = replace(self.settings, workers=2)
        fetcher = FakeFetcher({"acme": [RuntimeError("HTTP 429 a"), RuntimeError("HTTP 429 b")]})
        with mock.patch.object(I, "RETRY_COOLDOWN_SECONDS", 0), mock.patch.object(I, "RETRY_SPACING_SECONDS", 0):
            report = self.run_ingest(fetcher)
        self.assertEqual([c for c, _ in report.companies_failed], ["acme"])


class UnfetchableTests(IngestTestBase):
    def test_careers_sites_without_a_link_are_reported_not_failed(self):
        from job_applier.fetchers.browser import BrowserFallbackFetcher
        self.db.upsert_company(Company(company_id="nolink", name="Nolink", ats_type=AtsType.NONE, careers_url=""))
        self.db.upsert_company(Company(company_id="dead", name="Dead", ats_type=AtsType.NONE,
                                       careers_url="https://dead.example", link_status=LinkStatus.STALE))
        fetcher = FakeFetcher({"acme": [[mkjob("Backend Engineer")]]})
        browser = BrowserFallbackFetcher()
        with mock.patch("job_applier.pipeline.ingest.get_fetcher",
                        lambda ats: fetcher if ats == AtsType.GREENHOUSE else browser):
            report = ingest_all(self.db, self.http, self.crit, self.settings, now=NOW)
        self.assertEqual(report.companies_failed, [])
        self.assertEqual(sorted(c for c, _ in report.skipped_no_url), ["dead", "nolink"])
        self.assertTrue(any("Cannot fetch (2)" in line for line in report.summary_lines()))
