"""Phenom People fetcher tests: recorded (trimmed) /widgets responses, no network."""

from __future__ import annotations

import json
import unittest
from dataclasses import replace
from pathlib import Path
from unittest import mock

from job_applier.fetchers import phenom
from job_applier.fetchers.base import FetchError
from job_applier.fetchers.phenom import PhenomFetcher, config_from_url, detect_config
from job_applier.models import AtsType, Company
from job_applier.net import HttpError, HttpResponse

FIXTURES = Path(__file__).parent / "fixtures"
HOST = "careers.example.com"
WIDGETS = f"https://{HOST}/widgets"


def fixture(name: str) -> bytes:
    return (FIXTURES / name).read_bytes()


def resp(body, status: int = 200, url: str = "") -> HttpResponse:
    if not isinstance(body, bytes):
        body = body.encode() if isinstance(body, str) else json.dumps(body).encode()
    return HttpResponse(status=status, url=url, headers={}, body=body)


class FakeHttp:
    def __init__(self, routes=None):
        self.routes = routes or {}
        self.calls: list[tuple[str, str, object]] = []

    def _answer(self, method, url, payload):
        self.calls.append((method, url, payload))
        route = self.routes.get(url)
        if route is None:
            return resp(b"nope", 404, url)
        if isinstance(route, Exception):
            raise route
        result = route(payload) if callable(route) else route
        return replace(result, url=result.url or url) if isinstance(result, HttpResponse) else resp(result, url=url)

    def get(self, url, *, params=None, headers=None, max_bytes=None):
        return self._answer("GET", url, None)

    def post_json(self, url, payload, *, headers=None, max_bytes=None):
        return self._answer("POST", url, payload)


def company(**cfg) -> Company:
    cfg = {"host": HOST, "locale": "global/en", **cfg}
    return Company(company_id="acme", name="Acme", ats_type=AtsType.PHENOM, ats_config=cfg)


def page(jobs, total=None):
    return {"refineSearch": {"status": 200, "hits": len(jobs), "totalHits": len(jobs) if total is None else total,
                             "data": {"jobs": jobs}}}


def rec(n: int) -> dict:
    return {"jobId": f"R{n}", "title": f"Engineer {n}", "cityStateCountry": "Ottawa, Ontario, Canada",
            "postedDate": "2026-12-01T00:00:00.000+0000", "category": "Software", "type": "Full time"}


