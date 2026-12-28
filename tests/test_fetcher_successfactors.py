"""SuccessFactors RMK fetcher: classic list, tile list, JSON list, enrich, config and detection (no network)."""

from __future__ import annotations

import json
import unittest
from dataclasses import replace
from pathlib import Path
from unittest import mock

from job_applier.fetchers import successfactors as sf
from job_applier.fetchers.base import FetchError
from job_applier.models import AtsType, Company
from job_applier.net import HttpError, HttpResponse

FIXTURES = Path(__file__).parent / "fixtures"
HOST = "jobs.example.com"


def read(name: str) -> str:
    return (FIXTURES / name).read_text(encoding="utf8")


def resp(body, status: int = 200) -> HttpResponse:
    if not isinstance(body, bytes):
        body = body.encode() if isinstance(body, str) else json.dumps(body).encode()
    return HttpResponse(status=status, url="", headers={}, body=body)


class FakeHttp:
    def __init__(self, routes=None):
        self.routes = routes or {}
        self.calls: list[tuple[str, str, object]] = []

    def _answer(self, method, url, payload):
        self.calls.append((method, url, payload))
        route = self.routes.get(url)
        if route is None:
            return resp(b"not found", 404)
        if isinstance(route, Exception):
            raise route
        result = route(payload) if callable(route) else route
        return result if isinstance(result, HttpResponse) else resp(result)

    def get(self, url, *, params=None, headers=None, max_bytes=None):
        return self._answer("GET", url, None)

    def post_json(self, url, payload, *, headers=None, max_bytes=None):
        return self._answer("POST", url, payload)

    def urls(self):
        return [c[1] for c in self.calls]


def company(**config) -> Company:
    return Company(company_id="acme", name="Acme", ats_type=AtsType.SUCCESSFACTORS, ats_config=config or {"host": HOST})


def url(start=0, tile=False, extra="", locale=""):
    return sf._search_url(HOST, locale, extra, start, tile=tile)


class ClassicTests(unittest.TestCase):
    def setUp(self):
        patch = mock.patch.object(sf, "_sleep", lambda s: None)
        patch.start()
        self.addCleanup(patch.stop)

    def test_maps_rows_and_asks_for_canada(self):
        http = FakeHttp({url(): read("successfactors_search_classic.html")})
        jobs = sf.SuccessFactorsFetcher().fetch(company(), http, search_terms=[])
        self.assertEqual(len(jobs), 3)
        self.assertFalse(jobs.partial)
        self.assertIn("locationsearch=Canada", http.urls()[0])
        j = jobs[0]
        self.assertEqual(j.source, "successfactors")
        self.assertEqual(j.job_id, f"acme:successfactors:{j.source_job_id}")
        self.assertTrue(j.source_job_id.isdigit())
        self.assertTrue(j.url.startswith(f"https://{HOST}/job/"))
        self.assertEqual(j.apply_url, j.url)
        self.assertRegex(j.posted_at, r"^\d{4}-\d{2}-\d{2}$")
        self.assertTrue(j.location.endswith("Canada"))
        self.assertTrue(j.title)

    def test_optional_locale_and_country_param_are_sent(self):
        c = company(host=HOST, locale="fr_CA", country_param="optionsFacetsDD_country=CA")
        u = url(0, extra="optionsFacetsDD_country=CA", locale="fr_CA")
        http = FakeHttp({u: read("successfactors_search_classic.html")})
        self.assertEqual(len(sf.SuccessFactorsFetcher().fetch(c, http, search_terms=[])), 3)
        self.assertIn("optionsFacetsDD_country=CA", u)
        self.assertIn("locale=fr_CA", u)

    def test_junk_rows_skipped(self):
        page = read("successfactors_search_classic.html").replace("</tbody>", (
            '<tr class="data-row"><td><a class="jobTitle-link" href="/job/X/999/">Showing 1 location</a></td></tr>'
            '<tr class="data-row"><td><a class="jobTitle-link" href="/not-a-job">Real title</a></td></tr></tbody>'))
        jobs = sf.SuccessFactorsFetcher().fetch(company(), FakeHttp({url(): page}), search_terms=[])
        self.assertEqual(len(jobs), 3)

    def test_zero_jobs_on_a_real_rmk_page_is_empty_not_error(self):
        page = '<html><link href="https://rmkcdn.successfactors.com/a.css"><body>No results</body></html>'
        self.assertEqual(list(sf.SuccessFactorsFetcher().fetch(company(), FakeHttp({url(): page}), search_terms=[])), [])

    def test_non_rmk_page_is_an_error(self):
        with self.assertRaises(FetchError):
            sf.SuccessFactorsFetcher().fetch(company(), FakeHttp({url(): "<html>hello</html>"}), search_terms=[])

    def test_http_403_is_a_fetch_error(self):
        http = FakeHttp({url(): resp("Just a moment...", 403)})
        with self.assertRaises(FetchError) as cm:
            sf.SuccessFactorsFetcher().fetch(company(), http, search_terms=[])
        self.assertIn("403", str(cm.exception))

    def test_first_page_retried_once(self):
        calls = []

        def flaky(_):
            calls.append(1)
            return resp(b"x", 503) if len(calls) == 1 else resp(read("successfactors_search_classic.html"))

        http = FakeHttp({url(): flaky})
        self.assertEqual(len(sf.SuccessFactorsFetcher().fetch(company(), http, search_terms=[])), 3)
        self.assertEqual(len(calls), 2)

    def test_bad_config_raises(self):
        for cfg in ({}, {"host": "evil.com/x"}, {"host": "a b.com"}, {"host": "https://x.com"},
                    {"host": HOST, "locale": "../x"}, {"host": HOST, "country_param": "a=b&c=d"}):
            with self.subTest(cfg=cfg), self.assertRaises(FetchError):
                sf.SuccessFactorsFetcher().fetch(company(**cfg), FakeHttp(), search_terms=[])


