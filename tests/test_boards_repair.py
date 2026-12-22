"""Board self-healing: detection, slug guesses, the name guard, verification, overrides, safety limits, reporting.

No real network and no model call: HTTP, the fetchers' result, the search and the clock are all injected fakes.
Fake data only (Acme, Exampleton).
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import stat
import tempfile
import unittest
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from job_applier import cli, config
from job_applier.boards import detect, overrides, repair
from job_applier.boards.overrides import OverrideStore, apply_override, apply_overrides, disagreements
from job_applier.config import BoardsSettings, Settings
from job_applier.db import Database
from job_applier.fetchers.base import FetchError
from job_applier.llm import grounded
from job_applier.llm.base import LLMBudgetExceeded, LLMRateLimited
from job_applier.llm.ratelimit import RateLimiter
from job_applier.models import AtsType, Company, Criteria, Job
from job_applier.net import BlockedUrlError, HttpError, HttpResponse

FIX = Path(__file__).parent / "fixtures"
BOARDS = FIX / "boards"
NOW = datetime(2026, 12, 17, 9, 0, tzinfo=timezone.utc)


def page(name: str) -> str:
    return (BOARDS / name).read_text()


def resp(body, status=200, url="", headers=None) -> HttpResponse:
    if not isinstance(body, bytes):
        body = body.encode() if isinstance(body, str) else json.dumps(body).encode()
    return HttpResponse(status=status, url=url, headers=headers or {}, body=body)


class FakeHttp:
    """Exact-URL routes. A value is a body, an HttpResponse, an Exception, or a callable(payload)."""

    def __init__(self, routes=None):
        self.routes = dict(routes or {})
        self.calls: list[tuple[str, str]] = []

    def _answer(self, method, url, payload):
        self.calls.append((method, url))
        route = self.routes.get(url)
        if route is None:
            return resp(b"not found", 404, url)
        if isinstance(route, Exception):
            raise route
        route = route(payload) if callable(route) else route
        if isinstance(route, HttpResponse):
            return replace(route, url=route.url or url)
        return resp(route, url=url)

    def get(self, url, *, params=None, headers=None, max_bytes=None):
        return self._answer("GET", url, None)

    def post_json(self, url, payload, *, headers=None, max_bytes=None):
        return self._answer("POST", url, payload)

    def urls(self, method=None):
        return [u for m, u in self.calls if method in (None, m)]


class FakeClock:
    def __init__(self):
        self.t = 100.0
        self.sleeps: list[float] = []

    def now(self):
        return self.t

    def sleep(self, s):
        self.sleeps.append(s)
        self.t += s


class FetchRecorder:
    """Stands in for the project's fetcher: answers by (ats_type, token/tenant) and records what it was asked."""

    def __init__(self, jobs_by_type=None, default=0):
        self.jobs_by_type = jobs_by_type or {}
        self.default = default
        self.calls: list[Company] = []

    def __call__(self, probe, http):
        self.calls.append(probe)
        n = self.jobs_by_type.get(probe.ats_type, self.default)
        if isinstance(n, Exception):
            raise n
        return [object()] * n


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name)
        self.db = Database(self.dir / "jobs.db")
        self.addCleanup(self.db.close)
        self.settings = Settings(root=self.dir, boards=BoardsSettings(enabled=True))
        self.clock = FakeClock()
        self.n_runs = 0

    @property
    def store_path(self):
        return self.dir / overrides.FILE_NAME

    def add(self, cid="acme", name="Acme", url="https://acme.example.com/careers", ats=AtsType.UNKNOWN, fail=True,
            **kw):
        self.db.upsert_company(Company(company_id=cid, name=name, careers_url=url, ats_type=ats, **kw))
        if fail:
            self.db.record_fetch_run(cid, started_at=NOW.isoformat(), ok=False, error="HTTP 404")

    def add_job(self, cid):
        j = Job(Job.make_id(cid, "browser", "1"), cid, "browser", "1", "Analyst", url="https://x.example/1")
        self.db.upsert_seen_jobs([j], now=NOW.isoformat())

    def run_repair(self, http, **kw):
        kw.setdefault("fetch", FetchRecorder(default=5))
        kw.setdefault("now", lambda: NOW)
        return repair.run(self.db, self.settings, http=http, clock=self.clock.now, sleep=self.clock.sleep, **kw)

    def store(self):
        return OverrideStore(self.store_path)


# --------------------------------------------------------------------------------------- detection


class DetectionTests(unittest.TestCase):
    def one(self, text, url="https://acme.example.com/careers"):
        found = detect.detect(text, url)
        self.assertTrue(found, "nothing detected")
        return found[0]

    def test_greenhouse_iframe(self):
        d = self.one(page("careers_greenhouse_embed.html"))
        self.assertEqual((d.ats_type, d.config), (AtsType.GREENHOUSE, {"token": "acmeco"}))

    def test_lever_link_and_eu_region(self):
        d = self.one(page("careers_lever_link.html"))
        self.assertEqual((d.ats_type, d.config), (AtsType.LEVER, {"token": "acme-labs", "region": ""}))
        d = self.one("", "https://jobs.eu.lever.co/acme-eu")
        self.assertEqual(d.config, {"token": "acme-eu", "region": "eu"})

    def test_ashby_from_url_and_script(self):
        d = self.one("", "https://jobs.ashbyhq.com/acme")
        self.assertEqual((d.ats_type, d.config), (AtsType.ASHBY, {"token": "acme"}))
        d = self.one('<script src="https://jobs.ashbyhq.com/acme/embed"></script>')
        self.assertEqual(d.config, {"token": "acme"})

    def test_smartrecruiters_and_workable(self):
        d = self.one("", "https://careers.smartrecruiters.com/AcmeInc/")
        self.assertEqual((d.ats_type, d.config), (AtsType.SMARTRECRUITERS, {"token": "AcmeInc"}))
        d = self.one("", "https://apply.workable.com/acme/")
        self.assertEqual((d.ats_type, d.config), (AtsType.WORKABLE, {"token": "acme"}))
        self.assertEqual(self.one("", "https://acme.workable.com/").config, {"token": "acme"})

    def test_workday_tenant_site_wd(self):
        d = self.one(page("careers_workday_link.html"))
        self.assertEqual(d.ats_type, AtsType.WORKDAY)
        self.assertEqual(d.config, {"host": "acme.wd5.myworkdayjobs.com", "tenant": "acme", "site": "AcmeCareers"})
        d = self.one("", "https://acme.wd3.myworkdayjobs.com/wday/cxs/acme/External/jobs")
        self.assertEqual((d.config["tenant"], d.config["site"]), ("acme", "External"))

    def test_browser_vendor_and_jsonld(self):
        d = self.one(page("careers_bamboohr.html"))
        self.assertEqual((d.ats_type, d.vendor), (AtsType.OTHER_ATS, "bamboohr"))
        self.assertEqual(d.careers_url, "https://acme.bamboohr.com/careers")
        d = self.one(page("careers_jsonld.html"))
        self.assertEqual((d.ats_type, d.vendor), (AtsType.NONE, "jsonld"))

    def test_other_vendors_by_url(self):
        for url, vendor in (("https://acme.icims.com/jobs", "icims"), ("https://acme.teamtailor.com/", "teamtailor"),
                            ("https://acme.recruitee.com/", "recruitee"), ("https://acme.breezy.hr/", "breezy"),
                            ("https://acme.applytojob.com/apply", "jazzhr"), ("https://ats.rippling.com/acme/jobs", "rippling"),
                            ("https://acme.careers.hibob.com/", "hibob"), ("https://acme.jobs.personio.de/", "personio"),
                            ("https://acme.fa.us2.oraclecloud.com/hcmUI", "oracle_hcm"),
                            ("https://acme.eightfold.ai/careers", "eightfold"), ("https://acme.avature.net/careers", "avature"),
                            ("https://jobs.dayforcehcm.com/en-US/acme/CANDIDATEPORTAL", "dayforce"),
                            ("https://acme.ultipro.com/x", "ukg"), ("https://career5.successfactors.eu/career?company=acme", "successfactors")):
            self.assertEqual(self.one("", url).vendor, vendor, url)

    def test_nothing_on_a_plain_page(self):
        self.assertEqual(detect.detect(page("careers_plain.html"), "https://acme.example.com/careers"), [])

    def test_embedded_iframe_followed_once(self):
        html = '<iframe src="/embed/jobs"></iframe>'
        self.assertEqual(detect.embedded_board_url(html, "https://acme.example.com/careers"),
                         "https://acme.example.com/embed/jobs")
        self.assertEqual(detect.embedded_board_url('<iframe src="https://www.indeed.com/x"></iframe>', "https://a.example/"), "")

    def test_unsafe_tokens_are_ignored(self):
        self.assertEqual(detect.detect("", "https://boards.greenhouse.io/embed/job_board"), [])


