"""Fetcher tests: fixture -> Job mapping, config validation and error handling.

No network: ``FakeHttp`` stands in for ``net.HttpClient`` and serves
``net.HttpResponse`` objects built from the files in tests/fixtures (trimmed
real API responses).
"""

from __future__ import annotations

import json
import unittest
from dataclasses import replace
from datetime import date
from pathlib import Path
from typing import Any, Callable

from job_applier.fetchers.ashby import AshbyFetcher
from job_applier.fetchers.base import FetchError
from job_applier.fetchers.greenhouse import GreenhouseFetcher
from job_applier.fetchers.browser import BrowserFallbackFetcher
from job_applier.fetchers.jsonld import MAX_FOLLOWED_LINKS, JsonLdFetcher
from job_applier.fetchers.lever import LeverFetcher
from job_applier.fetchers.registry import SUPPORTED, get_fetcher
from job_applier.fetchers.systems import TYPES as SYSTEM_TYPES
from job_applier.fetchers.workday import MAX_PAGES, PAGE_SIZE, WorkdayFetcher, parse_posted_on
from job_applier.models import AtsType, Company, Job, Remote
from job_applier.net import HttpError, HttpResponse

FIXTURES = Path(__file__).parent / "fixtures"


def fixture(name: str) -> bytes:
    return (FIXTURES / name).read_bytes()


def fixture_json(name: str) -> Any:
    return json.loads(fixture(name))


def resp(body: bytes | str | Any, status: int = 200, url: str = "") -> HttpResponse:
    if not isinstance(body, bytes):
        body = body.encode() if isinstance(body, str) else json.dumps(body).encode()
    return HttpResponse(status=status, url=url, headers={}, body=body)


class FakeHttp:
    """Routes exact URLs to a response, or to a callable(payload) for POSTs."""

    def __init__(self, routes: dict[str, Any] | None = None):
        self.routes = routes or {}
        self.calls: list[tuple[str, str, Any, dict | None, int | None]] = []

    def _answer(self, method: str, url: str, payload: Any, headers, max_bytes) -> HttpResponse:
        self.calls.append((method, url, payload, headers, max_bytes))
        route = self.routes.get(url)
        if route is None:
            return resp(b"not found", 404, url)
        if isinstance(route, Exception):
            raise route
        result = route(payload) if callable(route) else route
        if isinstance(result, HttpResponse):
            return replace(result, url=result.url or url)
        return resp(result, url=url)

    def get(self, url, *, params=None, headers=None, max_bytes=None):
        return self._answer("GET", url, None, headers, max_bytes)

    def post_json(self, url, payload, *, headers=None, max_bytes=None):
        return self._answer("POST", url, payload, headers, max_bytes)

    def urls(self, method: str | None = None) -> list[str]:
        return [c[1] for c in self.calls if method is None or c[0] == method]


def company(ats: AtsType, **config: str) -> Company:
    return Company(company_id="acme", name="Acme", ats_type=ats, ats_config=config)


def no_tags(text: str) -> bool:
    return "<" not in text and "&lt;" not in text


class GreenhouseTests(unittest.TestCase):
    URL = "https://boards-api.greenhouse.io/v1/boards/acme/jobs?content=true"

    def test_maps_fixture(self):
        http = FakeHttp({self.URL: fixture("greenhouse_jobs.json")})
        jobs = GreenhouseFetcher().fetch(company(AtsType.GREENHOUSE, token="acme"), http, search_terms=[])
        raw = fixture_json("greenhouse_jobs.json")["jobs"]
        self.assertEqual(len(jobs), len(raw))
        j, r = jobs[0], raw[0]
        self.assertEqual(j.job_id, f"acme:greenhouse:{r['id']}")
        self.assertEqual(j.source, "greenhouse")
        self.assertEqual(j.source_job_id, str(r["id"]))
        self.assertEqual(j.title, r["title"])
        self.assertEqual(j.location, r["location"]["name"])
        self.assertEqual(j.url, r["absolute_url"])
        self.assertEqual(j.apply_url, r["absolute_url"])
        self.assertEqual(j.posted_at, r["first_published"])
        self.assertEqual(j.department, r["departments"][0]["name"])
        self.assertTrue(j.description_text)
        self.assertTrue(no_tags(j.description_text), j.description_text)

    def test_remote_inferred_from_location(self):
        http = FakeHttp({self.URL: fixture("greenhouse_jobs.json")})
        jobs = GreenhouseFetcher().fetch(company(AtsType.GREENHOUSE, token="acme"), http, search_terms=[])
        self.assertEqual(jobs[-1].location, "US-SF, US-Seattle, US-West-Remote")
        self.assertEqual(jobs[-1].remote, Remote.REMOTE)
        self.assertEqual(jobs[1].remote, Remote.UNKNOWN)

    def test_posted_at_falls_back_to_updated_at(self):
        data = {"jobs": [{"id": 1, "title": "Dev", "updated_at": "2026-01-02T00:00:00Z", "location": {}}]}
        http = FakeHttp({self.URL: data})
        (job,) = GreenhouseFetcher().fetch(company(AtsType.GREENHOUSE, token="acme"), http, search_terms=[])
        self.assertEqual(job.posted_at, "2026-01-02T00:00:00Z")

    def test_empty_board_is_empty_list(self):
        http = FakeHttp({self.URL: {"jobs": [], "meta": {"total": 0}}})
        self.assertEqual(GreenhouseFetcher().fetch(company(AtsType.GREENHOUSE, token="acme"), http, search_terms=[]), [])

    def test_bad_shape_is_fetch_error(self):
        http = FakeHttp({self.URL: {"unexpected": True}})
        with self.assertRaises(FetchError):
            GreenhouseFetcher().fetch(company(AtsType.GREENHOUSE, token="acme"), http, search_terms=[])


