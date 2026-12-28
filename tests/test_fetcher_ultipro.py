"""UltiPro Recruiting fetcher: recorded search/detail fixtures, paging, retry-then-partial, config checks."""

from __future__ import annotations

import json
import unittest
from dataclasses import replace
from pathlib import Path
from unittest import mock

from job_applier.fetchers.base import FetchError
from job_applier.models import AtsType, Company, Remote
from job_applier.net import HttpError, HttpResponse

FIXTURES = Path(__file__).parent / "fixtures"


def resp(body, status=200, url=""):
    if not isinstance(body, bytes):
        body = body.encode() if isinstance(body, str) else json.dumps(body).encode()
    return HttpResponse(status=status, url=url, headers={}, body=body)


class FakeHttp:
    """Routes exact URLs to a response, an exception, or a callable(payload); lists are consumed in order."""

    def __init__(self, routes):
        self.routes, self.calls = routes, []

    def _answer(self, method, url, payload):
        self.calls.append((method, url, payload))
        route = self.routes.get(url)
        if isinstance(route, list):
            route = route.pop(0)
        if route is None:
            return resp(b"not found", 404, url)
        if isinstance(route, Exception):
            raise route
        result = route(payload) if callable(route) else route
        return replace(result, url=url) if isinstance(result, HttpResponse) else resp(result, url=url)

    def get(self, url, *, params=None, headers=None, max_bytes=None):
        return self._answer("GET", url, None)

    def post_json(self, url, payload, *, headers=None, max_bytes=None):
        return self._answer("POST", url, payload)

from job_applier.fetchers import ultipro
from job_applier.fetchers.ultipro import UltiProFetcher, config_from_url, detect_config

BOARD = "664818ff-3594-4bec-9f30-3394e59e19f3"
BASE = f"https://recruiting.ultipro.ca/MAC5000MCDW/JobBoard/{BOARD}"
SEARCH = f"{BASE}/JobBoardView/LoadSearchResults"
CFG = {"host": "recruiting.ultipro.ca", "tenant": "MAC5000MCDW", "board": BOARD}


def co(cfg=None):
    return Company(company_id="mda", name="MDA", ats_type=AtsType.ULTIPRO, ats_config=CFG if cfg is None else cfg)


def search():
    return json.loads((FIXTURES / "ultipro_search.json").read_bytes())