class SlugAndNameTests(unittest.TestCase):
    def test_slug_candidates(self):
        self.assertEqual(detect.slug_candidates("Acme Robotics Inc."), ["acmerobotics", "acme-robotics", "acme"])
        c = detect.slug_candidates("Exampleton Power Generation")
        self.assertEqual(c[0], "exampletonpowergeneration")
        self.assertIn("epg", c)
        self.assertLessEqual(len(c), 6)

    def test_probe_order_is_capped(self):
        pairs = detect.probe_order(["acme", "acme-labs"], 6)
        self.assertEqual(len(pairs), 6)
        self.assertEqual(pairs[0], ("greenhouse", "acme"))
        self.assertEqual(len(detect.probe_order(["a", "b", "c"], 2)), 2)

    def test_name_guard(self):
        self.assertTrue(detect.name_matches("Acme", "ACME, Inc."))
        self.assertTrue(detect.name_matches("Acme Group", "Acme"))
        self.assertFalse(detect.name_matches("Acme", "Acme Robotics"))
        self.assertFalse(detect.name_matches("Acme", "Exampleton"))
        self.assertTrue(detect.name_matches("Exampleton Power Generation", "EPG"))

    def test_probe_rejects_other_companys_board(self):
        get = lambda url: {"name": "Acme Robotics"}
        self.assertFalse(detect.probe_board(get, "greenhouse", "acme", "Acme").ok)
        self.assertTrue(detect.probe_board(lambda u: {"name": "Acme"}, "greenhouse", "acme", "Acme").ok)
        lever = lambda u: [{"text": "Welder", "descriptionPlain": "At Exampleton we build things"}]
        self.assertFalse(detect.probe_board(lever, "lever", "acme", "Acme").ok)
        self.assertTrue(detect.probe_board(lambda u: [{"text": "Analyst", "descriptionPlain": "About Acme: we..."}],
                                           "lever", "acme", "Acme").ok)
        sr = lambda u: {"content": [{"company": {"name": "Exampleton"}}]}
        self.assertFalse(detect.probe_board(sr, "smartrecruiters", "acme", "Acme").ok)
        self.assertFalse(detect.probe_board(lambda u: None, "ashby", "acme", "Acme").ok)
        self.assertFalse(detect.probe_board(lambda u: {"jobs": []}, "ashby", "acme", "Acme").ok)

    def test_aggregators(self):
        for u in ("https://www.indeed.com/cmp/acme", "https://ca.indeed.com/x", "https://www.linkedin.com/company/a",
                  "https://www.glassdoor.ca/x", "https://www.ziprecruiter.com/", "https://www.monster.ca/",
                  "https://ca.jooble.org/", "https://www.talent.com/", "https://www.workopolis.com/",
                  "https://www.jobbank.gc.ca/"):
            self.assertTrue(detect.is_aggregator(u), u)
        self.assertFalse(detect.is_aggregator("https://boards.greenhouse.io/acme"))


# --------------------------------------------------------------------------------------- repair flow