class LeverTests(unittest.TestCase):
    URL = "https://api.lever.co/v0/postings/acme?mode=json"

    def fetch(self, **config: str) -> tuple[list[Job], FakeHttp]:
        http = FakeHttp(
            {self.URL: fixture("lever_postings.json"), self.URL.replace("api.lever.co", "api.eu.lever.co"): fixture("lever_postings.json")}
        )
        cfg = {"token": "acme", **config}
        return LeverFetcher().fetch(company(AtsType.LEVER, **cfg), http, search_terms=[]), http

    def test_maps_fixture(self):
        jobs, _ = self.fetch()
        raw = fixture_json("lever_postings.json")
        self.assertEqual(len(jobs), len(raw))
        j, r = jobs[0], raw[0]
        self.assertEqual(j.job_id, f"acme:lever:{r['id']}")
        self.assertEqual(j.title, r["text"])
        self.assertEqual(j.url, r["hostedUrl"])
        self.assertEqual(j.apply_url, r["applyUrl"])
        self.assertEqual(j.department, r["categories"]["team"])
        self.assertEqual(j.employment_type, r["categories"]["commitment"])
        self.assertIn("New York, NY", j.location)
        self.assertTrue(no_tags(j.description_text))

    def test_workplace_type_mapping(self):
        jobs, _ = self.fetch()
        self.assertEqual([j.remote for j in jobs], [Remote.HYBRID, Remote.REMOTE, Remote.ONSITE])

    def test_description_includes_lists_and_additional(self):
        jobs, _ = self.fetch()
        raw = fixture_json("lever_postings.json")[0]
        text = jobs[0].description_text
        self.assertTrue(text.startswith(raw["descriptionPlain"][:40]))
        self.assertIn(f"{raw['lists'][0]['text']}:", text)
        self.assertIn(raw["additionalPlain"][:30], text)

    def test_epoch_ms_to_iso_utc(self):
        jobs, _ = self.fetch()
        ms = fixture_json("lever_postings.json")[0]["createdAt"]
        self.assertEqual(jobs[0].posted_at[:4], "2026")
        self.assertTrue(jobs[0].posted_at.endswith("+00:00"))
        from datetime import datetime, timezone

        self.assertEqual(datetime.fromisoformat(jobs[0].posted_at), datetime.fromtimestamp(ms / 1000, tz=timezone.utc).replace(microsecond=0))

    def test_known_epoch(self):
        data = [{"id": "x", "text": "Dev", "createdAt": 1700000000000, "categories": {}}]
        http = FakeHttp({self.URL: data})
        (job,) = LeverFetcher().fetch(company(AtsType.LEVER, token="acme"), http, search_terms=[])
        self.assertEqual(job.posted_at, "2023-11-14T22:13:20+00:00")

    def test_eu_region_uses_eu_host(self):
        _, http = self.fetch(region="eu")
        self.assertEqual(http.urls(), ["https://api.eu.lever.co/v0/postings/acme?mode=json"])

    def test_default_region_uses_us_host(self):
        _, http = self.fetch()
        self.assertEqual(http.urls(), [self.URL])

    def test_unknown_region_rejected(self):
        with self.assertRaises(FetchError):
            self.fetch(region="evil.example.com/")

    def test_object_instead_of_list_is_fetch_error(self):
        http = FakeHttp({self.URL: {"jobs": []}})
        with self.assertRaises(FetchError):
            LeverFetcher().fetch(company(AtsType.LEVER, token="acme"), http, search_terms=[])