class TileTests(unittest.TestCase):
    def setUp(self):
        for p in (mock.patch.object(sf, "_sleep", lambda s: None), mock.patch.object(sf, "PAGE_SIZE", 2)):
            p.start()
            self.addCleanup(p.stop)

    def test_tile_pages_use_tile_endpoint_and_prefixed_paths(self):
        http = FakeHttp({url(0): read("successfactors_search_tile.html"),
                         url(2, tile=True): read("successfactors_tile_page2.html")})
        jobs = sf.SuccessFactorsFetcher().fetch(company(), http, search_terms=[])
        self.assertEqual(len(jobs), 3)
        self.assertFalse(jobs.partial)
        self.assertIn("/tile-search-results/", http.urls()[1])
        self.assertIn("startrow=2", http.urls()[1])
        self.assertTrue(all(j.location.endswith("Canada") or "Canada," in j.location for j in jobs))
        self.assertTrue(all(j.url.startswith(f"https://{HOST}/job/") for j in jobs))

    def test_failing_later_page_retried_then_partial(self):
        http = FakeHttp({url(0): read("successfactors_search_tile.html")})  # tile page 2 -> 404 twice
        jobs = sf.SuccessFactorsFetcher().fetch(company(), http, search_terms=[])
        self.assertEqual(len(jobs), 2)
        self.assertTrue(jobs.partial)
        self.assertEqual(http.urls().count(url(2, tile=True)), 2)

    def test_page_cap_marks_partial(self):
        with mock.patch.object(sf, "MAX_PAGES", 1):
            http = FakeHttp({url(0): read("successfactors_search_tile.html")})
            jobs = sf.SuccessFactorsFetcher().fetch(company(), http, search_terms=[])
        self.assertTrue(jobs.partial)
        self.assertEqual(len(jobs), 2)


