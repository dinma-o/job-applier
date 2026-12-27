"""Oracle Recruiting Cloud (HCM) fetcher tests: fixtures are trimmed real API responses; no network."""

from __future__ import annotations

import copy
import json
import unittest
from dataclasses import replace
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, unquote

from job_applier.fetchers import oracle_hcm
from job_applier.fetchers.base import FetchError
from job_applier.fetchers.oracle_hcm import OracleHcmFetcher, config_from_url, detect_config
from job_applier.models import AtsType, Company, Remote
from job_applier.net import HttpError, HttpResponse

FIXTURES = Path(__file__).parent / "fixtures"
HOST = "fa-evmr-saasfaprod1.fa.ocs.oraclecloud.com"


def fx(name: str) -> Any:
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


def resp(body: Any, status: int = 200) -> HttpResponse:
    return HttpResponse(status=status, url="", headers={}, body=json.dumps(body).encode())


def company(**config: str) -> Company:
    cfg = {"host": HOST, "site": "CX_1", **config}
    return Company(company_id="nokia", name="Nokia", ats_type=AtsType.ORACLE_HCM, ats_config=cfg)


def finder(url: str) -> dict[str, str]:
    """The ``finder=findReqs;a=b,c=d`` parameters of a list URL."""
    raw = unquote(url.split("finder=", 1)[1])
    return dict(p.split("=", 1) for p in raw.split(";", 1)[1].split(",") if "=" in p)


class FakeHttp:
    """Answers list calls through ``handler(params)`` and detail calls with the detail fixture."""

    def __init__(self, handler, detail: Any = None):
        self.handler, self.detail, self.calls = handler, detail, []

    def get(self, url, *, params=None, headers=None, max_bytes=None):
        self.calls.append(url)
        if "recruitingCEJobRequisitionDetails" in url:
            return resp(self.detail) if self.detail is not None else resp({}, 404)
        out = self.handler(finder(url))
        if isinstance(out, Exception):
            raise out
        return out if isinstance(out, HttpResponse) else resp(out)


def page_of(item: dict, reqs: list, total: int) -> dict:
    item = copy.deepcopy(item)
    item["requisitionList"], item["TotalJobsCount"] = reqs, total
    return {"items": [item]}


def make_reqs(base: dict, start: int, n: int) -> list:
    out = []
    for i in range(start, start + n):
        r = copy.deepcopy(base)
        r["Id"], r["Title"] = str(1000 + i), f"Engineer {i}"
        out.append(r)
    return out