class RepairFlowTests(Base):
    CAREERS = "https://acme.example.com/careers"

    def test_step_a_detects_verifies_and_writes_override(self):
        self.add()
        http = FakeHttp({self.CAREERS: page("careers_greenhouse_embed.html")})
        fetch = FetchRecorder({AtsType.GREENHOUSE: 14})
        rep = self.run_repair(http, fetch=fetch)
        self.assertEqual([(r.name, r.vendor, r.jobs, r.method) for r in rep.repaired],
                         [("Acme", "greenhouse", 14, "detect")])
        e = self.store().get("acme")
        self.assertEqual((e["ats_type"], e["ats_config"], e["verified_jobs"], e["method"]),
                         ("greenhouse", {"token": "acmeco"}, 14, "detect"))
        self.assertEqual(e["previous"], {"ats_type": "unknown", "ats_config": {}, "careers_url": self.CAREERS})
        self.assertEqual(fetch.calls[0].ats_type, AtsType.GREENHOUSE)
        self.assertEqual(fetch.calls[0].ats_config, {"token": "acmeco"})
        self.assertIn("now Greenhouse, 14 jobs", rep.summary_lines()[1])
        # the companies table is untouched
        self.assertEqual(self.db.get_company("acme").ats_type, AtsType.UNKNOWN)

    def test_override_file_mode_0600(self):
        self.add()
        self.run_repair(FakeHttp({self.CAREERS: page("careers_greenhouse_embed.html")}),
                        fetch=FetchRecorder(default=2))
        self.assertEqual(stat.S_IMODE(self.store_path.stat().st_mode), 0o600)
        s = self.store()
        s.set_override("x", {"ats_type": "lever"})
        self.assertEqual(stat.S_IMODE(self.store_path.stat().st_mode), 0o600)

    def test_verification_is_required(self):
        self.add()
        http = FakeHttp({self.CAREERS: page("careers_greenhouse_embed.html")})
        rep = self.run_repair(http, fetch=FetchRecorder(default=0))
        self.assertEqual(rep.repaired, [])
        self.assertIsNone(self.store().get("acme"))
        self.assertIn("0 jobs", rep.failed[0][1])
        a = self.store().data["attempts"]["acme"]
        self.assertFalse(a["ok"])
        self.assertIn("0 jobs", a["reason"])

    def test_fetcher_error_means_not_verified(self):
        self.add()
        http = FakeHttp({self.CAREERS: page("careers_greenhouse_embed.html")})
        rep = self.run_repair(http, fetch=FetchRecorder(default=FetchError("boom")))
        self.assertEqual(rep.repaired, [])
        self.assertIsNone(self.store().get("acme"))

    def test_slug_probe_adopts_matching_board(self):
        self.add(url="")
        http = FakeHttp({"https://boards-api.greenhouse.io/v1/boards/acme": {"name": "Acme Inc."}})
        fetch = FetchRecorder({AtsType.GREENHOUSE: 3})
        rep = self.run_repair(http, fetch=fetch)
        self.assertEqual(rep.repaired[0].method, "slug")
        self.assertEqual(self.store().get("acme")["ats_config"], {"token": "acme"})
        self.assertEqual(self.store().get("acme")["careers_url"], "https://boards.greenhouse.io/acme")

    def test_slug_probe_rejects_a_different_companys_board(self):
        self.add(url="")
        http = FakeHttp({"https://boards-api.greenhouse.io/v1/boards/acme": {"name": "Acme Robotics"},
                         "https://api.lever.co/v0/postings/acme?mode=json":
                             [{"text": "Welder", "descriptionPlain": "Exampleton builds things"}]})
        fetch = FetchRecorder(default=9)
        rep = self.run_repair(http, fetch=fetch)
        self.assertEqual(rep.repaired, [])
        self.assertEqual(fetch.calls, [], "the fetcher must not even run for a mismatching board")
        self.assertIsNone(self.store().get("acme"))

    def test_at_most_six_slug_probes(self):
        self.add(url="", name="Acme Robotics Inc")
        http = FakeHttp()
        self.run_repair(http)
        self.assertEqual(len(http.urls("GET")), 6)

    def test_workday_is_verified_through_its_own_post_fetcher(self):
        self.add()
        final = "https://acme.wd5.myworkdayjobs.com/en-US/AcmeCareers"
        wd = "https://acme.wd5.myworkdayjobs.com/wday/cxs/acme/AcmeCareers/jobs"
        listing = json.loads((FIX / "workday_list.json").read_text())
        listing["total"] = 3
        listing["jobPostings"] = listing["jobPostings"][:3]
        http = FakeHttp({self.CAREERS: resp(page("careers_workday_link.html"), url=final), wd: listing})
        rep = repair.run(self.db, self.settings, http=http, now=lambda: NOW, clock=self.clock.now,
                         sleep=self.clock.sleep, search_terms=["engineer"])
        self.assertEqual(http.urls("POST"), [wd], "Workday has to be checked by its CXS POST fetcher")
        e = self.store().get("acme")
        self.assertEqual(e["ats_type"], "workday")
        self.assertEqual(e["ats_config"], {"host": "acme.wd5.myworkdayjobs.com", "tenant": "acme", "site": "AcmeCareers"})
        self.assertEqual(e["verified_jobs"], 3)
        self.assertEqual(rep.repaired[0].vendor, "workday")

    def test_browser_verification_is_limited_per_run(self):
        self.add("acme", "Acme")
        self.add("beta", "Beta", url="https://beta.example.com/careers")
        self.settings.boards.max_browser_verifies = 1
        http = FakeHttp({self.CAREERS: page("careers_bamboohr.html"),
                         "https://beta.example.com/careers": page("careers_bamboohr.html")})
        fetch = FetchRecorder({AtsType.OTHER_ATS: 4})
        rep = self.run_repair(http, fetch=fetch)
        self.assertEqual(len(rep.repaired), 1)
        self.assertEqual(len(fetch.calls), 1)
        self.assertIn("limit", rep.failed[0][1])

    def test_current_source_is_not_re_adopted(self):
        self.add(ats=AtsType.GREENHOUSE, ats_config={"token": "acmeco"})
        http = FakeHttp({self.CAREERS: page("careers_greenhouse_embed.html")})
        fetch = FetchRecorder(default=9)
        rep = self.run_repair(http, fetch=fetch)
        self.assertEqual(rep.repaired, [])
        self.assertEqual(fetch.calls, [])
        self.assertIn("already", rep.failed[0][1])

    def test_once_it_serves_jobs_it_is_repaired_and_left_alone(self):
        self.add()
        http = FakeHttp({self.CAREERS: page("careers_greenhouse_embed.html")})
        self.run_repair(http, fetch=FetchRecorder(default=2))
        self.db.record_fetch_run("acme", started_at=NOW.isoformat(), ok=True, job_count=2)  # the next normal fetch works
        calls = len(http.calls)
        rep = self.run_repair(http, fetch=FetchRecorder(default=2))
        self.assertEqual(rep.candidates, 0)
        self.assertEqual(len(http.calls), calls, "a working board costs no requests")
        self.assertEqual(self.store().get_status("acme")["status"], "repaired")

    def test_an_override_that_still_fails_is_tried_again_every_day(self):
        self.add()
        http = FakeHttp({self.CAREERS: page("careers_greenhouse_embed.html")})
        self.run_repair(http, fetch=FetchRecorder(default=2))
        rep = self.run_repair(http, fetch=FetchRecorder(default=2))  # fetch_runs still say 'failed'
        self.assertEqual(rep.candidates, 1)
        self.assertIn("already", rep.failed[0][1])


# --------------------------------------------------------------------------------------- safety