class AshbyTests(unittest.TestCase):
    URL = "https://api.ashbyhq.com/posting-api/job-board/acme"

    def test_maps_fixture(self):
        http = FakeHttp({self.URL: fixture("ashby_board.json")})
        jobs = AshbyFetcher().fetch(company(AtsType.ASHBY, token="acme"), http, search_terms=[])
        raw = fixture_json("ashby_board.json")["jobs"]
        self.assertEqual(len(jobs), len(raw))
        j, r = jobs[0], raw[0]
        self.assertEqual(j.job_id, f"acme:ashby:{r['id']}")
        self.assertEqual(j.title, r["title"].strip())  # live titles can carry stray spaces
        self.assertEqual(j.url, r["jobUrl"])
        self.assertEqual(j.apply_url, r["applyUrl"])
        self.assertEqual(j.posted_at, r["publishedAt"])
        self.assertEqual(j.employment_type, r["employmentType"])
        self.assertEqual(j.department, r["department"])
        self.assertTrue(j.description_text)
        self.assertTrue(no_tags(j.description_text))

    def test_workplace_type_beats_is_remote(self):
        # Live data: isRemote is true even for Hybrid postings, so workplaceType wins.
        http = FakeHttp({self.URL: fixture("ashby_board.json")})
        jobs = AshbyFetcher().fetch(company(AtsType.ASHBY, token="acme"), http, search_terms=[])
        raw = fixture_json("ashby_board.json")["jobs"]
        self.assertEqual((raw[0]["workplaceType"], raw[0]["isRemote"]), ("Hybrid", True))
        self.assertEqual([j.remote for j in jobs], [Remote.HYBRID, Remote.REMOTE, Remote.ONSITE])

    def test_is_remote_fallback_when_no_workplace_type(self):
        data = {"jobs": [{"id": "1", "title": "Dev", "isRemote": True, "location": "Anywhere"}]}
        http = FakeHttp({self.URL: data})
        (job,) = AshbyFetcher().fetch(company(AtsType.ASHBY, token="acme"), http, search_terms=[])
        self.assertEqual(job.remote, Remote.REMOTE)

    def test_unlisted_jobs_skipped(self):
        data = fixture_json("ashby_board.json")
        data["jobs"][1]["isListed"] = False
        http = FakeHttp({self.URL: data})
        jobs = AshbyFetcher().fetch(company(AtsType.ASHBY, token="acme"), http, search_terms=[])
        self.assertEqual(len(jobs), len(data["jobs"]) - 1)
        self.assertNotIn(data["jobs"][1]["id"], [j.source_job_id for j in jobs])

    def test_html_description_fallback(self):
        data = {"jobs": [{"id": "1", "title": "Dev", "descriptionHtml": "<p>Hello <b>world</b></p>"}]}
        http = FakeHttp({self.URL: data})
        (job,) = AshbyFetcher().fetch(company(AtsType.ASHBY, token="acme"), http, search_terms=[])
        self.assertEqual(job.description_text, "Hello world")


def workday_company(**over: str) -> Company:
    cfg = {"host": "acme.wd5.myworkdayjobs.com", "tenant": "acme", "site": "Careers", **over}
    return company(AtsType.WORKDAY, **cfg)


WD_LIST_URL = "https://acme.wd5.myworkdayjobs.com/wday/cxs/acme/Careers/jobs"


def posting(n: int, prefix: str = "p") -> dict:
    return {
        "title": f"Engineer {prefix}{n}",
        "externalPath": f"/job/Remote/Engineer-{prefix}{n}_JR{n}",
        "locationsText": "Remote",
        "postedOn": "Posted Today",
        "bulletFields": [f"JR{n}"],
    }