class UltiProFetchTests(unittest.TestCase):
    def setUp(self):
        p = mock.patch.object(ultipro, "RETRY_DELAY", 0)
        p.start()
        self.addCleanup(p.stop)

    def test_maps_fixture_to_jobs(self):
        http = FakeHttp({SEARCH: search()})
        jobs = UltiProFetcher().fetch(co(), http, search_terms=[])
        titles = [j.title for j in jobs]
        self.assertEqual(len(jobs), 3)  # US-only and "Showing 1 location" records dropped
        self.assertNotIn("US Only Engineer", titles)
        self.assertNotIn("Showing 1 location", titles)
        j = next(j for j in jobs if j.title.startswith("Satellite Flight Software"))
        self.assertEqual(j.location, "Sainte-Anne-de-Bellevue, QC, Canada")
        self.assertEqual(j.url, f"{BASE}/OpportunityDetail?opportunityId={j.source_job_id}")
        self.assertEqual(j.source, "ultipro")
        self.assertTrue(j.posted_at.startswith("20"))
        self.assertEqual(j.description_text, "")  # the teaser is not a description: enrich reads the full one
        multi = next(j for j in jobs if j.title.startswith("Solution Developer"))
        self.assertEqual(multi.location, "Regina, SK, Canada; Saskatoon, SK, Canada")

    def test_request_shape(self):
        http = FakeHttp({SEARCH: search()})
        UltiProFetcher().fetch(co(), http, search_terms=[])
        method, url, payload = http.calls[0]
        self.assertEqual((method, url), ("POST", SEARCH))
        self.assertEqual(payload["opportunitySearch"]["Top"], 50)
        self.assertEqual(payload["opportunitySearch"]["Skip"], 0)

    def test_pages_until_total(self):
        good = search()["opportunities"][0]
        pages = [{"opportunities": [good] * 50, "totalCount": 51}, {"opportunities": [good], "totalCount": 51}]
        http = FakeHttp({SEARCH: pages})
        jobs = UltiProFetcher().fetch(co(), http, search_terms=[])
        self.assertEqual([c[2]["opportunitySearch"]["Skip"] for c in http.calls], [0, 50])
        self.assertFalse(jobs.partial)
        self.assertEqual(len(jobs), 51)

    def test_retry_once_then_ok(self):
        http = FakeHttp({SEARCH: [HttpError("boom"), search()]})
        jobs = UltiProFetcher().fetch(co(), http, search_terms=[])
        self.assertEqual(len(jobs), 3)
        self.assertFalse(jobs.partial)

    def test_later_page_failure_is_partial(self):
        first = {"opportunities": [search()["opportunities"][0]] * 50, "totalCount": 200}
        http = FakeHttp({SEARCH: [first, HttpError("x"), HttpError("x")]})
        jobs = UltiProFetcher().fetch(co(), http, search_terms=[])
        self.assertTrue(jobs.partial)
        self.assertGreater(len(jobs), 0)

    def test_first_page_failure_raises(self):
        http = FakeHttp({SEARCH: [HttpError("x"), resp(b"err", 500)]})
        with self.assertRaises(FetchError):
            UltiProFetcher().fetch(co(), http, search_terms=[])

    def test_bad_json_and_shape_raise(self):
        with self.assertRaises(FetchError):
            UltiProFetcher().fetch(co(), FakeHttp({SEARCH: b"<html>"}), search_terms=[])
        with self.assertRaises(FetchError):
            UltiProFetcher().fetch(co(), FakeHttp({SEARCH: {"nope": 1}}), search_terms=[])

    def test_empty_board_is_empty_not_error(self):
        jobs = UltiProFetcher().fetch(co(), FakeHttp({SEARCH: {"opportunities": [], "totalCount": 0}}), search_terms=[])
        self.assertEqual(list(jobs), [])
        self.assertFalse(jobs.partial)

    def test_bad_config_raises_without_requests(self):
        for cfg in ({}, {**CFG, "host": "evil.example.com"}, {**CFG, "host": "recruiting.ultipro.ca.evil.com"},
                    {**CFG, "tenant": "A/../B"}, {**CFG, "board": "not-a-uuid"}):
            http = FakeHttp({})
            with self.assertRaises(FetchError):
                UltiProFetcher().fetch(co(cfg), http, search_terms=[])
            self.assertEqual(http.calls, [])

    def test_other_hosts_accepted(self):
        for host in ("recruiting.ultipro.com", "recruiting2.ultipro.com"):
            url = f"https://{host}/MAC5000MCDW/JobBoard/{BOARD}/JobBoardView/LoadSearchResults"
            jobs = UltiProFetcher().fetch(co({**CFG, "host": host}), FakeHttp({url: search()}), search_terms=[])
            self.assertEqual(len(jobs), 3)

    def test_enrich_reads_embedded_description(self):
        http = FakeHttp({SEARCH: search()})
        job = UltiProFetcher().fetch(co(), http, search_terms=[])[0]
        http.routes[job.url] = (FIXTURES / "ultipro_detail.html").read_bytes()
        out = UltiProFetcher().enrich(job, co(), http)
        self.assertIn("Senior Legal Counsel", out.description_text)
        self.assertNotIn("<", out.description_text)

    def test_enrich_without_data_raises(self):
        job = UltiProFetcher().fetch(co(), FakeHttp({SEARCH: search()}), search_terms=[])[0]
        with self.assertRaises(FetchError):
            UltiProFetcher().enrich(job, co(), FakeHttp({job.url: b"<html></html>"}))


class UltiProDetectTests(unittest.TestCase):
    def test_config_from_url(self):
        want = {"host": "recruiting.ultipro.ca", "tenant": "MAC5000MCDW", "board": BOARD}
        self.assertEqual(config_from_url(BASE + "/"), want)
        self.assertEqual(config_from_url(f"{BASE}/OpportunityDetail?opportunityId=x"), want)
        self.assertEqual(config_from_url(BASE.replace(".ca", ".com").replace("recruiting.", "recruiting2."))["host"],
                         "recruiting2.ultipro.com")
        self.assertIsNone(config_from_url("https://example.com/MAC5000MCDW/JobBoard/" + BOARD))
        self.assertIsNone(config_from_url("https://recruiting.ultipro.ca/MAC5000MCDW/JobBoard/short"))
        self.assertIsNone(config_from_url("ftp://recruiting.ultipro.ca/X/JobBoard/" + BOARD))

    def test_detect_config_from_html_or_url(self):
        html = f'<html><a href="{BASE}/?q=1">Careers</a></html>'
        self.assertEqual(detect_config(html, "https://mda.space/careers")["tenant"], "MAC5000MCDW")
        self.assertEqual(detect_config("", BASE)["board"], BOARD)
        self.assertIsNone(detect_config("<html>nothing</html>", "https://mda.space/careers"))


if __name__ == "__main__":
    unittest.main()
