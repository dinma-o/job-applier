"""Workday 429 handling: Retry-After, adaptive per-host pacing, bounded retries, detail enrichment.

No network and no real sleeping: the pacer gets a fake clock/sleep and a fixed jitter."""

from __future__ import annotations

import json
import threading
import time
import unittest
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime
from unittest import mock

from job_applier.config import IngestSettings
from job_applier.db import Database
from job_applier.fetchers._common import HostPacer, RateLimitedError
from job_applier.fetchers.base import FetchError
from job_applier.fetchers.workday import WorkdayFetcher, pacer_for, set_pacer
from job_applier.models import AtsType, Company, Job, Stage
from job_applier.net import HttpResponse, parse_retry_after
from job_applier.pipeline import ingest as I
from job_applier.pipeline.ingest import enrich_missing, ingest_all

HOST = "wd3.myworkdayjobs.com"
LIST_URL = f"https://{HOST}/wday/cxs/acme/Careers/jobs"
NOW = datetime(2026, 12, 13, 12, 0, tzinfo=timezone.utc)


class FakeTime:
    def __init__(self) -> None:
        self.now = 1000.0
        self.sleeps: list[float] = []

    def clock(self) -> float:
        return self.now

    def sleep(self, d: float) -> None:
        self.sleeps.append(d)
        self.now += d

    def pacer(self, **kw) -> HostPacer:
        return HostPacer(sleep=self.sleep, clock=self.clock, rng=lambda: 0.0, **kw)


def r(status: int = 200, body=b"", headers=None) -> HttpResponse:
    if not isinstance(body, bytes):
        body = json.dumps(body).encode()
    return HttpResponse(status=status, url="", headers=headers or {}, body=body)


class ScriptedHttp:
    """Answers each request with the next scripted response (the last one repeats)."""

    def __init__(self, script):
        self.script = list(script)
        self.calls: list[tuple[str, str]] = []
        self.in_flight = 0
        self.max_in_flight = 0
        self._lock = threading.Lock()

    def _next(self, method, url):
        with self._lock:
            self.calls.append((method, url))
            self.in_flight += 1
            self.max_in_flight = max(self.max_in_flight, self.in_flight)
            res = self.script.pop(0) if len(self.script) > 1 else self.script[0]
        time.sleep(0.005)  # let concurrent callers overlap if nothing serialises them
        with self._lock:
            self.in_flight -= 1
        return res

    def get(self, url, *, params=None, headers=None, max_bytes=None):
        return self._next("GET", url)

    def post_json(self, url, payload, *, headers=None, max_bytes=None):
        return self._next("POST", url)


def company() -> Company:
    return Company(company_id="acme", name="Acme", ats_type=AtsType.WORKDAY,
                   ats_config={"host": HOST, "tenant": "acme", "site": "Careers"})


def page(n=2):
    return {"jobPostings": [{"title": f"Engineer {i}", "externalPath": f"/job/Remote/E-{i}_JR{i}",
                             "locationsText": "Remote", "postedOn": "Posted Today"} for i in range(n)]}


def detail_job(n=1) -> Job:
    path = f"/job/Remote/E-{n}_JR{n}"
    return Job(job_id=Job.make_id("acme", "workday", path), company_id="acme", source="workday",
               source_job_id=path, title=f"Engineer {n}", location="Remote", url=f"https://{HOST}/Careers{path}")


DETAIL_OK = {"jobPostingInfo": {"jobDescription": "<p>Build things</p>", "externalUrl": f"https://{HOST}/Careers/x"}}


class RetryAfterTests(unittest.TestCase):
    def test_parses_seconds_and_http_dates(self):
        self.assertEqual(parse_retry_after("30"), 30.0)
        self.assertIsNone(parse_retry_after("soon"))
        when = format_datetime(datetime.now(timezone.utc) + timedelta(seconds=45), usegmt=True)
        self.assertTrue(40 <= parse_retry_after(when) <= 46)

    def test_first_request_waits_for_retry_after(self):
        ft = FakeTime()
        http = ScriptedHttp([r(429, headers={"retry-after": "30"}), r(200, page(2))])
        set_pacer(http, ft.pacer())
        jobs = WorkdayFetcher().fetch(company(), http, search_terms=["x"])
        self.assertEqual(len(jobs), 2)
        self.assertEqual(len(http.calls), 2)
        self.assertGreaterEqual(sum(ft.sleeps), 30.0)

    def test_retry_after_is_capped(self):
        ft = FakeTime()
        http = ScriptedHttp([r(429, headers={"retry-after": "99999"}), r(200, page(1))])
        set_pacer(http, ft.pacer())
        WorkdayFetcher().fetch(company(), http, search_terms=["x"])
        self.assertAlmostEqual(sum(ft.sleeps), 120.0, places=3)