class OracleHcmTests(unittest.TestCase):
    def setUp(self):
        self.listing = fx("oracle_hcm_list.json")
        self.item = self.listing["items"][0]
        self.sleeps: list[float] = []
        self._orig = oracle_hcm._sleep
        oracle_hcm._sleep = self.sleeps.append

    def tearDown(self):
        oracle_hcm._sleep = self._orig

    def canada_http(self, pages: list):
        """probe (facet) call -> fixture facet; paged calls -> the given pages in order."""
        def handler(p):
            if p["limit"] == "1":
                return fx("oracle_hcm_probe.json")
            return pages[int(p["offset"]) // oracle_hcm.PAGE_SIZE]
        return FakeHttp(handler)

    def test_maps_fixture_to_jobs_and_asks_for_canada(self):
        http = FakeHttp(lambda p: fx("oracle_hcm_probe.json") if p["limit"] == "1" else self.listing)
        jobs = OracleHcmFetcher().fetch(company(), http, search_terms=[])
        self.assertFalse(jobs.partial)
        self.assertEqual({j.source_job_id for j in jobs}, {"42915", "43016"})
        paged = finder(http.calls[-1])
        self.assertEqual(paged["locationId"], "300000000471544")
        self.assertEqual(paged["siteNumber"], "CX_1")
        self.assertEqual(paged["sortBy"], "POSTING_DATES_DESC")
        self.assertTrue(http.calls[-1].startswith(f"https://{HOST}/hcmRestApi/resources/latest/recruitingCEJobRequisitions?"))
        by = {j.source_job_id: j for j in jobs}
        j = by["43016"]
        self.assertEqual((j.title, j.location, j.posted_at), ("Jr. Hardware Engineer", "Canada", "2026-12-22"))
        self.assertEqual(j.job_id, "nokia:oracle_hcm:43016")
        self.assertEqual(j.url, f"https://{HOST}/hcmUI/CandidateExperience/en/sites/CX_1/job/43016")
        self.assertEqual(j.apply_url, j.url)
        self.assertEqual(j.location_scope, "canada_facet")
        self.assertEqual(j.remote, Remote.ONSITE)
        # US primary location but Canada listed as a secondary location -> the Canadian place is shown
        self.assertEqual(by["42915"].location, "Canada")

    def test_public_host_builds_custom_domain_url(self):
        http = FakeHttp(lambda p: fx("oracle_hcm_probe.json") if p["limit"] == "1" else self.listing)
        jobs = OracleHcmFetcher().fetch(company(public_host="jobs.nokia.com"), http, search_terms=[])
        self.assertEqual(jobs[0].url, f"https://jobs.nokia.com/en/sites/CX_1/job/{jobs[0].source_job_id}")
        self.assertTrue(all("jobs.nokia.com" not in c for c in http.calls))  # only used for the human URL

    def test_canada_missing_from_facet_uses_location_search(self):
        no_ca = fx("oracle_hcm_probe.json")
        no_ca["items"][0]["locationsFacet"] = [f for f in no_ca["items"][0]["locationsFacet"] if f["Name"] != "Canada"]

        def handler(p):
            if p["limit"] == "1":
                return fx("oracle_hcm_probe.json") if p.get("location") == "Canada" else no_ca
            return self.listing
        http = FakeHttp(handler)
        jobs = OracleHcmFetcher().fetch(company(), http, search_terms=[])
        self.assertEqual(len(jobs), 2)
        self.assertEqual(finder(http.calls[1]).get("location"), "Canada")

    def test_no_canada_anywhere_is_empty_not_error(self):
        empty = fx("oracle_hcm_probe.json")
        empty["items"][0].update(locationsFacet=[], TotalJobsCount=0)
        no_ca = copy.deepcopy(empty)
        no_ca["items"][0]["TotalJobsCount"] = 50
        self.assertEqual(list(OracleHcmFetcher().fetch(company(), FakeHttp(lambda p: empty), search_terms=[])), [])
        with self.assertRaises(FetchError):
            OracleHcmFetcher().fetch(company(), FakeHttp(lambda p: no_ca), search_terms=[])

    def test_paging_until_total(self):
        base = self.item["requisitionList"][1]
        pages = [page_of(self.item, make_reqs(base, 0, 25), 30), page_of(self.item, make_reqs(base, 25, 5), 30)]
        http = self.canada_http(pages)
        jobs = OracleHcmFetcher().fetch(company(), http, search_terms=[])
        self.assertEqual(len(jobs), 30)
        self.assertFalse(jobs.partial)
        self.assertEqual([finder(u)["offset"] for u in http.calls[1:]], ["0", "25"])

    def test_failed_page_retried_once_then_succeeds(self):
        base = self.item["requisitionList"][1]
        pages = [page_of(self.item, make_reqs(base, 0, 25), 30), page_of(self.item, make_reqs(base, 25, 5), 30)]
        state = {"fail": 1}

        def handler(p):
            if p["limit"] == "1":
                return fx("oracle_hcm_probe.json")
            if p["offset"] == "25" and state["fail"]:
                state["fail"] -= 1
                return resp({}, 500)
            return pages[int(p["offset"]) // 25]
        jobs = OracleHcmFetcher().fetch(company(), FakeHttp(handler), search_terms=[])
        self.assertEqual(len(jobs), 30)
        self.assertFalse(jobs.partial)
        self.assertEqual(self.sleeps, [oracle_hcm.RETRY_BACKOFF])

    def test_page_failing_twice_gives_partial(self):
        base = self.item["requisitionList"][1]
        first = page_of(self.item, make_reqs(base, 0, 25), 60)

        def handler(p):
            if p["limit"] == "1":
                return fx("oracle_hcm_probe.json")
            return first if p["offset"] == "0" else HttpError("boom")
        jobs = OracleHcmFetcher().fetch(company(), FakeHttp(handler), search_terms=[])
        self.assertEqual(len(jobs), 25)
        self.assertTrue(jobs.partial)

    def test_first_page_failure_raises(self):
        def handler(p):
            return fx("oracle_hcm_probe.json") if p["limit"] == "1" else resp({}, 500)
        with self.assertRaises(FetchError):
            OracleHcmFetcher().fetch(company(), FakeHttp(handler), search_terms=[])

    def test_page_cap_is_partial(self):
        base = self.item["requisitionList"][1]

        def handler(p):
            if p["limit"] == "1":
                return fx("oracle_hcm_probe.json")
            return page_of(self.item, make_reqs(base, int(p["offset"]), 25), 9999)
        jobs = OracleHcmFetcher().fetch(company(), FakeHttp(handler), search_terms=[])
        self.assertEqual(len(jobs), oracle_hcm.MAX_PAGES * 25)
        self.assertTrue(jobs.partial)

    def test_junk_and_malformed_records_skipped(self):
        base = self.item["requisitionList"][1]
        junk = [dict(base, Id="1", Title=""), dict(base, Id="2", Title="Showing 1 location"),
                dict(base, Id="", Title="No id"), dict(base, Id="3", Title="Real Job")]
        http = self.canada_http([page_of(self.item, junk, 4)])
        jobs = OracleHcmFetcher().fetch(company(), http, search_terms=[])
        self.assertEqual([j.title for j in jobs], ["Real Job"])
        self.assertFalse(jobs.partial)  # 3 skipped is within the tolerance

    def test_bad_config_raises(self):
        http = FakeHttp(lambda p: self.listing)
        for cfg in ({"host": "evil.example.com"}, {"host": "x.oraclecloud.com.evil.com"}, {"host": "a/b.oraclecloud.com"},
                    {"host": "oraclecloud.com"}, {"host": ""}, {"site": "../x"}, {"site": ""},
                    {"public_host": "bad host/x"}):
            with self.subTest(cfg=cfg), self.assertRaises(FetchError):
                OracleHcmFetcher().fetch(company(**cfg), http, search_terms=[])
        self.assertEqual(http.calls, [])

    def test_enrich_fills_description(self):
        job = replace(self._job(), description_text="short")
        http = FakeHttp(lambda p: self.listing, detail=fx("oracle_hcm_detail.json"))
        out = OracleHcmFetcher().enrich(job, company(), http)
        self.assertIn("Early Career Firmware Engineer", out.description_text)
        self.assertNotIn("<", out.description_text)
        self.assertEqual(out.employment_type, "Full time")
        self.assertIn('ById;Id="43016"', unquote(http.calls[0]))

    def test_enrich_rejects_unsafe_id_and_http_error(self):
        bad = replace(self._job(), source_job_id='1"/..')
        with self.assertRaises(FetchError):
            OracleHcmFetcher().enrich(bad, company(), FakeHttp(lambda p: {}))
        with self.assertRaises(FetchError):
            OracleHcmFetcher().enrich(self._job(), company(), FakeHttp(lambda p: {}))

    def _job(self):
        return oracle_hcm._to_job(company(), HOST, HOST, "CX_1", self.item["requisitionList"][1])


class DetectTests(unittest.TestCase):
    def test_config_from_url(self):
        self.assertEqual(config_from_url("https://edel.fa.us2.oraclecloud.com/hcmUI/CandidateExperience/en/sites/CX_2001/jobs?x=1"),
                         {"host": "edel.fa.us2.oraclecloud.com", "site": "CX_2001"})
        self.assertEqual(config_from_url("https://ebct.fa.us2.oraclecloud.com/hcmUI/CandidateExperience/en-CA/sites/CX_3002/job/226003"),
                         {"host": "ebct.fa.us2.oraclecloud.com", "site": "CX_3002"})
        for u in ("https://jobs.nokia.com/en/sites/CX_1", "https://evil.com/hcmUI/CandidateExperience/en/sites/CX_1",
                  "https://x.oraclecloud.com/other", "not a url", ""):
            self.assertIsNone(config_from_url(u), u)

    def test_detect_config_custom_domain_page(self):
        html = ('<base href="/en/sites/CX_1" data-apibaseurl="https://fa-evmr-saasfaprod1.fa.ocs.oraclecloud.com:443" '
                'data-vanitybaseurl="https://jobs.nokia.com/" data-sitenumber="CX_1">')
        self.assertEqual(detect_config(html, "https://jobs.nokia.com/en/sites/CX_1"),
                         {"host": HOST, "site": "CX_1", "public_host": "jobs.nokia.com"})

    def test_detect_config_company_page_linking_to_site(self):
        html = '<a href="https://fa-epmd-saasfaprod1.fa.ocs.oraclecloud.com/hcmUI/CandidateExperience/en/sites/CX_3001">Jobs</a>'
        self.assertEqual(detect_config(html, "https://www.linamar.com/careers"),
                         {"host": "fa-epmd-saasfaprod1.fa.ocs.oraclecloud.com", "site": "CX_3001"})

    def test_detect_config_negative(self):
        self.assertIsNone(detect_config("<html>plain page</html>", "https://example.com/careers"))
        self.assertIsNone(detect_config('<a href="https://x.oraclecloud.com/other">x</a>', "https://example.com"))
        self.assertIsNone(detect_config("https://evil.com/oraclecloud.com/sites/CX_1", "https://example.com"))
        self.assertIsNone(detect_config("", ""))


if __name__ == "__main__":
    unittest.main()