class SafetyTests(Base):
    def test_aggregator_search_results_are_rejected_without_a_request(self):
        self.add(url="")
        http = FakeHttp()
        search = mock.Mock(return_value=[{"url": "https://www.indeed.com/cmp/acme/jobs", "title": ""},
                                         {"url": "https://ca.linkedin.com/company/acme", "title": ""},
                                         {"url": "https://www.glassdoor.ca/Jobs/acme", "title": ""}])
        rep = self.run_repair(http, search=search, fetch=FetchRecorder(default=5))
        search.assert_called_once_with("Acme")
        self.assertEqual(rep.repaired, [])
        self.assertFalse([u for u in http.urls() if any(a in u for a in ("indeed", "linkedin", "glassdoor"))])

    def test_page_answered_from_an_aggregator_is_discarded(self):
        self.add()
        http = FakeHttp({"https://acme.example.com/careers": resp(page("careers_greenhouse_embed.html"),
                                                                    url="https://www.indeed.com/cmp/acme")})
        rep = self.run_repair(http, fetch=FetchRecorder(default=5))
        self.assertEqual(rep.repaired, [])  # nothing is read from the aggregator, so no greenhouse detection

    def test_redirect_handler_refuses_aggregators(self):
        h = repair._NoAggregatorRedirect(False)
        with self.assertRaises(BlockedUrlError):
            h.redirect_request(mock.Mock(), None, 302, "Found", {}, "https://www.indeed.com/viewjob")

    def test_search_result_on_an_aggregator_host_is_never_requested_by_the_guard(self):
        g = repair.Guard(FakeHttp(), OverrideStore(self.store_path))
        with self.assertRaises(BlockedUrlError):
            g.get("https://www.monster.ca/jobs")

    def test_403_blocks_the_host_for_24_hours(self):
        self.add("acme", "Acme", url="https://acme.example.com/a")
        self.add("beta", "Beta", url="https://acme.example.com/b")
        http = FakeHttp({"https://acme.example.com/a": resp("no", 403)})
        self.run_repair(http, fetch=FetchRecorder(default=1))
        hits = [u for u in http.urls() if "acme.example.com" in u]
        self.assertEqual(hits, ["https://acme.example.com/a"], "the second company on that host must not be requested")
        blocked = self.store().data["blocked_hosts"]
        self.assertIn("acme.example.com", blocked)
        until = datetime.fromisoformat(blocked["acme.example.com"])
        self.assertEqual(until, NOW + timedelta(hours=24))
        # still blocked 23 hours later, allowed after 25
        s = self.store()
        self.assertTrue(s.host_blocked("acme.example.com", NOW + timedelta(hours=23)))
        self.assertFalse(s.host_blocked("acme.example.com", NOW + timedelta(hours=25)))

    def test_429_and_cloudflare_also_block(self):
        for status, headers, body in ((429, {}, "slow down"), (503, {"server": "cloudflare"}, "<title>Just a moment...</title>")):
            with self.subTest(status=status):
                store = OverrideStore(self.dir / f"o{status}.json")
                http = FakeHttp({"https://x.example.com/c": resp(body, status, headers=headers)})
                g = repair.Guard(http, store, now=lambda: NOW)
                g.get("https://x.example.com/c")
                self.assertTrue(store.host_blocked("x.example.com", NOW))
                with self.assertRaises(HttpError):
                    g.get("https://x.example.com/other")
                self.assertEqual(len(http.calls), 1)

    def test_global_throttle_one_request_per_second(self):
        store = OverrideStore(self.store_path)
        g = repair.Guard(FakeHttp(), store, clock=self.clock.now, sleep=self.clock.sleep, min_interval=1.0)
        times = []
        for u in ("https://a.example/1", "https://b.example/2", "https://c.example/3"):
            g.get(u)
            times.append(self.clock.t)
        self.assertEqual(self.clock.sleeps, [1.0, 1.0])
        self.assertTrue(all(b - a >= 1.0 for a, b in zip(times, times[1:])))

    def test_request_cap_stops_the_run_and_leaves_the_company_for_next_time(self):
        for i in range(5):
            self.add(f"c{i}", f"Company{i}", url=f"https://c{i}.example.com/careers")
        self.settings.boards.max_requests = 4
        self.settings.boards.max_slug_probes = 2
        http = FakeHttp()
        rep = self.run_repair(http)
        self.assertEqual(len(http.calls), 4)
        self.assertTrue(rep.capped)
        self.assertEqual(rep.requests, 4)
        attempts = self.store().data["attempts"]
        self.assertLess(len(attempts), 5)
        # the company being worked on when the cap hit was not marked as attempted
        self.assertEqual(rep.attempted, len(attempts) + 1)

    def test_repair_never_raises(self):
        self.add()
        broken = SimpleNamespace(list_companies=mock.Mock(side_effect=RuntimeError("db gone")),
                                 empty_fetch_streaks=lambda n: [], path=self.dir / "jobs.db")
        rep = repair.run(broken, self.settings, http=FakeHttp(), now=lambda: NOW)
        self.assertTrue(rep.error)
        self.assertEqual(rep.summary_lines(), [f"Board repair skipped: {rep.error}"])
        rep = repair.run(self.db, self.settings, http=FakeHttp(), store=SimpleNamespace())  # junk store
        self.assertTrue(rep.error)
        rep = repair.run(SimpleNamespace(path=":memory:"), self.settings, http=FakeHttp())
        self.assertTrue(rep.error)

    def test_one_company_failing_does_not_stop_the_others(self):
        self.add("a1", "Alpha", url="https://alpha.example.com/c")
        self.add("b1", "Beta", url="https://beta.example.com/c")
        http = FakeHttp({"https://beta.example.com/c": page("careers_greenhouse_embed.html")})
        real = repair.Repairer.step_detect

        def flaky(self, c, notes):
            if c.company_id == "a1":
                raise RuntimeError("bug")
            return real(self, c, notes)

        with mock.patch.object(repair.Repairer, "step_detect", flaky):
            rep = self.run_repair(http, fetch=FetchRecorder(default=3))
        self.assertEqual([r.name for r in rep.repaired], ["Beta"])
        self.assertIn(("Alpha", "internal error RuntimeError"), rep.failed)

    def test_unwritable_store_does_not_raise(self):
        s = OverrideStore(self.dir / "sub" / "x.json")
        (self.dir / "sub").write_text("a file, not a folder")
        self.assertFalse(s.save())

    def test_damaged_file_reads_as_empty(self):
        self.store_path.write_text("{not json")
        self.assertEqual(self.store().overrides, {})
        self.store_path.write_text('["a list"]')
        self.assertEqual(self.store().overrides, {})


# --------------------------------------------------------------------------------------- candidates


