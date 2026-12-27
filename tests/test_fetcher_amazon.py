"""Amazon Jobs fetcher tests (no network; trimmed recorded fixture)."""

from __future__ import annotations

import json
import unittest
from pathlib import Path
from unittest import mock

from job_applier.fetchers import amazon
from job_applier.fetchers.amazon import AmazonFetcher, config_from_url, detect_config
from job_applier.fetchers.base import FetchError
from job_applier.models import AtsType, Company
from job_applier.net import HttpResponse

FIXTURE = json.loads((Path(__file__).parent / "fixtures" / "amazon_search.json").read_text())
URL = "https://www.amazon.jobs/en/search.json?normalized_country_code%5B%5D=CAN&sort=recent&result_limit=100&offset={}"


def resp(body, status=200):
    return HttpResponse(status=status, url="", headers={}, body=body if isinstance(body, bytes) else json.dumps(body).encode())


class FakeHttp:
    def __init__(self, routes):
        self.routes, self.calls = routes, []

    def get(self, url, *, params=None, headers=None, max_bytes=None):
        self.calls.append(url)
        return self.routes.get(url) or resp(b"nope", 404)


def co(**cfg):
    return Company(company_id="amzn", name="Amazon", ats_type=AtsType.AMAZON, ats_config=cfg)


def recs(n, start=0):
    return [{"id_icims": str(start + i + 1), "id": f"u{start + i}", "title": f"Role {start + i}", "job_path": f"/en/jobs/{start + i + 1}/x",
             "normalized_location": "Toronto, Ontario, CAN"} for i in range(n)]


class AmazonTests(unittest.TestCase):
    def setUp(self):
        p = mock.patch.object(amazon, "_sleep", lambda s: None)
        p.start()
        self.addCleanup(p.stop)

    def test_maps_fixture(self):
        http = FakeHttp({URL.format(0): resp(FIXTURE)})
        jobs = AmazonFetcher().fetch(co(), http, search_terms=[])
        self.assertEqual(len(jobs), 2)
        self.assertFalse(jobs.partial)
        by = {j.source_job_id: j for j in jobs}
        a = by["10583004"]
        self.assertEqual(a.title, "Software Development Engineer, Early Career - 2027 (CAN)")
        self.assertTrue(a.location.startswith("Vancouver, British Columbia, Canada"))
        self.assertEqual(a.url, "https://www.amazon.jobs/en/jobs/10583004/software-development-engineer-early-career-2027-can")
        self.assertEqual(a.posted_at, "2026-10-19")
        self.assertTrue(a.description_text)
        self.assertNotIn("<br", a.description_text)
        self.assertEqual(by["10589122"].title, "Software Dev Engineer")
        self.assertIn("normalized_country_code%5B%5D=CAN", http.calls[0])

    def test_paging(self):
        http = FakeHttp({URL.format(0): resp({"hits": 130, "jobs": recs(100)}), URL.format(100): resp({"hits": 130, "jobs": recs(30, 100)})})
        jobs = AmazonFetcher().fetch(co(), http, search_terms=[])
        self.assertEqual(len(jobs), 130)
        self.assertFalse(jobs.partial)

    def test_failed_page_partial(self):
        http = FakeHttp({URL.format(0): resp({"hits": 130, "jobs": recs(100)}), URL.format(100): resp(b"x", 503)})
        jobs = AmazonFetcher().fetch(co(), http, search_terms=[])
        self.assertEqual(len(jobs), 100)
        self.assertTrue(jobs.partial)
        self.assertEqual(http.calls.count(URL.format(100)), amazon.RETRIES + 1)

    def test_first_page_failure_raises(self):
        with self.assertRaises(FetchError):
            AmazonFetcher().fetch(co(), FakeHttp({URL.format(0): resp(b"x", 500)}), search_terms=[])
        with self.assertRaises(FetchError):
            AmazonFetcher().fetch(co(), FakeHttp({URL.format(0): resp(b"<html>")}), search_terms=[])

    def test_cap_is_partial(self):
        http = FakeHttp({URL.format(o): resp({"hits": 5000, "jobs": recs(100, o)}) for o in range(0, 300, 100)})
        with mock.patch.object(amazon, "MAX_JOBS", 200):
            jobs = AmazonFetcher().fetch(co(), http, search_terms=[])
        self.assertEqual(len(jobs), 200)
        self.assertTrue(jobs.partial)

    def test_query_and_bad_config(self):
        http = FakeHttp({})
        with self.assertRaises(FetchError):
            AmazonFetcher().fetch(co(query="software dev"), http, search_terms=[])  # 404 route, but must carry the query
        self.assertIn("&base_query=software%20dev", http.calls[0])
        with self.assertRaises(FetchError):
            AmazonFetcher().fetch(co(query=5), FakeHttp({}), search_terms=[])

    def test_junk_skipped(self):
        bad = recs(1) + [{"id_icims": "99", "title": "Showing 1 location"}, {"title": ""}]
        jobs = AmazonFetcher().fetch(co(), FakeHttp({URL.format(0): resp({"hits": 3, "jobs": bad})}), search_terms=[])
        self.assertEqual(len(jobs), 1)

    def test_detect(self):
        self.assertEqual(config_from_url("https://www.amazon.jobs/en/search?country=CAN"), {})
        self.assertEqual(detect_config("", "https://amazon.jobs/"), {})
        self.assertIsNone(config_from_url("https://notamazon.jobs/"))
        self.assertIsNone(config_from_url("https://www.amazon.jobs.evil.com/"))


if __name__ == "__main__":
    unittest.main()