class WorkdayTests(unittest.TestCase):
    def test_maps_list_fixture(self):
        http = FakeHttp({WD_LIST_URL: fixture("workday_list.json")})
        jobs = WorkdayFetcher().fetch(workday_company(), http, search_terms=["x"])
        raw = fixture_json("workday_list.json")["jobPostings"]
        self.assertEqual(len(jobs), len(raw))
        j, r = jobs[0], raw[0]
        self.assertEqual(j.job_id, f"acme:workday:{r['externalPath']}")
        self.assertEqual(j.source_job_id, r["externalPath"])
        self.assertEqual(j.title, r["title"])
        self.assertEqual(j.location, r["locationsText"])
        self.assertEqual(j.url, f"https://acme.wd5.myworkdayjobs.com/Careers{r['externalPath']}")
        self.assertEqual(j.description_text, "")
        self.assertRegex(j.posted_at, r"^\d{4}-\d{2}-\d{2}$")

    def test_request_shape(self):
        http = FakeHttp({WD_LIST_URL: {"total": 0, "jobPostings": []}})
        WorkdayFetcher().fetch(workday_company(), http, search_terms=["software engineer"])
        (method, url, payload, _, _) = http.calls[0]
        self.assertEqual((method, url), ("POST", WD_LIST_URL))
        self.assertEqual(payload, {"appliedFacets": {}, "limit": 20, "offset": 0, "searchText": "software engineer"})

    def test_empty_search_terms_runs_one_blank_search(self):
        http = FakeHttp({WD_LIST_URL: {"total": 0, "jobPostings": []}})
        WorkdayFetcher().fetch(workday_company(), http, search_terms=[])
        self.assertEqual([c[2]["searchText"] for c in http.calls], [""])

    def test_pagination_stops_on_short_page(self):
        pages = {0: [posting(i) for i in range(20)], 20: [posting(i) for i in range(20, 27)]}
        http = FakeHttp({WD_LIST_URL: lambda p: {"total": 27 if p["offset"] == 0 else 0, "jobPostings": pages.get(p["offset"], [])}})
        jobs = WorkdayFetcher().fetch(workday_company(), http, search_terms=["a"])
        self.assertEqual(len(jobs), 27)
        self.assertEqual([c[2]["offset"] for c in http.calls], [0, 20])
        self.assertTrue(all(c[2]["limit"] == PAGE_SIZE == 20 for c in http.calls))

    def test_page_cap(self):
        # A board that always returns full pages must stop at MAX_PAGES per term.
        http = FakeHttp({WD_LIST_URL: lambda p: {"jobPostings": [posting(p["offset"] + i) for i in range(20)]}})
        jobs = WorkdayFetcher().fetch(workday_company(), http, search_terms=["a"])
        self.assertEqual(MAX_PAGES, 10)
        self.assertEqual(len(http.calls), MAX_PAGES)
        self.assertEqual(len(jobs), MAX_PAGES * PAGE_SIZE)

    def test_terms_searched_separately_and_deduped(self):
        by_term = {"a": [posting(1), posting(2)], "b": [posting(2), posting(3)]}
        http = FakeHttp({WD_LIST_URL: lambda p: {"jobPostings": by_term[p["searchText"]]}})
        jobs = WorkdayFetcher().fetch(workday_company(), http, search_terms=["a", "b"])
        self.assertEqual([c[2]["searchText"] for c in http.calls], ["a", "b"])
        self.assertEqual(len(jobs), 3)
        self.assertEqual(len({j.job_id for j in jobs}), 3)

    def test_http_error_mid_pagination_keeps_the_pages_read_and_is_partial(self):
        def handler(p):
            return {"jobPostings": [posting(i) for i in range(20)]} if p["offset"] == 0 else resp(b"", 500)

        http = FakeHttp({WD_LIST_URL: handler})
        jobs = WorkdayFetcher().fetch(workday_company(), http, search_terms=["a"])
        self.assertEqual(len(jobs), 20)
        self.assertTrue(jobs.partial)  # ingest must not close anything based on this list

    def test_error_on_the_first_page_is_still_a_fetch_error(self):
        http = FakeHttp({WD_LIST_URL: resp(b"", 500)})
        with self.assertRaises(FetchError):
            WorkdayFetcher().fetch(workday_company(), http, search_terms=["a"])

    def test_one_failing_search_term_keeps_the_others_and_marks_partial(self):
        def handler(p):
            return resp(b"", 429) if p["searchText"] == "b" else {"jobPostings": [posting(1), posting(2)]}

        http = FakeHttp({WD_LIST_URL: handler})
        jobs = WorkdayFetcher().fetch(workday_company(), http, search_terms=["a", "b"])
        self.assertEqual(len(jobs), 2)
        self.assertTrue(jobs.partial)

    def test_canada_facet_is_used_when_the_tenant_has_one(self):
        facets = [{"facetParameter": "locationMainGroup", "values": [
            {"facetParameter": "locationCountry", "descriptor": "Location Country",
             "values": [{"descriptor": "United States", "id": "us1"}, {"descriptor": "Canada", "id": "ca1"}]}]}]

        def handler(p):
            if p["appliedFacets"]:
                return {"jobPostings": [posting(i) for i in range(3)], "facets": facets}
            return {"jobPostings": [posting(99)], "facets": facets}

        http = FakeHttp({WD_LIST_URL: handler})
        jobs = WorkdayFetcher().fetch(workday_company(), http, search_terms=["a", "b", "c"])
        applied = [c[2]["appliedFacets"] for c in http.calls]
        self.assertEqual(applied, [{}, {"locationCountry": ["ca1"]}])  # one probe, one Canada query: no per-term searches
        self.assertEqual(len(jobs), 3)
        self.assertFalse(jobs.partial)

    def test_no_country_facet_falls_back_to_search_terms(self):
        http = FakeHttp({WD_LIST_URL: {"jobPostings": [posting(1)], "facets": [{"facetParameter": "jobFamilyGroup", "values": []}]}})
        WorkdayFetcher().fetch(workday_company(), http, search_terms=["a", "b"])
        self.assertEqual([c[2]["searchText"] for c in http.calls], ["a", "b"])

    def test_unsafe_external_path_skipped(self):
        bad = {"title": "X", "externalPath": "/job/../../etc?x=1", "locationsText": "", "postedOn": ""}
        http = FakeHttp({WD_LIST_URL: {"jobPostings": [bad, posting(1)]}})
        jobs = WorkdayFetcher().fetch(workday_company(), http, search_terms=["a"])
        self.assertEqual(len(jobs), 1)

    def test_enrich_maps_detail(self):
        detail = fixture_json("workday_detail.json")["jobPostingInfo"]
        job = Job(
            job_id="acme:workday:/job/x", company_id="acme", source="workday", source_job_id="/job/Armenia-Yerevan/Soft_JR1",
            title="Software Engineering Intern", location="2 Locations", url="https://old", posted_at="2026-11-01",
        )
        detail_url = "https://acme.wd5.myworkdayjobs.com/wday/cxs/acme/Careers/job/Armenia-Yerevan/Soft_JR1"
        http = FakeHttp({detail_url: fixture("workday_detail.json")})
        out = WorkdayFetcher().enrich(job, workday_company(), http)
        self.assertEqual(out.url, detail["externalUrl"])
        self.assertEqual(out.apply_url, detail["externalUrl"])
        self.assertEqual(out.employment_type, detail["timeType"])
        self.assertEqual(out.posted_at, detail["startDate"])
        self.assertTrue(out.description_text)
        self.assertTrue(no_tags(out.description_text))
        self.assertIn("Armenia", out.location)
        self.assertEqual(job.description_text, "")  # original untouched
        self.assertEqual(http.calls[0][3], {"Accept": "application/json"})

    def test_enrich_http_error_and_bad_path(self):
        job = Job(job_id="i", company_id="acme", source="workday", source_job_id="/job/a/b", title="t")
        with self.assertRaises(FetchError):
            WorkdayFetcher().enrich(job, workday_company(), FakeHttp())  # 404
        evil = replace(job, source_job_id="/job/../../admin")
        with self.assertRaises(FetchError):
            WorkdayFetcher().enrich(evil, workday_company(), FakeHttp())

    def test_relative_date_parsing(self):
        today = date(2026, 11, 30)
        cases = {
            "Posted Today": "2026-11-30",
            "Posted Yesterday": "2026-11-29",
            "Posted 3 Days Ago": "2026-11-27",
            "Posted 1 Day Ago": "2026-11-29",
            "Posted 30+ Days Ago": "2026-10-31",
            "posted 7 days ago": "2026-11-23",
            "": "",
            "Something else": "",
        }
        for text, expected in cases.items():
            with self.subTest(text=text):
                self.assertEqual(parse_posted_on(text, today), expected)

    def test_host_validation(self):
        http = FakeHttp()
        for host in ["evil.com", "acme.myworkdayjobs.com.evil.com", "localhost", "", "a b.myworkdayjobs.com",
                     "acme.wd5.myworkdayjobs.com/x", "user@acme.example"]:
            with self.subTest(host=host), self.assertRaises(FetchError):
                WorkdayFetcher().fetch(workday_company(host=host), http, search_terms=[])
        self.assertEqual(http.calls, [])

    def test_workdaysite_host_allowed(self):
        http = FakeHttp({"https://wd3.myworkdaysite.com/wday/cxs/t/s/jobs": {"jobPostings": []}})
        c = workday_company(host="wd3.myworkdaysite.com", tenant="t", site="s")
        self.assertEqual(WorkdayFetcher().fetch(c, http, search_terms=[]), [])