class CandidateTests(Base):
    def cands(self, **kw):
        return repair.find_candidates(self.db, self.store(), self.settings, NOW, **kw)

    def test_every_company_gets_a_status_and_only_unresolved_are_candidates(self):
        self.add("failing", "Failing Co", ats=AtsType.GREENHOUSE, ats_config={"token": "x"})
        self.add("empty", "Empty Co", ats=AtsType.LEVER, fail=False)
        for _ in range(3):
            self.db.record_fetch_run("empty", started_at=NOW.isoformat(), ok=True, job_count=0, error="empty")
        self.add("unk", "Unknown Co", fail=False)  # never fetched
        self.add("nourl", "No Url Co", url="", ats=AtsType.GREENHOUSE, fail=False)
        self.add("fine", "Fine Co", ats=AtsType.GREENHOUSE, fail=False)
        self.db.record_fetch_run("fine", started_at=NOW.isoformat(), ok=True, job_count=12)
        self.add("browser", "Working Browser Co", ats=AtsType.NONE, fail=False)
        self.db.record_fetch_run("browser", started_at=NOW.isoformat(), ok=True, job_count=7)
        s = self.store()
        got = {c.company.company_id: c.reasons for c in repair.refresh_statuses(self.db, s, self.settings, NOW)}
        self.assertEqual(set(got), {"failing", "empty", "unk", "nourl"})
        self.assertIn("fetch error", got["failing"])
        self.assertIn("3 empty fetch(es) in a row", got["empty"])
        self.assertIn("never fetched", got["unk"])
        self.assertIn("no careers URL", got["nourl"])
        st = {cid: s.get_status(cid) for cid in ("failing", "empty", "unk", "nourl", "fine", "browser")}
        self.assertEqual({k: v["status"] for k, v in st.items()},
                         {"failing": "unresolved", "empty": "unresolved", "unk": "unresolved", "nourl": "unresolved",
                          "fine": "confirmed", "browser": "confirmed"})
        self.assertEqual((st["fine"]["ats_type"], st["fine"]["source"], st["fine"]["last_job_count"], st["fine"]["method"]),
                         ("greenhouse", "acme.example.com", 12, "fetch"))
        self.assertEqual(st["fine"]["last_checked"], NOW.isoformat())

    def test_order_is_oldest_attempted_first_then_had_jobs_priority_name(self):
        self.add("zed", "Zed")
        self.add("amy", "Amy")
        self.add("bob", "Bob")
        self.add("cat", "Cat", priority="P1")
        self.add("dan", "Dan")
        self.add_job("zed")
        s = self.store()
        s.add_priority(["Bob"])
        s.record_attempt("amy", ok=False, at="2026-12-15T00:00:00+00:00")
        s.record_attempt("dan", ok=False, at="2026-12-16T00:00:00+00:00")
        s.save()
        self.assertEqual([c.company.company_id for c in self.cands()], ["zed", "bob", "cat", "amy", "dan"])

    def test_no_retry_window_for_detection_and_slugs(self):
        self.add()
        s = self.store()
        s.record_attempt("acme", ok=False, reason="x", at=NOW.isoformat())
        s.save()
        self.assertEqual(len(self.cands()), 1)

    def test_company_flag_picks_one_even_if_it_works(self):
        self.add(fail=False)
        self.db.record_fetch_run("acme", started_at=NOW.isoformat(), ok=True, job_count=3)
        self.assertEqual([c.reasons for c in self.cands(only="ACME")], [["requested"]])
        self.assertEqual(self.cands(only="nobody"), [])

    def test_all_unresolved_companies_are_tried_every_day_with_no_cap(self):
        for i in range(30):
            self.add(f"c{i:02d}", f"Company{i:02d}", url=f"https://c{i}.example.com/careers")
        self.add("ok1", "Works Fine", fail=False)
        self.db.record_fetch_run("ok1", started_at=NOW.isoformat(), ok=True, job_count=4)
        self.settings.boards.max_slug_probes = 0
        self.settings.boards.repair_search = False
        http = FakeHttp()
        for day in range(2):
            n_before = len(http.calls)
            rep = self.run_repair(http, now=lambda d=day: NOW + timedelta(days=d))
            self.assertEqual((rep.candidates, rep.attempted), (30, 30))
            self.assertEqual(len(http.calls) - n_before, 30, "one careers-page GET each, none for the working company")
        self.assertFalse([u for u in http.urls() if "ok1" in u or "works" in u])
        self.assertEqual(rep.counts, {"confirmed": 1, "repaired_today": 0, "no_openings": 0, "unresolved": 30})

    def test_limit_flag(self):
        for i in range(5):
            self.add(f"c{i}", f"Company{i}", url="")
        self.settings.boards.repair_search = False
        self.assertEqual(self.run_repair(FakeHttp(), limit=1).attempted, 1)

    def test_wall_clock_cap_resumes_oldest_attempted_first(self):
        for i in range(6):
            self.add(f"c{i}", f"Company{i}", url=f"https://c{i}.example.com/careers")
        self.settings.boards.max_slug_probes = 0
        self.settings.boards.repair_search = False
        self.settings.boards.max_minutes = 3 / 60  # three fake seconds
        http = FakeHttp()
        rep = self.run_repair(http)
        self.assertTrue(rep.timed_out)
        self.assertTrue(0 < rep.attempted < 6)
        done = sorted(self.store().data["attempts"])
        self.assertTrue(0 < len(done) < 6)  # the company in progress when time ran out is NOT marked attempted
        n = len(http.calls)
        self.settings.boards.max_minutes = 25
        self.run_repair(http)
        second = [u.split("//")[1].split(".")[0] for u in http.urls()[n:]]
        todo = [f"c{i}" for i in range(6) if f"c{i}" not in done]
        # the companies the first run never finished come first; the ones it finished come last
        self.assertEqual(second[:len(todo)], todo)
        self.assertEqual(second[len(todo):], done)
        self.assertIn("time cap", "\n".join(rep.summary_lines()))

    def test_status_counts_and_persistence(self):
        self.add("a", "A")
        self.add("b", "B", fail=False)
        self.db.record_fetch_run("b", started_at=NOW.isoformat(), ok=True, job_count=2)
        self.settings.boards.repair_search = False
        self.run_repair(FakeHttp())
        again = self.store()  # a fresh object reads what was saved
        self.assertEqual(again.get_status("a")["status"], "unresolved")
        self.assertEqual(again.get_status("b")["status"], "confirmed")
        self.assertEqual(set(again.get_status("b")), {"ats_type", "source", "last_checked", "last_job_count", "method", "status"})
        self.assertEqual(stat.S_IMODE(self.store_path.stat().st_mode), 0o600)
        self.assertEqual(repair.status_counts(again, {"a", "b"}), {"confirmed": 1, "repaired_today": 0, "no_openings": 0, "unresolved": 1})


class NoOpeningsTests(Base):
    CAREERS = "https://acme.example.com/careers"

    def confirmed_then_empty(self, empties):
        self.add(ats=AtsType.GREENHOUSE, ats_config={"token": "acmeco"}, fail=False)
        self.db.record_fetch_run("acme", started_at=NOW.isoformat(), ok=True, job_count=5)
        repair.run(self.db, self.settings, dry_run=False, http=FakeHttp(), now=lambda: NOW, sleep=self.clock.sleep, clock=self.clock.now)
        self.assertEqual(self.store().get_status("acme")["status"], "confirmed")
        for _ in range(empties):
            self.db.record_fetch_run("acme", started_at=NOW.isoformat(), ok=True, job_count=0, error="empty")

    def test_two_empty_runs_change_nothing(self):
        self.confirmed_then_empty(2)
        http = FakeHttp()
        rep = self.run_repair(http)
        self.assertEqual((rep.candidates, len(http.calls)), (0, 0))
        self.assertEqual(self.store().get_status("acme")["status"], "confirmed")

    def test_three_empty_runs_and_same_board_still_serving_is_no_openings(self):
        self.confirmed_then_empty(3)
        http = FakeHttp({self.CAREERS: page("careers_greenhouse_embed.html")})
        search = mock.Mock(return_value=[])
        fetch = FetchRecorder(default=9)
        rep = self.run_repair(http, search=search, fetch=fetch)
        self.assertEqual(rep.no_openings, ["Acme"])
        self.assertEqual(self.store().get_status("acme")["status"], "no_openings")
        search.assert_not_called()
        self.assertEqual(fetch.calls, [])
        self.assertIn("1 no openings", "\n".join(rep.summary_lines()))
        # it stays quiet afterwards: no candidate, no request, no search
        n = len(http.calls)
        rep = self.run_repair(http, search=search)
        self.assertEqual((rep.candidates, len(http.calls)), (0, n))
        search.assert_not_called()
        # and it flips back as soon as the board posts a job
        self.db.record_fetch_run("acme", started_at=NOW.isoformat(), ok=True, job_count=1)
        self.run_repair(http)
        self.assertEqual(self.store().get_status("acme")["status"], "confirmed")

    def test_empty_board_with_a_plain_careers_page_is_checked_through_its_endpoint(self):
        self.confirmed_then_empty(3)
        http = FakeHttp({self.CAREERS: page("careers_plain.html"),
                         "https://boards-api.greenhouse.io/v1/boards/acmeco": {"name": "Acme"}})
        rep = self.run_repair(http)
        self.assertEqual(rep.no_openings, ["Acme"])

    def test_board_that_no_longer_answers_becomes_unresolved_and_is_repaired_normally(self):
        self.confirmed_then_empty(3)
        http = FakeHttp({self.CAREERS: page("careers_lever_link.html"),
                         "https://api.lever.co/v0/postings/acme-labs?mode=json":
                             [{"text": "Analyst", "descriptionPlain": "Acme builds anvils"}]})
        rep = self.run_repair(http, fetch=FetchRecorder({AtsType.LEVER: 3}))
        self.assertEqual(rep.no_openings, [])
        self.assertEqual([r.vendor for r in rep.repaired], ["lever"])
        self.assertEqual(self.store().get_status("acme")["status"], "repaired")


# --------------------------------------------------------------------------------------- search


