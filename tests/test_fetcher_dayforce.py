"""Dayforce fetcher: CSRF handshake, search paging, mapping, config and detection (no network)."""

from __future__ import annotations

import json
import unittest
from pathlib import Path
from unittest import mock

from job_applier.fetchers import dayforce as df
from job_applier.fetchers.base import FetchError
from job_applier.models import AtsType, Company
from job_applier.net import HttpResponse

FIXTURES = Path(__file__).parent / "fixtures"
CSRF_URL = "https://jobs.dayforcehcm.com/api/auth/csrf"
API = "https://jobs.dayforcehcm.com/api/geo/acme/jobposting/search"
COOKIES = "__Host-next-auth.csrf-token=abc%7Cdef; Path=/; HttpOnly\n__cf_bm=zzz; Path=/"


def resp(body, status=200, headers=None) -> HttpResponse:
    if not isinstance(body, bytes):
        body = body.encode() if isinstance(body, str) else json.dumps(body).encode()
    return HttpResponse(status=status, url="", headers=headers or {}, body=body)


def search_fixture() -> dict:
    data = json.loads((FIXTURES / "dayforce_search.json").read_text(encoding="utf8"))
    data["maxCount"] = len(data["jobPostings"])  # the recorded board had more; the fixture is trimmed to 3
    return data


class FakeHttp:
    def __init__(self, search, csrf=None):
        self.search = search  # callable(payload) -> response
        self.csrf = csrf or resp({"csrfToken": "tok123"}, headers={"set-cookie": COOKIES})
        self.calls: list[tuple[str, str, object, dict | None]] = []

    def get(self, url, *, params=None, headers=None, max_bytes=None):
        self.calls.append(("GET", url, None, headers))
        return self.csrf if url == CSRF_URL else resp(b"nf", 404)

    def post_json(self, url, payload, *, headers=None, max_bytes=None):
        self.calls.append(("POST", url, payload, headers))
        return self.search(payload) if url == API else resp(b"nf", 404)

    def posts(self):
        return [c for c in self.calls if c[0] == "POST"]


def company(**config) -> Company:
    cfg = config or {"tenant": "acme", "site": "Careers"}
    return Company(company_id="acme", name="Acme", ats_type=AtsType.DAYFORCE, ats_config=cfg)