class PacerTests(unittest.TestCase):
    def test_delay_doubles_to_the_cap_then_narrows_on_success(self):
        ft = FakeTime()
        p = ft.pacer()
        seen = []
        for _ in range(7):
            p.rate_limited(HOST, "acme", None)
            seen.append(p.delay_for(HOST, "acme"))
        self.assertEqual(seen, [2.0, 4.0, 8.0, 16.0, 32.0, 60.0, 60.0])
        self.assertTrue(p.is_limited(HOST))
        for _ in range(30):
            p.succeeded(HOST, "acme")
        self.assertEqual(p.delay_for(HOST, "acme"), 0.0)
        self.assertFalse(p.is_limited(HOST))

    def test_jitter_widens_the_delay_but_not_past_the_cap(self):
        p = HostPacer(sleep=lambda d: None, clock=lambda: 0.0, rng=lambda: 0.999)
        p.rate_limited(HOST, "acme", None)
        self.assertAlmostEqual(p.delay_for(HOST, "acme"), 2.0 * 1.24975, places=3)
        for _ in range(10):
            p.rate_limited(HOST, "acme", None)
        self.assertEqual(p.delay_for(HOST, "acme"), 60.0)

    def test_state_is_shared_per_host_across_tenants(self):
        p = FakeTime().pacer()
        p.rate_limited(HOST, "acme", None)
        self.assertEqual(p.delay_for(HOST, "other"), 2.0)  # the host key is widened for every tenant
        self.assertEqual(p.delay_for("wd5.myworkdayjobs.com", "acme"), 0.0)  # another host is unaffected

    def test_requests_are_spaced_by_the_current_delay(self):
        ft = FakeTime()
        p = ft.pacer()
        p.rate_limited(HOST, "acme", None)
        ft.now += 100  # old penalty has expired
        with p.slot(HOST, "acme"):
            pass
        with p.slot(HOST, "acme"):
            pass
        self.assertEqual(ft.sleeps, [2.0])  # second request waits one delay after the first


class FirstRequestTests(unittest.TestCase):
    def test_persistent_429_fails_after_bounded_retries_and_time(self):
        ft = FakeTime()
        http = ScriptedHttp([r(429)])
        set_pacer(http, ft.pacer())
        with self.assertRaises(FetchError) as cm:
            WorkdayFetcher().fetch(company(), http, search_terms=["x"])
        self.assertIn("429", str(cm.exception))  # ingest's end-of-run retry pass keys on this
        self.assertEqual(len(http.calls), 6)  # 1 + 5 retries, never forever
        self.assertLessEqual(sum(ft.sleeps), 300.0)

    def test_budget_stops_retrying_early(self):
        ft = FakeTime()
        http = ScriptedHttp([r(429, headers={"retry-after": "120"})])
        set_pacer(http, ft.pacer())
        with self.assertRaises(FetchError):
            WorkdayFetcher().fetch(company(), http, search_terms=["x"])
        self.assertLessEqual(len(http.calls), 3)
        self.assertLessEqual(sum(ft.sleeps), 300.0)

    def test_mid_pagination_429_keeps_partial(self):
        ft = FakeTime()
        http = ScriptedHttp([r(200, page(20)), r(429)])
        set_pacer(http, ft.pacer())
        jobs = WorkdayFetcher().fetch(company(), http, search_terms=["x"])
        self.assertEqual(len(jobs), 20)
        self.assertTrue(jobs.partial)
        self.assertLessEqual(len(http.calls), 13)  # 1 good page + 4 attempts x (1 + 2 pacer retries)