class JsonLdTests(unittest.TestCase):
    BASE = "https://www.example.com"
    LISTING = BASE + "/careers"

    def co(self, url: str | None = None) -> Company:
        return Company(company_id="acme", name="Acme", ats_type=AtsType.NONE, resolved_url=url or self.LISTING)

    @staticmethod
    def page(*blocks: Any, raw: list[str] | None = None) -> str:
        scripts = [f'<script type="application/ld+json">{json.dumps(b)}</script>' for b in blocks]
        scripts += [f'<script type="application/ld+json">{r}</script>' for r in raw or []]
        return "<html><head>" + "".join(scripts) + "</head><body></body></html>"

    def test_job_page_fixture(self):
        http = FakeHttp({self.LISTING: fixture("jsonld_job.html")})
        (job,) = JsonLdFetcher().fetch(self.co(), http, search_terms=[])
        self.assertEqual(job.job_id, "acme:jsonld:JR2030226")
        self.assertEqual(job.source, "jsonld")
        self.assertEqual(job.title, "Software Engineering Intern")
        self.assertEqual(job.location, "Armenia, Yerevan, Armenia")
        self.assertEqual(job.posted_at, "2026-11-23")
        self.assertEqual(job.employment_type, "FULL_TIME")
        self.assertEqual(job.url, self.LISTING)  # no url in the posting: page URL
        self.assertTrue(job.description_text)
        self.assertTrue(no_tags(job.description_text))
        self.assertEqual(http.calls[0][4], 3 * 1024 * 1024)  # max_bytes cap

    def test_listing_follows_job_links(self):
        data_eng = self.page({"@graph": [{"@type": "WebPage"}, {
            "@type": ["JobPosting"], "title": "Data Engineer", "url": "/careers/openings/data-engineer",
            "jobLocationType": "TELECOMMUTE", "identifier": "DE-1", "employmentType": ["FULL_TIME", "CONTRACTOR"],
            "datePosted": "2026-11-20", "description": "<p>Pipelines</p>",
            "jobLocation": [{"address": {"addressLocality": "Toronto", "addressRegion": "ON", "addressCountry": {"name": "Canada"}}},
                            {"address": {"addressLocality": "Remote"}}],
        }]})
        http = FakeHttp({
            self.LISTING: fixture("jsonld_listing.html"),
            self.BASE + "/careers/jobs/backend-engineer-intern": fixture("jsonld_job.html"),
            self.BASE + "/careers/openings/data-engineer?ref=list": data_eng,
            # /careers/jobs/frontend-developer is a 404: tolerated
        })
        jobs = JsonLdFetcher().fetch(self.co(), http, search_terms=[])
        self.assertEqual(sorted(http.urls()), sorted([
            self.LISTING,
            self.BASE + "/careers/jobs/backend-engineer-intern",
            self.BASE + "/careers/jobs/frontend-developer",
            self.BASE + "/careers/openings/data-engineer?ref=list",
        ]))
        by_id = {j.source_job_id: j for j in jobs}
        self.assertEqual(set(by_id), {"JR2030226", "DE-1"})
        de = by_id["DE-1"]
        self.assertEqual(de.remote, Remote.REMOTE)
        self.assertEqual(de.location, "Toronto, ON, Canada; Remote")
        self.assertEqual(de.employment_type, "FULL_TIME, CONTRACTOR")
        self.assertEqual(de.url, self.BASE + "/careers/openings/data-engineer")
        self.assertEqual(de.description_text, "Pipelines")
        # the posting without its own url falls back to the page it was found on
        self.assertEqual(by_id["JR2030226"].url, self.BASE + "/careers/jobs/backend-engineer-intern")

    def test_no_follow_when_listing_has_postings(self):
        page = self.page({"@type": "JobPosting", "title": "A"}) + '<a href="/careers/jobs/x">x</a>'
        http = FakeHttp({self.LISTING: page})
        jobs = JsonLdFetcher().fetch(self.co(), http, search_terms=[])
        self.assertEqual(len(jobs), 1)
        self.assertEqual(len(http.calls), 1)

    def test_list_root_graph_and_invalid_blocks(self):
        page = self.page(
            [{"@type": "JobPosting", "title": "Root A", "identifier": {"@type": "PropertyValue", "value": 42}}, {"@type": "Organization"}],
            {"@context": "https://schema.org", "@graph": [{"@type": "JobPosting", "title": "Graph B", "url": "https://www.example.com/j/b"}]},
            raw=["{not json", ""],
        )
        http = FakeHttp({self.LISTING: page})
        jobs = JsonLdFetcher().fetch(self.co(), http, search_terms=[])
        self.assertEqual([j.title for j in jobs], ["Root A", "Graph B"])
        self.assertEqual(jobs[0].source_job_id, "42")
        # no identifier: stable hash of url + title
        self.assertRegex(jobs[1].source_job_id, r"^[0-9a-f]{16}$")
        again = JsonLdFetcher().fetch(self.co(), http, search_terms=[])
        self.assertEqual(jobs[1].job_id, again[1].job_id)

    def test_tolerates_missing_fields_and_skips_untitled(self):
        page = self.page({"@type": "JobPosting", "title": "Bare"}, {"@type": "JobPosting"})
        http = FakeHttp({self.LISTING: page})
        (job,) = JsonLdFetcher().fetch(self.co(), http, search_terms=[])
        self.assertEqual((job.location, job.posted_at, job.description_text, job.remote), ("", "", "", Remote.UNKNOWN))

    def test_link_filtering_rules(self):
        links = ["/careers/jobs/ok", "/careers/jobs/ok#frag", "https://evil.example.org/careers/jobs/x",
                 "mailto:a@b.c?x=job", "javascript:job()", "/about", "/careers", "ftp://www.example.com/jobs/f"]
        page = "<html><body>" + "".join(f'<a href="{h}">l</a>' for h in links) + "</body></html>"
        http = FakeHttp({self.LISTING: page, self.BASE + "/careers/jobs/ok": self.page({"@type": "JobPosting", "title": "Ok"})})
        jobs = JsonLdFetcher().fetch(self.co(), http, search_terms=[])
        self.assertEqual([j.title for j in jobs], ["Ok"])
        self.assertEqual(http.urls(), [self.LISTING, self.BASE + "/careers/jobs/ok"])

    def test_follows_at_most_30_links(self):
        page = "".join(f'<a href="/jobs/{i}">j</a>' for i in range(50))
        http = FakeHttp({self.LISTING: page, **{f"{self.BASE}/jobs/{i}": self.page({"@type": "JobPosting", "title": f"T{i}"}) for i in range(50)}})
        jobs = JsonLdFetcher().fetch(self.co(), http, search_terms=[])
        self.assertEqual(MAX_FOLLOWED_LINKS, 30)
        self.assertEqual(len(http.calls), 1 + 30)
        self.assertEqual(len(jobs), 30)

    def test_all_followed_links_failing_is_fetch_error(self):
        page = '<a href="/jobs/1">a</a><a href="/jobs/2">b</a>'
        http = FakeHttp({self.LISTING: page})  # job pages 404
        with self.assertRaises(FetchError):
            JsonLdFetcher().fetch(self.co(), http, search_terms=[])

    def test_page_without_postings_or_links_is_empty(self):
        http = FakeHttp({self.LISTING: "<html><body>Hi</body></html>"})
        self.assertEqual(JsonLdFetcher().fetch(self.co(), http, search_terms=[]), [])

    def test_uses_careers_url_fallback_and_rejects_missing_or_bad_scheme(self):
        c = Company(company_id="acme", name="Acme", ats_type=AtsType.NONE, careers_url=self.LISTING)
        self.assertEqual(JsonLdFetcher().fetch(c, FakeHttp({self.LISTING: "<html></html>"}), search_terms=[]), [])
        for url in ("", "file:///etc/passwd", "ftp://x.com/jobs"):
            with self.subTest(url=url), self.assertRaises(FetchError):
                JsonLdFetcher().fetch(Company(company_id="a", name="A", resolved_url=url), FakeHttp(), search_terms=[])

    def test_listing_http_error_is_fetch_error(self):
        for fake in (FakeHttp(), FakeHttp({self.LISTING: HttpError("boom")})):
            with self.subTest(), self.assertRaises(FetchError):
                JsonLdFetcher().fetch(self.co(), fake, search_terms=[])