class DayforceTests(unittest.TestCase):
    def setUp(self):
        p = mock.patch.object(df, "_sleep", lambda s: None)
        p.start()
        self.addCleanup(p.stop)

    def test_maps_postings_and_sends_csrf_pair(self):
        data = search_fixture()
        http = FakeHttp(lambda payload: resp(data))
        jobs = df.DayforceFetcher().fetch(company(), http, search_terms=[])
        self.assertEqual(len(jobs), 3)
        self.assertFalse(jobs.partial)
        _, _, payload, headers = http.posts()[0]
        self.assertEqual(headers, {"X-CSRF-TOKEN": "tok123", "Cookie": "__Host-next-auth.csrf-token=abc%7Cdef"})
        self.assertEqual((payload["clientNamespace"], payload["jobBoardCode"], payload["paginationStart"]),
                         ("acme", "Careers", 0))
        j = jobs[0]
        raw = data["jobPostings"][0]
        self.assertEqual(j.source_job_id, str(raw["jobPostingId"]))
        self.assertEqual(j.job_id, f"acme:dayforce:{raw['jobPostingId']}")
        self.assertEqual(j.url, f"https://jobs.dayforcehcm.com/en-CA/acme/Careers/jobs/{raw['jobPostingId']}")
        self.assertEqual(j.posted_at, "2026-12-23")
        self.assertEqual(j.closes_at, "2027-01-09")
        self.assertTrue(j.location.endswith("Canada"))
        self.assertIn(", NS, Canada", j.location)
        self.assertTrue(j.description_text)
        self.assertNotIn("&nbsp;", j.description_text)

    def test_paging_uses_offsets_until_max_count(self):
        data = search_fixture()
        data["maxCount"] = 5
        second = [dict(p, jobPostingId=p["jobPostingId"] + 1000) for p in data["jobPostings"][:2]]

        def serve(payload):
            rows = data["jobPostings"] if payload["paginationStart"] == 0 else second
            return resp({"jobPostings": rows, "maxCount": 5})

        with mock.patch.object(df, "PAGE_SIZE", 3):
            http = FakeHttp(serve)
            jobs = df.DayforceFetcher().fetch(company(), http, search_terms=[])
        self.assertEqual([c[2]["paginationStart"] for c in http.posts()], [0, 3])
        self.assertEqual(len(jobs), 5)
        self.assertFalse(jobs.partial)

    def test_failing_page_retried_then_partial(self):
        data = search_fixture()

        def serve(payload):
            return resp(data) if payload["paginationStart"] == 0 else resp(b"boom", 500)

        with mock.patch.object(df, "PAGE_SIZE", 3):
            http = FakeHttp(lambda p: serve(p))
            data["maxCount"] = 9
            jobs = df.DayforceFetcher().fetch(company(), http, search_terms=[])
        self.assertEqual(len(jobs), 3)
        self.assertTrue(jobs.partial)
        self.assertEqual(len(http.posts()), 3)  # page 0, page 1 twice

    def test_page_cap_marks_partial(self):
        data = search_fixture()
        data["maxCount"] = 99
        with mock.patch.object(df, "PAGE_SIZE", 3), mock.patch.object(df, "MAX_PAGES", 1):
            jobs = df.DayforceFetcher().fetch(company(), FakeHttp(lambda p: resp(data)), search_terms=[])
        self.assertTrue(jobs.partial)

    def test_first_page_failure_raises(self):
        with self.assertRaises(FetchError):
            df.DayforceFetcher().fetch(company(), FakeHttp(lambda p: resp(b"Forbidden", 403)), search_terms=[])

    def test_missing_csrf_cookie_raises(self):
        http = FakeHttp(lambda p: resp(search_fixture()), csrf=resp({"csrfToken": "t"}, headers={"set-cookie": "__cf_bm=1"}))
        with self.assertRaises(FetchError):
            df.DayforceFetcher().fetch(company(), http, search_terms=[])

    def test_empty_board_is_empty(self):
        jobs = df.DayforceFetcher().fetch(company(), FakeHttp(lambda p: resp({"jobPostings": [], "maxCount": 0})), search_terms=[])
        self.assertEqual(list(jobs), [])
        self.assertFalse(jobs.partial)

    def test_junk_and_malformed_skipped(self):
        data = search_fixture()
        data["jobPostings"] += [{"jobPostingId": 5, "jobTitle": ""}, "x", {"jobTitle": "No id"}]
        data["maxCount"] = 6
        jobs = df.DayforceFetcher().fetch(company(), FakeHttp(lambda p: resp(data)), search_terms=[])
        self.assertEqual(len(jobs), 3)

    def test_bad_shape_raises(self):
        with self.assertRaises(FetchError):
            df.DayforceFetcher().fetch(company(), FakeHttp(lambda p: resp({"nope": 1})), search_terms=[])

    def test_bad_config_raises(self):
        for cfg in ({}, {"tenant": "a/b", "site": "x"}, {"tenant": "a", "site": ""}, {"tenant": "a", "site": "x", "locale": "zz"}):
            with self.subTest(cfg=cfg), self.assertRaises(FetchError):
                df.DayforceFetcher().fetch(company(**cfg) if cfg else company(foo="bar"), FakeHttp(lambda p: resp({})), search_terms=[])


class DetectTests(unittest.TestCase):
    def test_config_from_url(self):
        self.assertEqual(df.config_from_url("https://jobs.dayforcehcm.com/en-US/sobeys/SobeysBackstageExternalSite"),
                         {"tenant": "sobeys", "site": "SobeysBackstageExternalSite", "locale": "en-US"})
        self.assertEqual(df.config_from_url("https://jobs.dayforcehcm.com/fr-ca/x/Site/jobs/123?a=1")["locale"], "fr-CA")
        self.assertIsNone(df.config_from_url("https://jobs.dayforcehcm.com/en-US/onlytenant"))
        self.assertIsNone(df.config_from_url("https://evil.example.com/en-US/a/b"))
        self.assertIsNone(df.config_from_url("https://jobs.dayforcehcm.com.evil.com/en-US/a/b"))
        self.assertIsNone(df.config_from_url(""))

    def test_detect_config_from_embedded_link(self):
        html = '<a href="https://jobs.dayforcehcm.com/en-CA/fundserv/CANDIDATEPORTAL">Jobs</a>'
        self.assertEqual(df.detect_config(html, "https://careers.example.com/"),
                         {"tenant": "fundserv", "site": "CANDIDATEPORTAL", "locale": "en-CA"})
        self.assertEqual(df.detect_config("", "https://jobs.dayforcehcm.com/en-CA/a/b")["tenant"], "a")
        self.assertIsNone(df.detect_config("<html>none</html>", "https://careers.example.com/"))


if __name__ == "__main__":
    unittest.main()