class DetailTests(unittest.TestCase):
    def test_detail_retries_then_succeeds(self):
        ft = FakeTime()
        http = ScriptedHttp([r(429), r(200, DETAIL_OK)])
        set_pacer(http, ft.pacer())
        out = WorkdayFetcher().enrich(detail_job(), company(), http)
        self.assertEqual(out.description_text, "Build things")

    def test_persistent_429_is_a_rate_limited_error_and_the_host_trips(self):
        ft = FakeTime()
        http = ScriptedHttp([r(429)])
        set_pacer(http, ft.pacer())
        f = WorkdayFetcher()
        for n in range(4):
            with self.assertRaises(RateLimitedError):
                f.enrich(detail_job(n), company(), http)
        calls = len(http.calls)
        with self.assertRaises(RateLimitedError):  # host is cooling down: no request is made at all
            f.enrich(detail_job(9), company(), http)
        self.assertEqual(len(http.calls), calls)
        ft.now += 200  # cooldown over: tries again
        http.script = [r(200, DETAIL_OK)]
        self.assertTrue(f.enrich(detail_job(9), company(), http).description_text)

    def test_one_in_flight_per_host_once_limited(self):
        ft = FakeTime()
        http = ScriptedHttp([r(200, DETAIL_OK)])
        p = ft.pacer()
        set_pacer(http, p)
        p.rate_limited(HOST, "acme", None)
        threads = [threading.Thread(target=WorkdayFetcher().enrich, args=(detail_job(n), company(), http))
                   for n in range(6)]
        [t.start() for t in threads]
        [t.join() for t in threads]
        self.assertEqual(len(http.calls), 6)
        self.assertEqual(http.max_in_flight, 1)

    def test_default_pacer_is_created_once_per_client(self):
        http = ScriptedHttp([r(200)])
        self.assertIs(pacer_for(http), pacer_for(http))


class IngestIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.db = Database(":memory:")
        self.addCleanup(self.db.close)
        self.db.upsert_company(replace(company(), ats_type=AtsType.WORKDAY))
        self.job = detail_job()
        self.db.upsert_seen_jobs([self.job], now=NOW.isoformat())
        self.db.set_stage(self.job.job_id, Stage.PASSED_FILTER)

    def test_enrich_missing_counts_a_429_as_unavailable_and_changes_nothing(self):
        class Limited:
            ats_type = AtsType.WORKDAY

            def enrich(self, job, company, http):
                raise RateLimitedError("workday acme detail: HTTP 429")

        with mock.patch.object(I, "get_fetcher", lambda ats: Limited()), mock.patch.object(I, "_sleep", lambda d: None):
            self.assertEqual(enrich_missing(self.db, object(), now=NOW), (0, 1))
        self.assertEqual(self.db.get_job(self.job.job_id).stage, Stage.PASSED_FILTER)

    def test_enrich_missing_end_to_end_with_real_fetcher_and_fake_http(self):
        ft = FakeTime()
        http = ScriptedHttp([r(429), r(200, DETAIL_OK)])
        set_pacer(http, ft.pacer())
        self.assertEqual(enrich_missing(self.db, http, now=NOW), (1, 0))

    def test_rate_limited_details_are_reported_not_recorded_as_failures(self):
        from tests.test_pipeline import EnrichingFakeFetcher, criteria, mkjob
        db = Database(":memory:")
        self.addCleanup(db.close)
        db.upsert_company(Company(company_id="acme", name="Acme", ats_type=AtsType.GREENHOUSE))
        fetcher = EnrichingFakeFetcher({"acme": [[mkjob("Backend Engineer")]]},
                                       {"Backend Engineer": RateLimitedError("HTTP 429")})
        settings = IngestSettings(workers=2)
        with mock.patch.object(I, "get_fetcher", lambda ats: fetcher):
            report = ingest_all(db, object(), criteria(), settings, now=NOW)
        self.assertEqual((report.enriched, report.enrich_rate_limited, report.companies_failed), (0, 1, []))
        self.assertTrue(any("rate limited" in line for line in report.summary_lines()))
        self.assertEqual(db.get_job(mkjob("Backend Engineer").job_id).stage, Stage.NEW)  # unverified, retried next run

    def test_workday_company_uses_the_longer_retry_cooldown(self):
        from tests.test_pipeline import FakeFetcher, criteria
        db = Database(":memory:")
        self.addCleanup(db.close)
        for cid in ("a", "b"):
            db.upsert_company(Company(company_id=cid, name=cid, ats_type=AtsType.WORKDAY,
                                      ats_config={"host": HOST, "tenant": cid, "site": "S"}))
        fetcher = FakeFetcher({"a": [RuntimeError("HTTP 429 x"), []], "b": [[]]})
        fetcher.ats_type = AtsType.WORKDAY
        slept: list[float] = []
        with mock.patch.object(I, "get_fetcher", lambda ats: fetcher), mock.patch.object(I, "_sleep", slept.append):
            report = ingest_all(db, object(), criteria(), IngestSettings(workers=2), now=NOW)
        self.assertEqual(report.companies_failed, [])
        self.assertEqual(slept[0], I.RETRY_COOLDOWN_WORKDAY_SECONDS)
        self.assertGreater(I.RETRY_COOLDOWN_WORKDAY_SECONDS, I.RETRY_COOLDOWN_SECONDS)


if __name__ == "__main__":
    unittest.main()
