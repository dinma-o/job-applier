"""Eightfold PCS fetcher tests (no network; trimmed recorded fixtures)."""

from __future__ import annotations

import json
import unittest
from pathlib import Path
from unittest import mock

from job_applier.fetchers import eightfold
from job_applier.fetchers.base import FetchError
from job_applier.fetchers.eightfold import EightfoldFetcher, config_from_url, detect_config
from job_applier.models import AtsType, Company, Remote
from job_applier.net import HttpError, HttpResponse

FIXTURES = Path(__file__).parent / "fixtures"
SEARCH = json.loads((FIXTURES / "eightfold_search.json").read_text())
DETAIL = json.loads((FIXTURES / "eightfold_detail.json").read_text())
BASE = "https://jobs.ericsson.com/api/pcsx/search?domain=ericsson.com&query=&location=Canada&start={}"


def resp(body, status=200):
    return HttpResponse(status=status, url="", headers={}, body=json.dumps(body).encode() if not isinstance(body, bytes) else body)


class FakeHttp:
    def __init__(self, routes):
        self.routes, self.calls = routes, []

    def get(self, url, *, params=None, headers=None, max_bytes=None):
        self.calls.append(url)
        route = self.routes.get(url)
        if route is None:
            return resp(b"nope", 404)
        if isinstance(route, list):  # successive answers
            route = route.pop(0) if len(route) > 1 else route[0]
        if isinstance(route, Exception):
            raise route
        return route


def co(**cfg):
    cfg = cfg or {"host": "jobs.ericsson.com", "domain": "ericsson.com"}
    return Company(company_id="eric", name="Ericsson", ats_type=AtsType.EIGHTFOLD, ats_config=cfg)


def page(positions, count):
    return {"status": 200, "data": {"positions": positions, "count": count}}


def fake_positions(n, start=0):
    return [{"id": 1000 + i, "name": f"Job {i}", "locations": ["Ottawa,Ontario,Canada"], "positionUrl": f"/careers/job/{1000 + i}"}
            for i in range(start, start + n)]