class ValidationAndErrorTests(unittest.TestCase):
    FETCHERS = [
        (GreenhouseFetcher(), AtsType.GREENHOUSE),
        (LeverFetcher(), AtsType.LEVER),
        (AshbyFetcher(), AtsType.ASHBY),
    ]

    def test_invalid_or_missing_token_rejected_without_request(self):
        bad = ["", "a/b", "a b", "../x", "a?x=1", "a#b", "x" * 101, "a\nb", "..", "."]
        for fetcher, ats in self.FETCHERS:
            for token in bad:
                http = FakeHttp()
                with self.subTest(ats=ats, token=token), self.assertRaises(FetchError):
                    fetcher.fetch(company(ats, token=token), http, search_terms=[])
                self.assertEqual(http.calls, [])
            with self.assertRaises(FetchError):
                fetcher.fetch(company(ats), FakeHttp(), search_terms=[])

    def test_workday_tenant_and_site_validated(self):
        for key in ("tenant", "site"):
            for bad in ("", "a/b", "../x", "a?b"):
                with self.subTest(key=key, bad=bad), self.assertRaises(FetchError):
                    WorkdayFetcher().fetch(workday_company(**{key: bad}), FakeHttp(), search_terms=[])

    def test_http_errors_and_bad_json_are_fetch_errors(self):
        urls = {
            AtsType.GREENHOUSE: GreenhouseTests.URL,
            AtsType.LEVER: LeverTests.URL,
            AtsType.ASHBY: AshbyTests.URL,
        }
        for fetcher, ats in self.FETCHERS:
            cases = {
                "404": resp(b"nope", 404),
                "500": resp(b"err", 500),
                "html": resp(b"<html>not json</html>"),
                "network": HttpError("connection reset"),
            }
            for name, answer in cases.items():
                with self.subTest(ats=ats, case=name), self.assertRaises(FetchError):
                    fetcher.fetch(company(ats, token="acme"), FakeHttp({urls[ats]: answer}), search_terms=[])

    def test_workday_http_errors(self):
        for answer in (resp(b"x", 400), resp(b"x", 500), resp(b"<html>"), HttpError("down")):
            with self.assertRaises(FetchError):
                WorkdayFetcher().fetch(workday_company(), FakeHttp({WD_LIST_URL: answer}), search_terms=["a"])