class SearchTests(Base):
    def test_search_cap_per_day(self):
        for i in range(3):
            self.add(f"c{i}", f"Company{i}", url="")
        self.settings.boards.max_searches_per_day = 2
        search = mock.Mock(return_value=[])
        rep = self.run_repair(FakeHttp(), search=search)
        self.assertEqual((search.call_count, rep.searches), (2, 2))
        self.assertEqual(self.store().data["searches"], {"date": "2026-12-17", "count": 2})
        self.run_repair(FakeHttp(), search=search)  # same day: cap used up, the third company is not searched either
        self.assertEqual(search.call_count, 2)

    def test_same_company_is_not_searched_twice_within_search_retry_days(self):
        self.add(url="")
        search = mock.Mock(return_value=[])
        for day, expected in ((0, 1), (1, 1), (2, 1), (3, 2)):
            self.run_repair(FakeHttp(), search=search, now=lambda d=day: NOW + timedelta(days=d))
            self.assertEqual(search.call_count, expected, f"day {day}")

    def test_search_only_for_companies_unresolved_after_a_and_b(self):
        self.add("hit", "Acme", url="")
        self.add("miss", "Exampleton", url="")
        http = FakeHttp({"https://boards-api.greenhouse.io/v1/boards/acme": {"name": "Acme"}})
        search = mock.Mock(return_value=[])
        self.run_repair(http, search=search, fetch=FetchRecorder(default=2))
        search.assert_called_once_with("Exampleton")

    def test_search_toggle_off(self):
        self.add(url="")
        self.settings.boards.repair_search = False
        search = mock.Mock(return_value=[])
        self.run_repair(FakeHttp(), search=search)
        search.assert_not_called()

    def test_llm_budget_or_rate_limit_skips_search_silently_for_the_rest_of_the_run(self):
        for err in (LLMBudgetExceeded("used up"), LLMRateLimited("slow down")):
            with self.subTest(err=type(err).__name__):
                self.db.conn.execute("DELETE FROM companies")
                self.store_path.unlink(missing_ok=True)
                self.add("a", "Alpha", url="")
                self.add("b", "Beta", url="")
                search = mock.Mock(side_effect=err)
                rep = self.run_repair(FakeHttp(), search=search)
                self.assertEqual(search.call_count, 1, "no more searches once the budget is hit")
                self.assertEqual(rep.repaired, [])
                self.assertFalse(any("search" in why for _n, why in rep.failed), rep.failed)

    def test_search_result_goes_through_step_a_and_the_name_guard(self):
        self.add(url="")
        home = "https://careers.acme-example.com/"
        http = FakeHttp({home: page("careers_lever_link.html"),
                         "https://api.lever.co/v0/postings/acme-labs?mode=json":
                             [{"text": "Analyst", "descriptionPlain": "Acme builds anvils"}]})
        fetch = FetchRecorder({AtsType.LEVER: 6})
        rep = self.run_repair(http, search=lambda name: [{"url": home, "title": "Acme careers"}], fetch=fetch)
        self.assertEqual(rep.repaired[0].method, "search")
        self.assertEqual(self.store().get("acme")["ats_config"], {"token": "acme-labs", "region": ""})

    def test_search_result_of_a_different_company_is_refused(self):
        self.add(url="")
        home = "https://careers.acme-example.com/"
        http = FakeHttp({home: page("careers_lever_link.html"),
                         "https://api.lever.co/v0/postings/acme-labs?mode=json":
                             [{"text": "Analyst", "descriptionPlain": "Exampleton builds anvils"}]})
        fetch = FetchRecorder(default=6)
        rep = self.run_repair(http, search=lambda name: [{"url": home}], fetch=fetch)
        self.assertEqual(rep.repaired, [])
        self.assertEqual(fetch.calls, [])


class GroundedSearchTests(unittest.TestCase):
    URL = "https://generativelanguage.googleapis.com/v1beta/models/gemini-test:generateContent"

    def make(self, http, limiter, **kw):
        ps = config.ProviderSettings(model="gemini-test", api_key_env="FAKE_GEMINI_KEY_FOR_TESTS")
        return grounded.GroundedSearch(ps, limiter, http=http, sleep=lambda s: None, **kw)

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        env = mock.patch.dict(os.environ, {"FAKE_GEMINI_KEY_FOR_TESTS": "test-key"})
        env.start()
        self.addCleanup(env.stop)
        self.limiter = RateLimiter(0, 1, Path(self.tmp.name) / "budget.json")

    @staticmethod
    def strings(obj):
        if isinstance(obj, str):
            yield obj
        elif isinstance(obj, dict):
            for v in obj.values():
                yield from GroundedSearchTests.strings(v)
        elif isinstance(obj, list):
            for v in obj:
                yield from GroundedSearchTests.strings(v)

    def test_query_contains_only_the_company_name_and_fixed_wording(self):
        sent = []
        answer = {"candidates": [{"content": {"parts": [{"text": "https://careers.acme.example/\n"}]},
                                  "groundingMetadata": {"groundingChunks": [{"web": {"uri": "https://vertexaisearch.example/redirect/1",
                                                                                      "title": "acme.example"}}]}}]}

        def handler(payload):
            sent.append(payload)
            return answer

        out = self.make(FakeHttp({self.URL: handler}), self.limiter)("Acme")
        self.assertEqual([r["url"] for r in out], ["https://careers.acme.example/", "https://acme.example"])
        payload = sent[0]
        self.assertEqual(payload["tools"], [{"google_search": {}}])
        texts = set(self.strings({k: v for k, v in payload.items() if k != "tools"})) - {"user", "text"}
        self.assertEqual(texts, {grounded.SYSTEM,
                                 "Official careers page URL for the company Acme (company domain or its ATS host, not job aggregators)"})

    def test_counts_against_the_budget(self):
        http = FakeHttp({self.URL: {"candidates": [{"content": {"parts": [{"text": "https://a.example/"}]}}]}})
        s = self.make(http, self.limiter)
        s("Acme")
        with self.assertRaises(LLMBudgetExceeded):
            s("Exampleton")
        self.assertEqual(len(http.calls), 1)
        self.assertEqual(json.loads((Path(self.tmp.name) / "budget.json").read_text())["count"], 1)

    def test_rate_limit_retries_are_bounded(self):
        clock = FakeClock()
        limiter = RateLimiter(0, 100, Path(self.tmp.name) / "b2.json")
        http = FakeHttp({self.URL: resp("slow", 429, headers={"retry-after": "30"})})
        s = self.make(http, limiter, max_retry_seconds=50.0)
        s._clock, s._sleep = clock.now, clock.sleep
        from job_applier.llm.base import LLMRateLimited

        with self.assertRaises(LLMRateLimited):
            s("Acme")
        self.assertLessEqual(len(http.calls), 3)
        self.assertLessEqual(sum(clock.sleeps), 50.0)

    def test_missing_key_is_unavailable(self):
        from job_applier.llm.base import LLMUnavailable

        with mock.patch.dict(os.environ, {"FAKE_GEMINI_KEY_FOR_TESTS": ""}):
            with self.assertRaises(LLMUnavailable):
                self.make(FakeHttp(), self.limiter)("Acme")

    def test_make_search_needs_gemini_and_cloud_permission(self):
        s = Settings(root=Path(self.tmp.name))
        s.llm.provider = "fake"
        self.assertIsNone(grounded.make_search(s))
        s.llm.provider, s.llm.allow_cloud_providers = "gemini", False
        self.assertIsNone(grounded.make_search(s))


# --------------------------------------------------------------------------------------- dry run