class PhenomFetchTests(unittest.TestCase):
    def setUp(self):
        p = mock.patch.object(phenom.time, "sleep")
        p.start()
        self.addCleanup(p.stop)

    def test_maps_fixture_and_skips_junk(self):
        http = FakeHttp({WIDGETS: fixture("phenom_search_cisco.json")})
        jobs = PhenomFetcher().fetch(company(), http, search_terms=[])
        self.assertEqual(len(jobs), 3)
        j = jobs[0]
        self.assertEqual(j.source, "phenom")
        self.assertEqual(j.job_id, f"acme:phenom:{j.source_job_id}")
        self.assertTrue(j.location.endswith("Canada"))
        self.assertEqual(j.url, f"https://{HOST}/global/en/job/{j.source_job_id}/" + j.url.rsplit("/", 1)[1])
        self.assertRegex(j.posted_at, r"^\d{4}-\d{2}-\d{2}$")
        self.assertEqual(j.location_scope, "canada_facet")
        self.assertEqual(j.description_text, "")
        self.assertFalse(jobs.partial)
        titles = [x.title for x in jobs]
        self.assertNotIn("Showing 1 location", titles)
        self.assertNotIn("Applied R&D (288)", titles)

    def test_sends_canada_facet_and_locale(self):
        http = FakeHttp({WIDGETS: page([rec(1)])})
        PhenomFetcher().fetch(company(country="Canada"), http, search_terms=[])
        payload = http.calls[0][2]
        self.assertEqual(payload["selected_fields"], {"country": ["Canada"]})
        self.assertEqual(payload["ddoKey"], "refineSearch")
        self.assertEqual((payload["lang"], payload["country"]), ("en_global", "global"))

    def test_pages_until_total(self):
        total = phenom.PAGE_SIZE + 5
        def route(payload):
            start = payload["from"]
            return page([rec(i) for i in range(start, min(start + phenom.PAGE_SIZE, total))], total)
        http = FakeHttp({WIDGETS: route})
        jobs = PhenomFetcher().fetch(company(), http, search_terms=[])
        self.assertEqual(len(jobs), total)
        self.assertFalse(jobs.partial)
        self.assertEqual([c[2]["from"] for c in http.calls], [0, phenom.PAGE_SIZE])

    def test_page_cap_is_partial(self):
        http = FakeHttp({WIDGETS: lambda p: page([rec(p["from"] + i) for i in range(2)], 10_000)})
        with mock.patch.object(phenom, "MAX_PAGES", 3), mock.patch.object(phenom, "PAGE_SIZE", 2):
            jobs = PhenomFetcher().fetch(company(), http, search_terms=[])
        self.assertTrue(jobs.partial)
        self.assertEqual(len(jobs), 6)

    def test_failing_later_page_retries_then_partial(self):
        state = {"n": 0}
        def route(payload):
            state["n"] += 1
            if payload["from"] == 0:
                return page([rec(i) for i in range(phenom.PAGE_SIZE)], phenom.PAGE_SIZE * 2)
            return resp(b"boom", 500)
        http = FakeHttp({WIDGETS: route})
        jobs = PhenomFetcher().fetch(company(), http, search_terms=[])
        self.assertTrue(jobs.partial)
        self.assertEqual(len(jobs), phenom.PAGE_SIZE)
        self.assertEqual(state["n"], 3)  # first page + failed page + one retry

    def test_retry_recovers(self):
        seen = []
        def route(payload):
            seen.append(1)
            return resp(b"boom", 500) if len(seen) == 1 else page([rec(1)])
        jobs = PhenomFetcher().fetch(company(), FakeHttp({WIDGETS: route}), search_terms=[])
        self.assertEqual(len(jobs), 1)
        self.assertFalse(jobs.partial)

    def test_first_page_failure_raises(self):
        for route in (HttpError("down"), resp(b"boom", 500), resp(b"<html>", 200), resp({"x": 1})):
            with self.assertRaises(FetchError):
                PhenomFetcher().fetch(company(), FakeHttp({WIDGETS: route}), search_terms=[])

    def test_empty_board_is_empty_list(self):
        jobs = PhenomFetcher().fetch(company(), FakeHttp({WIDGETS: {"refineSearch": {"totalHits": 0, "data": {}}}}), search_terms=[])
        self.assertEqual(list(jobs), [])

    def test_bad_config_raises(self):
        http = FakeHttp({WIDGETS: page([])})
        for cfg in ({"host": "evil.com/x"}, {"host": "localhost"}, {"host": "a.com:8080"}, {"host": "a b.com"},
                    {"host": ""}, {"locale": "../x"}, {"locale": ""}, {"locale": "global/en?x=1"},
                    {"country": "Canada\"]}"}, {"refnum": "a b"}):
            with self.assertRaises(FetchError, msg=cfg):
                PhenomFetcher().fetch(company(**cfg), http, search_terms=[])
        self.assertEqual(http.calls, [])

    def test_enrich_reads_description(self):
        j = PhenomFetcher().fetch(company(), FakeHttp({WIDGETS: page([{**rec(1), "jobId": "2019397", "title": "Software Developer"}])}), search_terms=[])[0]
        http = FakeHttp({j.url: fixture("phenom_job_page.html")})
        out = PhenomFetcher().enrich(j, company(), http)
        self.assertIn("Kubernetes", out.description_text)
        self.assertIn("Minimum 2 years", out.description_text)
        self.assertNotIn("<", out.description_text)

    def test_enrich_failure_and_foreign_url(self):
        j = PhenomFetcher().fetch(company(), FakeHttp({WIDGETS: page([rec(1)])}), search_terms=[])[0]
        with self.assertRaises(FetchError):
            PhenomFetcher().enrich(j, company(), FakeHttp({j.url: resp(b"x", 403)}))
        foreign = replace(j, url="https://evil.example.org/x")
        http = FakeHttp()
        self.assertEqual(PhenomFetcher().enrich(foreign, company(), http), foreign)
        self.assertEqual(http.calls, [])
        self.assertEqual(PhenomFetcher().enrich(j, company(), FakeHttp({j.url: b"<html>no ddo</html>"})), j)


class PhenomDetectTests(unittest.TestCase):
    def test_detect_config(self):
        html = fixture("phenom_search_page.html").decode()
        self.assertEqual(detect_config(html, "https://careers.example.com/global/en/search-results"),
                         {"host": "careers.example.com", "locale": "global/en", "refnum": "EXAMPLEGLOBAL"})
        self.assertEqual(detect_config(html, "https://careers.example.com/ca/fr/")["locale"], "ca/fr")

    def test_detect_config_rejects(self):
        html = fixture("phenom_search_page.html").decode()
        self.assertIsNone(detect_config("<html>plain page</html>", "https://careers.example.com/global/en/x"))
        self.assertIsNone(detect_config(html, "https://careers.example.com/"))
        self.assertIsNone(detect_config(html, "http://careers.example.com/global/en/x"))
        self.assertIsNone(detect_config(html, "https://localhost/global/en/x"))
        self.assertIsNone(detect_config("", "https://careers.example.com/global/en/x"))

    def test_config_from_url_is_none(self):
        self.assertIsNone(config_from_url("https://careers.cisco.com/global/en/search-results"))


if __name__ == "__main__":
    unittest.main()