class EightfoldTests(unittest.TestCase):
    def setUp(self):
        p = mock.patch.object(eightfold, "_sleep", lambda s: None)
        p.start()
        self.addCleanup(p.stop)

    def test_maps_fixture(self):
        http = FakeHttp({BASE.format(0): resp(SEARCH)})
        jobs = EightfoldFetcher().fetch(co(), http, search_terms=[])
        self.assertEqual(len(jobs), 4)
        self.assertFalse(jobs.partial)
        j = jobs[0]
        self.assertEqual(j.title, "Cloud Native Test FW SW Developer")
        self.assertEqual(j.location, "Ottawa, Ontario, Canada")
        self.assertEqual(j.url, f"https://jobs.ericsson.com/careers/job/{j.source_job_id}")
        self.assertRegex(j.posted_at, r"^\d{4}-\d{2}-\d{2}$")
        self.assertEqual(j.job_id, f"eric:eightfold:{j.source_job_id}")
        self.assertEqual(j.location_scope, "canada_facet")
        by = {x.title: x for x in jobs}
        self.assertEqual(by["Software Engineer II"].location, "Vancouver, British Columbia, Canada")
        self.assertEqual(by["Développeur(euse) Logiciel C++ / Software Developer C++"].location, "Brossard, Quebec, Canada")
        self.assertIn("location=Canada", http.calls[0])

    def test_paging(self):
        http = FakeHttp({BASE.format(0): resp(page(fake_positions(10), 15)), BASE.format(10): resp(page(fake_positions(5, 10), 15))})
        jobs = EightfoldFetcher().fetch(co(), http, search_terms=[])
        self.assertEqual(len(jobs), 15)
        self.assertFalse(jobs.partial)
        self.assertEqual(len(http.calls), 2)

    def test_retry_then_ok(self):
        http = FakeHttp({BASE.format(0): resp(page(fake_positions(2), 2))})
        http.routes[BASE.format(0)] = [resp(b"Please try again later", 429), resp(page(fake_positions(2), 2))]
        self.assertEqual(len(EightfoldFetcher().fetch(co(), http, search_terms=[])), 2)

    def test_failing_later_page_is_partial(self):
        http = FakeHttp({BASE.format(0): resp(page(fake_positions(10), 25)), BASE.format(10): resp(b"x", 429)})
        jobs = EightfoldFetcher().fetch(co(), http, search_terms=[])
        self.assertEqual(len(jobs), 10)
        self.assertTrue(jobs.partial)
        self.assertEqual(http.calls.count(BASE.format(10)), eightfold.RETRIES + 1)

    def test_first_page_failure_raises(self):
        http = FakeHttp({BASE.format(0): HttpError("down")})
        with self.assertRaises(FetchError):
            EightfoldFetcher().fetch(co(), http, search_terms=[])

    def test_page_cap_is_partial(self):
        http = FakeHttp({BASE.format(s): resp(page(fake_positions(1, s), 10**6)) for s in range(0, 5)})
        with mock.patch.object(eightfold, "PAGE_CAP", 3):
            jobs = EightfoldFetcher().fetch(co(), http, search_terms=[])
        self.assertEqual(len(jobs), 3)
        self.assertTrue(jobs.partial)

    def test_bad_config(self):
        for cfg in ({}, {"host": "evil.com/x", "domain": "a.com"}, {"host": "jobs.ericsson.com"},
                    {"host": "jobs.ericsson.com", "domain": "a/b"}, {"host": "localhost", "domain": "a.com"},
                    {"host": "a.com:8080", "domain": "a.com"}):
            with self.assertRaises(FetchError, msg=cfg):
                EightfoldFetcher().fetch(co(**cfg), FakeHttp({}), search_terms=[])

    def test_junk_and_bad_shape(self):
        bad = [{"id": 1, "name": "Showing 1 location"}, {"id": 2, "name": ""}, {"id": 3, "name": "Applied R&D (288)"},
               {"id": 4, "name": "Real Role", "locations": ["Toronto,Ontario,Canada"]}, "junk"]
        jobs = EightfoldFetcher().fetch(co(), FakeHttp({BASE.format(0): resp(page(bad, 5))}), search_terms=[])
        self.assertEqual([j.title for j in jobs], ["Real Role"])
        with self.assertRaises(FetchError):
            EightfoldFetcher().fetch(co(), FakeHttp({BASE.format(0): resp({"data": {}})}), search_terms=[])

    def test_remote_work_option(self):
        p = {"id": 9, "name": "Dev", "locations": ["Toronto,Ontario,Canada"], "workLocationOption": "remote"}
        jobs = EightfoldFetcher().fetch(co(), FakeHttp({BASE.format(0): resp(page([p], 1))}), search_terms=[])
        self.assertEqual(jobs[0].remote, Remote.REMOTE)

    def test_enrich(self):
        http = FakeHttp({BASE.format(0): resp(SEARCH)})
        job = EightfoldFetcher().fetch(co(), http, search_terms=[])[0]
        detail = (f"https://jobs.ericsson.com/api/pcsx/position_details?position_id={job.source_job_id}"
                  "&domain=ericsson.com&hl=en")
        out = EightfoldFetcher().enrich(job, co(), FakeHttp({detail: resp(DETAIL)}))
        self.assertIn("test frameworks", out.description_text)
        self.assertNotIn("<", out.description_text)
        self.assertEqual(EightfoldFetcher().enrich(job, co(), FakeHttp({})).description_text, "")

    def test_config_from_url(self):
        self.assertEqual(config_from_url("https://eaton.eightfold.ai/careers"), {"host": "eaton.eightfold.ai", "domain": "eaton.com"})
        self.assertEqual(config_from_url("https://x.eightfold.ai/careers?domain=y.org"), {"host": "x.eightfold.ai", "domain": "y.org"})
        self.assertIsNone(config_from_url("https://jobs.ericsson.com/careers"))
        self.assertIsNone(config_from_url("https://app.eightfold.ai/careers"))

    def test_detect_config(self):
        html = ('<link href="eightfold-font-base.css"><div data-nosnippet>{&#34;domain&#34;: &#34;Microsoft.com&#34;, '
                '&#34;pcsx-page-background-color&#34;: 1}</div>')
        self.assertEqual(detect_config(html, "https://apply.careers.microsoft.com/careers"),
                         {"host": "apply.careers.microsoft.com", "domain": "microsoft.com"})
        html2 = "eightfold pcsx /careers/join?domain=ericsson.com"
        self.assertEqual(detect_config(html2, "https://jobs.ericsson.com/careers")["domain"], "ericsson.com")
        self.assertIsNone(detect_config("<html>plain page</html>", "https://example.com/careers"))


if __name__ == "__main__":
    unittest.main()