class DryRunTests(Base):
    def test_dry_run_is_network_free_and_writes_nothing(self):
        self.add()
        self.add("beta", "Beta Labs", url="")
        with mock.patch.object(repair, "make_http", side_effect=AssertionError("network client built")), \
             mock.patch("socket.getaddrinfo", side_effect=AssertionError("DNS lookup")), \
             mock.patch("urllib.request.OpenerDirector.open", side_effect=AssertionError("request")):
            rep = repair.run(self.db, self.settings, dry_run=True, now=lambda: NOW)
        self.assertEqual(rep.candidates, 2)
        text = "\n".join(rep.plan)
        self.assertIn("A: GET https://acme.example.com/careers", text)
        self.assertIn("greenhouse/acme", text)
        self.assertIn("A: no careers URL, skipped", text)
        self.assertIn("C: model web search", text)
        self.assertFalse(self.store_path.exists())

    def test_cli_dry_run_command(self):
        self.add()
        ctx = SimpleNamespace(db=self.db, settings=self.settings, criteria=lambda: Criteria(),
                              args=SimpleNamespace(boards_cmd="repair", dry_run=True, limit=None, company=None))
        out = io.StringIO()
        with mock.patch.object(repair, "make_http", side_effect=AssertionError), contextlib.redirect_stdout(out):
            self.assertEqual(cli.cmd_boards(ctx), 0)
        self.assertIn("Dry run: no network", out.getvalue())
        self.assertIn("Acme [acme]", out.getvalue())


# --------------------------------------------------------------------------------------- overrides in the fetch layer


class OverrideTests(Base):
    def setUp(self):
        super().setUp()
        self.add(fail=False)
        s = self.store()
        s.set_override("acme", {"ats_type": "greenhouse", "ats_config": {"token": "acmeco"}, "careers_url": "",
                                "found_at": "2026-12-17T08:00:00+00:00", "method": "detect", "verified_jobs": 14,
                                "vendor": "greenhouse",
                                "previous": {"ats_type": "unknown", "ats_config": {}, "careers_url": "https://acme.example.com/careers"}})

    def test_override_wins_over_the_row_in_memory_only(self):
        got = apply_overrides(self.db, self.db.list_companies())[0]
        self.assertEqual((got.ats_type, got.ats_config), (AtsType.GREENHOUSE, {"token": "acmeco"}))
        self.assertEqual(got.careers_url, "https://acme.example.com/careers")
        self.assertEqual(self.db.get_company("acme").ats_type, AtsType.UNKNOWN)

    def test_survives_a_sheet_reimport_and_flags_a_newer_sheet_edit(self):
        c = self.db.get_company("acme")
        self.db.upsert_company(replace(c, careers_url="https://acme.example.com/jobs-new", ats_type=AtsType.LEVER,
                                       ats_config={"token": "acme-sheet"}))
        got = apply_overrides(self.db, self.db.list_companies())[0]
        self.assertEqual((got.ats_type, got.ats_config), (AtsType.GREENHOUSE, {"token": "acmeco"}))  # override kept
        notes = disagreements(self.db.get_company("acme"), self.store().get("acme"))
        self.assertTrue(any("ats_type" in n and "lever" in n for n in notes), notes)
        listing = "\n".join(repair.format_list(self.db, self.store()))
        self.assertIn("NOTE: the sheet now has ats_type 'lever'", listing)
        self.assertIn("Acme [acme]: Greenhouse", listing)

    def test_no_note_when_the_sheet_still_has_the_replaced_value(self):
        self.assertEqual(disagreements(self.db.get_company("acme"), self.store().get("acme")), [])

    def test_override_changes_what_ingest_fetches(self):
        from job_applier.config import IngestSettings
        from job_applier.pipeline.ingest import ingest_all

        url = "https://boards-api.greenhouse.io/v1/boards/acmeco/jobs?content=true"
        http = FakeHttp({url: (FIX / "greenhouse_jobs.json").read_text()})
        rep = ingest_all(self.db, http, Criteria(), IngestSettings(workers=1), now=NOW)
        self.assertIn(url, http.urls())
        self.assertEqual(rep.companies_failed, [])
        self.assertGreater(self.db.last_successful_job_count("acme"), 0)

    def test_forget_restores_the_sheet_value(self):
        ctx = SimpleNamespace(db=self.db, settings=self.settings, args=SimpleNamespace(boards_cmd="forget", company="Acme"))
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(cli.cmd_boards(ctx), 0)
        self.assertIn("override removed", out.getvalue())
        self.assertIsNone(self.store().get("acme"))
        self.assertEqual(apply_overrides(self.db, self.db.list_companies())[0].ats_type, AtsType.UNKNOWN)
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(cli.cmd_boards(ctx), 1)  # nothing left to forget

    def test_forget_clears_the_retry_record_so_it_can_be_retried(self):
        s = self.store()
        s.record_attempt("acme", ok=True, reason="repaired")
        s.save()
        s.forget("acme")
        self.assertNotIn("acme", self.store().data["attempts"])

    def test_malformed_entry_is_ignored(self):
        c = self.db.get_company("acme")
        self.assertEqual(apply_override(c, {"ats_type": "bogus"}), c)
        self.assertEqual(apply_override(c, None), c)

    def test_list_command(self):
        ctx = SimpleNamespace(db=self.db, settings=self.settings, args=SimpleNamespace(boards_cmd="list"))
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(cli.cmd_boards(ctx), 0)
        self.assertIn("Overrides (1):", out.getvalue())
        self.assertIn("14 jobs", out.getvalue())


# --------------------------------------------------------------------------------------- import


class ImportTests(Base):
    def setUp(self):
        super().setUp()
        self.add("acme", "Acme", fail=False)
        self.add("exampleton", "Exampleton", ats=AtsType.NONE, fail=False)
        self.add("wrong", "Wrongname Inc", fail=False)

    def run_import(self, trust=False, fetch=None, http=None):
        return repair.import_csv(self.db, self.settings, BOARDS / "research_boards.csv", trust=trust,
                                 fetch=fetch or FetchRecorder(default=4), now=lambda: NOW,
                                 http=http or FakeHttp({
                                     "https://boards-api.greenhouse.io/v1/boards/acmeco": {"name": "Acme"},
                                     "https://api.lever.co/v0/postings/exampleton?mode=json":
                                         [{"text": "Analyst", "descriptionPlain": "Exampleton is hiring"}],
                                     "https://api.ashbyhq.com/posting-api/job-board/someoneelse":
                                         {"jobs": [{"title": "X", "descriptionPlain": "Other Company is hiring"}]}}),
                                 clock=self.clock.now, sleep=self.clock.sleep)

    def test_only_verified_high_med_rows_are_imported_and_verified(self):
        fetch = FetchRecorder(default=4)
        rep = self.run_import(fetch=fetch)
        self.assertEqual((rep.rows, rep.imported, rep.skipped_unverified, rep.no_company, rep.name_mismatch),
                         (6, 2, 2, 1, 1))
        s = self.store()
        self.assertEqual(s.get("acme")["ats_config"], {"token": "acmeco"})
        self.assertEqual(s.get("exampleton")["ats_type"], "lever")
        self.assertEqual(s.get("exampleton")["method"], "import")
        self.assertIsNone(s.get("wrong"))
        self.assertEqual(len(fetch.calls), 2, "each imported row is still verified through the fetcher")
        self.assertEqual({"acme", "exampleton"} & {n.lower() for n in s.priority_keys()}, {"acme", "exampleton"})

    def test_import_whose_fetch_finds_nothing_is_not_written(self):
        rep = self.run_import(fetch=FetchRecorder(default=0))
        self.assertEqual(rep.imported, 0)
        self.assertEqual(rep.failed_verify, 2)
        self.assertEqual(self.store().overrides, {})

    def test_trust_skips_the_fetcher_but_not_the_name_check(self):
        fetch = FetchRecorder(default=0)
        rep = self.run_import(trust=True, fetch=fetch)
        self.assertEqual((rep.imported, rep.name_mismatch), (2, 1))
        self.assertEqual(fetch.calls, [])
        self.assertEqual(self.store().get("acme")["method"], "import-trusted")
        self.assertEqual(self.store().get("acme")["verified_jobs"], 4)

    def test_import_command_prints_counts(self):
        ctx = SimpleNamespace(db=self.db, settings=self.settings, criteria=lambda: Criteria(),
                              args=SimpleNamespace(boards_cmd="import", file=str(BOARDS / "research_boards.csv"), trust=False))
        out = io.StringIO()
        with mock.patch.object(repair, "make_http", return_value=FakeHttp()), contextlib.redirect_stdout(out):
            self.assertEqual(cli.cmd_boards(ctx), 0)
        self.assertIn("Import: 6 row(s)", out.getvalue())