class RegistryTests(unittest.TestCase):
    def test_supported_set(self):
        self.assertEqual(
            SUPPORTED,
            frozenset({AtsType.GREENHOUSE, AtsType.LEVER, AtsType.ASHBY, AtsType.WORKDAY, AtsType.NONE, AtsType.OTHER_ATS,
                   AtsType.SMARTRECRUITERS, AtsType.WORKABLE, AtsType.UNKNOWN}) | SYSTEM_TYPES,  # A117
        )

    def test_get_fetcher(self):
        self.assertIsInstance(get_fetcher(AtsType.GREENHOUSE), GreenhouseFetcher)
        self.assertIsInstance(get_fetcher(AtsType.LEVER), LeverFetcher)
        self.assertIsInstance(get_fetcher(AtsType.ASHBY), AshbyFetcher)
        self.assertIsInstance(get_fetcher(AtsType.WORKDAY), WorkdayFetcher)
        self.assertIsInstance(get_fetcher(AtsType.NONE), BrowserFallbackFetcher)  # JSON-LD first, then a rendered page
        for ats in (AtsType.UNKNOWN, AtsType.OTHER_ATS):
            self.assertIsInstance(get_fetcher(ats), BrowserFallbackFetcher)  # rendered-page fallback
        self.assertEqual(type(get_fetcher(AtsType.SMARTRECRUITERS)).__name__, "SmartRecruitersFetcher")  # native APIs
        self.assertEqual(type(get_fetcher(AtsType.WORKABLE)).__name__, "WorkableFetcher")

    def test_fetcher_ats_type_matches_and_enrichers_are_the_expected_ones(self):
        for ats in SUPPORTED:
            self.assertEqual(get_fetcher(ats).ats_type, ats)
            # Workday downloads detail documents; the rendered-page fetchers download posting pages
            # Amazon and Dayforce lists carry the full description (A117), so they need no detail read
            no_detail = (AtsType.GREENHOUSE, AtsType.LEVER, AtsType.ASHBY, AtsType.AMAZON, AtsType.DAYFORCE)
            self.assertEqual(hasattr(get_fetcher(ats), "enrich"), ats not in no_detail)


if __name__ == "__main__":
    unittest.main()