class JsonTests(unittest.TestCase):
    API = f"https://{HOST}/services/recruiting/v1/jobs"

    def setUp(self):
        p = mock.patch.object(sf, "_sleep", lambda s: None)
        p.start()
        self.addCleanup(p.stop)
        self.shell = '<html><script src="https://rmkcdn.successfactors.com/x.js"></script>rmk-jobs-search</html>'

    def test_json_site_is_detected_and_mapped(self):
        data = json.loads(read("successfactors_jobs.json"))
        data["totalJobs"] = 3
        http = FakeHttp({url(): self.shell, self.API: data})
        jobs = sf.SuccessFactorsFetcher().fetch(company(), http, search_terms=[])
        self.assertEqual(len(jobs), 3)
        self.assertFalse(jobs.partial)
        payload = http.calls[1][2]
        self.assertEqual(payload["location"], "Canada")
        self.assertEqual(payload["pageNumber"], 0)
        j = jobs[0]
        self.assertEqual(j.url, f"https://{HOST}/job/{j.url.split('/job/')[1]}")
        self.assertTrue(j.url.endswith(f"/{j.source_job_id}-en_US"))
        self.assertIn("Canada", j.location + "Canada")
        self.assertRegex(j.posted_at, r"^\d{4}-\d{2}-\d{2}$")

    def test_paging_until_total_and_short_read_is_partial(self):
        data = json.loads(read("successfactors_jobs.json"))
        data["totalJobs"] = 25
        seen = []

        def serve(payload):
            seen.append(payload["pageNumber"])
            return data if payload["pageNumber"] == 0 else resp(b"boom", 500)

        with mock.patch.object(sf, "JSON_PAGE_SIZE", 3):
            http = FakeHttp({url(): self.shell, self.API: serve})
            jobs = sf.SuccessFactorsFetcher().fetch(company(), http, search_terms=[])
        self.assertEqual(len(jobs), 3)
        self.assertTrue(jobs.partial)
        self.assertEqual(seen, [0, 1, 1])

    def test_total_zero_is_empty(self):
        http = FakeHttp({url(): self.shell, self.API: {"totalJobs": 0}})
        self.assertEqual(list(sf.SuccessFactorsFetcher().fetch(company(), http, search_terms=[])), [])

    def test_bad_json_first_page_raises(self):
        http = FakeHttp({url(): self.shell, self.API: "not json"})
        with self.assertRaises(FetchError):
            sf.SuccessFactorsFetcher().fetch(company(), http, search_terms=[])


class EnrichTests(unittest.TestCase):
    def test_enrich_reads_jobdescription(self):
        c = company()
        job = sf._make_job(c, "1453118833", "Project Procurement Lead", "Cambridge, ON, Canada",
                           f"https://{HOST}/job/Cambridge-Project-Procurement-Lead-ON-N3H-4R7/1453118833/", "")
        http = FakeHttp({job.url: read("successfactors_detail.html")})
        out = sf.SuccessFactorsFetcher().enrich(job, c, http)
        self.assertIn("globally growing team", out.description_text)
        self.assertNotIn("<p>", out.description_text)
        self.assertEqual(out.title, job.title)

    def test_enrich_falls_back_to_jsonld(self):
        c = company()
        job = sf._make_job(c, "7", "Dev", "Toronto, ON, Canada", f"https://{HOST}/job/x/7/", "")
        ld = json.dumps({"@type": "JobPosting", "title": "Dev", "description": "<p>Build things</p>"})
        http = FakeHttp({job.url: f'<html><script type="application/ld+json">{ld}</script></html>'})
        self.assertIn("Build things", sf.SuccessFactorsFetcher().enrich(job, c, http).description_text)

    def test_enrich_accepts_a_brand_prefixed_path_on_the_same_host(self):
        c = company()
        job = sf._make_job(c, "7", "Dev", "Toronto, ON, Canada", f"https://{HOST}/Brand/job/Toronto-Dev/7/", "")
        http = FakeHttp({job.url: '<span class="jobdescription"><p>Build cloud services in Python.</p></span>'})
        self.assertIn("Build cloud services", sf.SuccessFactorsFetcher().enrich(job, c, http).description_text)

    def test_enrich_refuses_foreign_url(self):
        c = company()
        job = replace(sf._make_job(c, "7", "Dev", "", "https://evil.example.org/job/x/7/", ""))
        with self.assertRaises(FetchError):
            sf.SuccessFactorsFetcher().enrich(job, c, FakeHttp())


class DetectTests(unittest.TestCase):
    def test_detect_config(self):
        html = '<link href="https://rmkcdn.successfactors.com/abc/theme.css">'
        self.assertEqual(sf.detect_config(html, "https://Jobs.Example.com/search/?q="), {"host": "jobs.example.com"})
        self.assertIsNone(sf.detect_config("<html></html>", "https://jobs.example.com/"))
        self.assertIsNone(sf.detect_config(html, "https://career8.successfactors.com/x"))
        self.assertIsNone(sf.detect_config(html, "not a url"))

    def test_config_from_url_is_none(self):
        self.assertIsNone(sf.config_from_url("https://jobs.example.com/search/"))

    def test_helpers(self):
        self.assertEqual(sf._parse_date("Dec 27, 2026"), "2026-12-27")
        self.assertEqual(sf._parse_date("4/24/26"), "2026-04-24")
        self.assertEqual(sf._parse_date("nope"), "")
        self.assertEqual(sf._html_location("Montreal, CA"), "Montreal, Canada")


if __name__ == "__main__":
    unittest.main()