# --------------------------------------------------------------------------------------- daily hook and reports


class DailyHookTests(Base):
    def ctx(self):
        return SimpleNamespace(db=self.db, settings=self.settings, criteria=lambda: Criteria(workday_search_terms=["eng"]),
                               http=lambda: FakeHttp(), args=SimpleNamespace(score_limit=None))

    def test_cmd_daily_calls_the_hook_after_fetch(self):
        order = []
        with mock.patch.object(cli, "_run_fetch", side_effect=lambda c: order.append("fetch") or SimpleNamespace(
                summary_lines=lambda: [], canary_warnings=[])), \
             mock.patch.object(cli, "_network_ok", return_value=True), \
             mock.patch.object(cli, "_run_board_repair", side_effect=lambda c, e=None: order.append("boards")) as hook, \
             mock.patch.object(cli, "_run_liveness", side_effect=lambda c: order.append("live") or SimpleNamespace(summary_lines=lambda: [])), \
             mock.patch.object(cli, "_run_score", return_value=SimpleNamespace(stopped_reason="")), \
             mock.patch.object(cli, "_print_score_report"), mock.patch.object(cli, "_run_sync"), \
             mock.patch.object(cli, "_run_digest"), mock.patch.object(cli, "_run_dashboard"), \
             mock.patch.object(cli, "_notify_iphone"), contextlib.redirect_stdout(io.StringIO()):
            cli.cmd_daily(self.ctx())
        hook.assert_called_once()
        self.assertEqual(order[:3], ["fetch", "boards", "live"])

    def test_hook_swallows_failures(self):
        out = io.StringIO()
        with mock.patch.object(repair, "run", side_effect=RuntimeError("boom")), contextlib.redirect_stdout(out):
            self.assertIsNone(cli._run_board_repair(self.ctx(), []))
        self.assertIn("Board repair skipped: RuntimeError", out.getvalue())
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertIsNone(cli._run_board_repair(SimpleNamespace(), []))  # a context with nothing in it

    def test_hook_does_nothing_when_disabled(self):
        self.settings.boards.enabled = False
        with mock.patch.object(repair, "run") as run:
            cli._run_board_repair(self.ctx(), [])
        run.assert_not_called()

    def test_hook_runs_repair_with_workday_terms_then_fetches_only_repaired_companies(self):
        report = repair.RepairReport(candidates=1, attempted=1, repaired=[repair.Repaired("acme", "Acme", "greenhouse", 14, "detect")])
        with mock.patch.object(repair, "run", return_value=report) as run, \
             mock.patch("job_applier.pipeline.ingest.ingest_all") as ingest, contextlib.redirect_stdout(io.StringIO()) as out:
            cli._run_board_repair(self.ctx(), [])
        self.assertEqual(run.call_args.kwargs["search_terms"], ["eng"])
        self.assertEqual(ingest.call_args.kwargs["company_ids"], ["acme"])
        self.assertIn("Acme: now Greenhouse, 14 jobs", out.getvalue())

    def test_default_settings_ship_enabled(self):
        root = Path(__file__).resolve().parents[1]
        s = config.load_settings(root)
        self.assertTrue(s.boards.enabled)
        self.assertEqual((s.boards.max_searches_per_day, s.boards.search_retry_days, s.boards.max_requests,
                          s.boards.max_minutes, s.boards.block_hours), (40, 3, 1500, 25, 24))
        self.assertTrue(s.boards.repair_search)


class ReportTests(Base):
    def test_digest_and_dashboard_sections(self):
        from job_applier import dashboard, digest

        self.add("acme", "Acme", url="https://acme.example.com/careers")
        self.add("beta", "Beta", url="")  # stays unresolved
        self.add("gamma", "Gamma", fail=False)
        self.db.record_fetch_run("gamma", started_at=NOW.isoformat(), ok=True, job_count=3)
        self.settings.boards.max_slug_probes = 0
        self.settings.boards.repair_search = False
        http = FakeHttp({"https://acme.example.com/careers": page("careers_greenhouse_embed.html")})
        rep = self.run_repair(http, fetch=FetchRecorder(default=14))
        self.assertIn("Boards: 1 confirmed, 1 repaired today, 0 no openings, 1 unresolved", rep.summary_lines())
        text = digest.build_digest(self.db, since=repair_since(self.store(), "acme"), today="2026-12-17")
        self.assertIn("## Boards", text)
        self.assertIn("- 1 confirmed, 1 repaired today, 0 no openings, 1 unresolved", text)
        self.assertIn("- Acme: now Greenhouse, 14 jobs", text)
        html, _d = dashboard.build_dashboard_html(self.db, now=datetime.now(timezone.utc))
        self.assertIn("1 confirmed, 1 repaired today", html)
        self.assertNotIn("Beta", text)  # counts only for the unresolved
        later = digest.build_digest(self.db, since="2999-01-01T00:00:00+00:00", today="2999-01-01")
        self.assertIn("0 repaired today", later)
        self.assertNotIn("Acme: now", later)

    def test_boards_list_counts_by_status_and_ats(self):
        self.add("acme", "Acme", url="")
        self.add("gamma", "Gamma", ats=AtsType.GREENHOUSE, fail=False)
        self.db.record_fetch_run("gamma", started_at=NOW.isoformat(), ok=True, job_count=3)
        self.settings.boards.repair_search = False
        self.run_repair(FakeHttp())
        out = "\n".join(repair.format_list(self.db, self.store()))
        self.assertIn("Board status of 2 companies: 1 confirmed, 1 unresolved", out)
        self.assertIn("By ATS:", out)
        self.assertIn("greenhouse 1", out)
        self.assertIn("Unresolved (1):", out)
        self.assertIn("Acme [acme]", out)

    def test_in_memory_database_has_no_sections(self):
        mem = Database(":memory:")
        self.addCleanup(mem.close)
        self.assertEqual(repair.report_sections(mem, ""), [])


def repair_since(store, cid):
    """A 'since' just before the company's override was written."""
    found = datetime.fromisoformat(store.get(cid)["found_at"])
    return (found - timedelta(seconds=5)).isoformat()


if __name__ == "__main__":
    unittest.main()
