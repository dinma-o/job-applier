"""Tests for discovery: ATS detection, link validation, search providers (no network)."""

from __future__ import annotations

import json
import os
import unittest
from pathlib import Path
from unittest import mock

from job_applier.config import Settings
from job_applier.db import Database
from job_applier.discovery.detect import detect_from_html, detect_from_url
from job_applier.discovery.search import BraveSearch, NoSearch, build_search
from job_applier.discovery.validate import slug_guesses, validate_all, validate_company
from job_applier.models import AtsType as A, Company, LinkStatus as L
from job_applier.net import HttpError, HttpResponse


def resp(status=200, body="", url="", ctype="text/html"):
    data = body if isinstance(body, bytes) else (json.dumps(body) if not isinstance(body, str) else body).encode()
    return HttpResponse(status, url, {"content-type": ctype}, data)


class FakeHttp:
    """Maps exact URLs to responses; anything else behaves like a DNS failure."""

    def __init__(self, routes):
        self.routes, self.calls = routes, []

    def get(self, url, *, params=None, headers=None, max_bytes=None):
        self.calls.append((url, params, headers))
        r = self.routes.get(url)
        if r is None:
            raise HttpError(f"DNS lookup failed for {url}")
        if isinstance(r, Exception):
            raise r
        return HttpResponse(r.status, r.url or url, r.headers, r.body)


class FakeSearch:
    name = "fake"

    def __init__(self, urls):
        self.urls, self.queries = urls, []

    def search(self, query, *, limit=5):
        self.queries.append(query)
        return self.urls


GH = "https://boards-api.greenhouse.io/v1/boards/{}/jobs"
LV = "https://api.lever.co/v0/postings/{}?mode=json&limit=1"
AS = "https://api.ashbyhq.com/posting-api/job-board/{}"
NOT_FOUND = resp(404, {"error": "nf"})


class DetectUrlTests(unittest.TestCase):
    def test_table(self):
        wd = {"host": "nvidia.wd5.myworkdayjobs.com", "tenant": "nvidia", "site": "NVIDIAExternalCareerSite"}
        cases = [
            ("https://boards.greenhouse.io/stripe", A.GREENHOUSE, {"token": "stripe"}),
            ("https://boards.greenhouse.io/stripe/jobs/123", A.GREENHOUSE, {"token": "stripe"}),
            ("https://job-boards.greenhouse.io/stripe", A.GREENHOUSE, {"token": "stripe"}),
            ("https://boards-api.greenhouse.io/v1/boards/stripe/jobs", A.GREENHOUSE, {"token": "stripe"}),
            ("https://boards.greenhouse.io/embed/job_board?for=acme", A.GREENHOUSE, {"token": "acme"}),
            ("https://boards.greenhouse.io/embed/job_board/js?for=acme", A.GREENHOUSE, {"token": "acme"}),
            ("https://jobs.lever.co/palantir/abc-123", A.LEVER, {"token": "palantir"}),
            ("https://api.lever.co/v0/postings/palantir?mode=json", A.LEVER, {"token": "palantir"}),
            ("https://jobs.eu.lever.co/acme", A.LEVER, {"token": "acme", "region": "eu"}),
            ("https://api.eu.lever.co/v0/postings/acme", A.LEVER, {"token": "acme", "region": "eu"}),
            ("https://jobs.ashbyhq.com/ramp", A.ASHBY, {"token": "ramp"}),
            ("https://api.ashbyhq.com/posting-api/job-board/ramp", A.ASHBY, {"token": "ramp"}),
            ("https://nvidia.wd5.myworkdayjobs.com/NVIDIAExternalCareerSite", A.WORKDAY, wd),
            ("https://nvidia.wd5.myworkdayjobs.com/en-US/NVIDIAExternalCareerSite/job/x", A.WORKDAY, wd),
            ("https://wd3.myworkdaysite.com/en-US/recruiting/acme/Careers",
             A.WORKDAY, {"host": "wd3.myworkdaysite.com", "tenant": "acme", "site": "Careers"}),
            ("https://acme.wd1.myworkdaysite.com/recruiting/acme/Careers",
             A.WORKDAY, {"host": "acme.wd1.myworkdaysite.com", "tenant": "acme", "site": "Careers"}),
            ("https://nvidia.wd5.myworkdayjobs.com/en-US/job/x", A.UNKNOWN, {}),
            ("https://jobs.smartrecruiters.com/Acme", A.SMARTRECRUITERS, {"token": "Acme"}),
            ("https://careers.smartrecruiters.com/Acme", A.SMARTRECRUITERS, {"token": "Acme"}),
            ("https://apply.workable.com/acme/", A.WORKABLE, {"token": "acme"}),
            ("https://acme.icims.com/jobs", A.OTHER_ATS, {"host": "acme.icims.com"}),
            ("https://acme.taleo.net/careersection", A.OTHER_ATS, {"host": "acme.taleo.net"}),
            ("https://career5.successfactors.eu/x", A.OTHER_ATS, {"host": "career5.successfactors.eu"}),
            ("https://ats.rippling.com/acme/jobs", A.OTHER_ATS, {"host": "ats.rippling.com"}),
            ("https://x.fa.us2.oraclecloud.com/hcmUI/CandidateExperience/en/sites/A", A.OTHER_ATS,
             {"host": "x.fa.us2.oraclecloud.com"}),
            ("https://x.fa.us2.oraclecloud.com/other", A.UNKNOWN, {}),
            ("https://acme.bamboohr.com/careers", A.OTHER_ATS, {"host": "acme.bamboohr.com"}),
            ("https://www.bamboohr.com/", A.UNKNOWN, {}),
            ("https://www.ibm.com/careers", A.UNKNOWN, {}),
            ("ftp://boards.greenhouse.io/stripe", A.UNKNOWN, {}),
            ("not a url", A.UNKNOWN, {}),
            ("https://boards.greenhouse.io/", A.UNKNOWN, {}),
        ]
        for url, ats, cfg in cases:
            with self.subTest(url=url):
                self.assertEqual(detect_from_url(url), (ats, cfg))

    def test_invalid_tokens_rejected(self):
        for url in ["https://boards.greenhouse.io/a%20b", "https://jobs.lever.co/a;b",
                    "https://jobs.ashbyhq.com/" + "a" * 101, "https://boards.greenhouse.io/embed/job_board?for=a/b",
                    "https://boards.greenhouse.io/embed/job_board"]:
            with self.subTest(url=url):
                self.assertEqual(detect_from_url(url), (A.UNKNOWN, {}))


class DetectHtmlTests(unittest.TestCase):
    def test_greenhouse_embed(self):
        h = '<script src="https://boards.greenhouse.io/embed/job_board/js?for=acme&amp;x=1"></script>'
        self.assertEqual(detect_from_html(h, "https://acme.com/careers"), (A.GREENHOUSE, {"token": "acme"}))

    def test_protocol_relative_and_json_escaped(self):
        h = '<iframe src="//jobs.lever.co/acme"></iframe><script>var u="https:\\/\\/jobs.ashbyhq.com\\/zed"</script>'
        self.assertEqual(detect_from_html(h, "https://acme.com")[0], A.LEVER)

    def test_most_frequent_and_preference(self):
        h = ('<a href="https://jobs.lever.co/a">1</a><a href="https://jobs.lever.co/b">2</a>'
             '<a href="https://jobs.lever.co/b">3</a><a href="https://acme.icims.com/x">i</a>'
             '<a href="https://acme.icims.com/y">i</a><a href="https://acme.icims.com/z">i</a>')
        self.assertEqual(detect_from_html(h, "https://x.com"), (A.LEVER, {"token": "b"}))
        only_other = '<a href="https://acme.icims.com/x">i</a>'
        self.assertEqual(detect_from_html(only_other, "https://x.com")[0], A.OTHER_ATS)

    def test_jsonld_and_nothing(self):
        ld = '<script type="application/ld+json">{"@type":"JobPosting","title":"x"}</script>'
        self.assertEqual(detect_from_html(ld, "https://x.com"), (A.NONE, {"jsonld": "1"}))
        other = '<script type="application/ld+json">{"@type":"Organization"}</script>'
        self.assertEqual(detect_from_html(other, "https://x.com"), (A.NONE, {}))
        self.assertEqual(detect_from_html("<html></html>", "https://x.com"), (A.NONE, {}))


class ValidateTests(unittest.TestCase):
    def co(self, name="Acme", url="https://acme.example/careers"):
        return Company(company_id=name.lower(), name=name, careers_url=url, notes="keep")

    def test_ok(self):
        http = FakeHttp({"https://acme.example/careers": resp(200, "<html></html>")})
        c = self.co()
        out = validate_company(c, http, NoSearch())
        self.assertEqual((out.link_status, out.ats_type), (L.OK, A.NONE))
        self.assertEqual(out.resolved_url, "https://acme.example/careers")
        self.assertTrue(out.last_checked)
        self.assertEqual(c.link_status, L.UNCHECKED)  # input untouched
        self.assertEqual(out.notes, "keep")

    def test_ok_ignores_trailing_slash_query_and_host_case(self):
        http = FakeHttp({"https://acme.example/careers": resp(200, "", url="https://ACME.example/careers/?x=1")})
        self.assertEqual(validate_company(self.co(), http, NoSearch()).link_status, L.OK)

    def test_redirected_detects_ats_from_original(self):
        url = "https://boards.greenhouse.io/stripe"
        http = FakeHttp({url: resp(200, "<html/>", url="https://stripe.com/careers/search")})
        out = validate_company(self.co("Stripe", url), http, NoSearch())
        self.assertEqual(out.link_status, L.REDIRECTED)
        self.assertEqual(out.resolved_url, "https://stripe.com/careers/search")
        self.assertEqual((out.ats_type, out.ats_config), (A.GREENHOUSE, {"token": "stripe"}))

    def test_redirected_detects_ats_from_html(self):
        http = FakeHttp({"https://acme.example/careers": resp(
            200, '<iframe src="https://jobs.ashbyhq.com/acme"></iframe>', url="https://acme.example/jobs")})
        out = validate_company(self.co(), http, NoSearch())
        self.assertEqual((out.link_status, out.ats_type, out.ats_config), (L.REDIRECTED, A.ASHBY, {"token": "acme"}))

    def test_403_is_learned_as_bot_blocked(self):
        url = "https://jobs.lever.co/acme"
        http = FakeHttp({url: resp(403)})
        out = validate_company(self.co(url=url), http, NoSearch())
        self.assertEqual((out.link_status, out.resolved_url, out.ats_type), (L.BOT_BLOCKED, url, A.LEVER))
        self.assertEqual(len(http.calls), 1)  # no fallback probing

    def test_404_slug_probe_recovers(self):
        http = FakeHttp({
            "https://acme.example/careers": resp(404),
            GH.format("acme"): NOT_FOUND, LV.format("acme"): NOT_FOUND,
            AS.format("acme"): resp(200, {"jobs": [{"id": 1}]}),
        })
        out = validate_company(self.co(), http, NoSearch())
        self.assertEqual(out.link_status, L.RECOVERED)
        self.assertEqual((out.ats_type, out.ats_config), (A.ASHBY, {"token": "acme"}))
        self.assertEqual(out.resolved_url, "https://jobs.ashbyhq.com/acme")

    def test_namesake_board_loses_to_board_with_more_jobs(self):
        http = FakeHttp({
            "https://acme.example/careers": resp(410),
            GH.format("acme"): resp(200, {"jobs": [{"id": 1}]}),
            LV.format("acme"): NOT_FOUND,
            AS.format("acme"): resp(200, {"jobs": [{}] * 50}),
        })
        self.assertEqual(validate_company(self.co(), http, NoSearch()).ats_type, A.ASHBY)

    def test_zero_jobs_weak_match(self):
        http = FakeHttp({"https://acme.example/careers": resp(404), GH.format("acme"): resp(200, {"jobs": []})})
        out = validate_company(self.co(), http, NoSearch())
        self.assertEqual((out.link_status, out.ats_type, out.ats_config, out.resolved_url),
                         (L.NEEDS_REVIEW, A.UNKNOWN, {}, ""))  # guess is not recorded

    def test_zero_jobs_loses_to_other_guess_with_jobs(self):
        http = FakeHttp({
            "https://acme.example/careers": resp(404),
            GH.format("acme-labs"): resp(200, {"jobs": []}),
            LV.format("acme"): resp(200, [{"id": "x"}]),
        })
        out = validate_company(self.co("Acme Labs"), http, NoSearch())
        self.assertEqual((out.link_status, out.ats_type, out.ats_config), (L.RECOVERED, A.LEVER, {"token": "acme"}))

    def test_dns_error_stale_and_keeps_previous_discovery(self):
        http = FakeHttp({})
        c = self.co(url="https://careers.gone.invalid/")
        c.ats_type, c.ats_config = A.GREENHOUSE, {"token": "old"}
        out = validate_company(c, http, NoSearch())
        self.assertEqual(out.link_status, L.STALE)
        self.assertEqual(out.ats_config, {"token": "old"})
        self.assertEqual(out.notes, "keep")

    def test_host_path_fallback(self):
        http = FakeHttp({"https://acme.example/careers": resp(404), "https://acme.example/jobs": resp(200, "<html/>")})
        out = validate_company(self.co(), http, NoSearch())
        self.assertEqual((out.link_status, out.resolved_url), (L.RECOVERED, "https://acme.example/jobs"))

    def test_empty_url_falls_back(self):
        http = FakeHttp({LV.format("acme"): resp(200, [{"id": 1}])})
        out = validate_company(self.co(url=""), http, NoSearch())
        self.assertEqual((out.link_status, out.ats_type), (L.RECOVERED, A.LEVER))

    def test_search_fallback_and_host_match(self):
        s = FakeSearch(["https://blog.example/x", "https://jobs.lever.co/acme-real"])
        http = FakeHttp({"https://jobs.lever.co/acme-real": resp(200, "<html/>")})
        out = validate_company(self.co(url=""), http, s)
        self.assertEqual((out.link_status, out.ats_type, out.ats_config), (L.RECOVERED, A.LEVER, {"token": "acme-real"}))
        self.assertEqual(s.queries, ["Acme careers jobs"])
        s2 = FakeSearch(["https://careers.acme.example/open"])
        http2 = FakeHttp({"https://careers.acme.example/open": resp(200, "<html/>")})
        out2 = validate_company(self.co(url="https://dead.acme.example/x"), http2, s2)
        self.assertEqual(out2.link_status, L.RECOVERED)

    def test_search_with_no_known_site_accepts_only_the_companys_own_careers_page(self):
        urls = ["https://www.indeed.com/cmp/Garmin", "https://www.linkedin.com/jobs/garmin-jobs",
                "https://careers.garmin.example/jobs"]
        http = FakeHttp({"https://careers.garmin.example/jobs": resp(200, "<html/>")})
        co = Company(company_id="garmin", name="Garmin Canada Inc", careers_url="")
        out = validate_company(co, http, FakeSearch(urls))
        self.assertEqual((out.link_status, out.resolved_url), (L.RECOVERED, "https://careers.garmin.example/jobs"))
        # only aggregators, or a page not named after the company: stay stale, never guess
        for hits in (["https://www.ziprecruiter.com/Jobs/Avigilon"], ["https://unrelated.example/careers"],
                     ["https://ge.example/careers"]):
            co2 = Company(company_id="ge", name="GE Canada", careers_url="")
            self.assertEqual(validate_company(co2, FakeHttp({h: resp(200, "<html/>") for h in hits}), FakeSearch(hits)).link_status,
                             L.STALE)

    def test_unexpected_error_marks_needs_review(self):
        class Boom(FakeHttp):
            def get(self, *a, **k):
                raise RuntimeError("boom")
        out = validate_company(self.co(), Boom({}), NoSearch())
        self.assertEqual((out.link_status, out.notes), (L.NEEDS_REVIEW, "keep"))

    def test_slug_guesses(self):
        self.assertEqual(slug_guesses("Ramp Network"), ["ramp-network", "rampnetwork", "ramp"])
        self.assertEqual(slug_guesses("Stripe"), ["stripe"])

    def test_short_and_generic_guesses_skipped(self):
        self.assertEqual(slug_guesses("No Such Company ZZQQ"), ["no-such-company-zzqq", "nosuchcompanyzzqq"])
        self.assertEqual(slug_guesses("The Trade Desk"), ["the-trade-desk", "thetradedesk"])
        self.assertEqual(slug_guesses("AI"), [])
        self.assertEqual(slug_guesses("Acme Labs"), ["acme-labs", "acmelabs", "acme"])
        http = FakeHttp({GH.format("no"): resp(200, {"jobs": []}), "https://gone.invalid/": resp(404)})
        out = validate_company(self.co("No Such Company ZZQQ", "https://gone.invalid/"), http, NoSearch())
        self.assertEqual((out.link_status, out.ats_type), (L.STALE, A.UNKNOWN))
        self.assertNotIn(GH.format("no"), [c[0] for c in http.calls])

    def test_validate_all(self):
        db = Database(":memory:")
        self.addCleanup(db.close)
        db.upsert_company(self.co("Good", "https://good.example/c"))
        db.upsert_company(self.co("Dead", "https://dead.invalid/"))
        db.upsert_company(Company("done", "Done", careers_url="https://done.example", link_status=L.OK))
        http = FakeHttp({"https://good.example/c": resp(200, "<html/>")})
        rep = validate_all(db, http, NoSearch(), only_unchecked=True)
        self.assertEqual(rep.checked, 2)
        self.assertEqual(rep.by_status, {"ok": 1, "stale": 1})
        self.assertEqual(rep.problems, [("Dead", "stale")])
        self.assertEqual(db.get_company("dead").link_status, L.STALE)
        rep = validate_all(db, http, NoSearch(), company_ids=["good"])
        self.assertEqual(rep.checked, 1)


class SearchTests(unittest.TestCase):
    def test_brave_parsing(self):
        url = "https://api.search.brave.com/res/v1/web/search"
        http = FakeHttp({url: resp(200, {"web": {"results": [{"url": "https://a.example"}, {"x": 1}, {"url": 5},
                                                            {"url": "https://b.example"}]}})})
        got = BraveSearch("SECRET", http).search("q", limit=3)
        self.assertEqual(got, ["https://a.example", "https://b.example"])
        _, params, headers = http.calls[0]
        self.assertEqual(params, {"q": "q", "count": "3"})
        self.assertEqual(headers["X-Subscription-Token"], "SECRET")
        self.assertNotIn("SECRET", repr(BraveSearch("SECRET", http)))

    def test_brave_failures_return_empty(self):
        self.assertEqual(BraveSearch("k", FakeHttp({})).search("q"), [])
        url = "https://api.search.brave.com/res/v1/web/search"
        self.assertEqual(BraveSearch("k", FakeHttp({url: resp(429)})).search("q"), [])
        self.assertEqual(BraveSearch("k", FakeHttp({url: resp(200, "not json")})).search("q"), [])

    def test_build_search(self):
        s = Settings(root=Path("."))
        self.assertIsInstance(build_search(s, FakeHttp({})), NoSearch)
        s.search.provider = "brave"
        s.search.api_key_env = "JOB_APPLIER_TEST_NO_SUCH_KEY"
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("JOB_APPLIER_TEST_NO_SUCH_KEY", None)
            self.assertIsInstance(build_search(s, FakeHttp({})), NoSearch)
        with mock.patch.dict(os.environ, {"JOB_APPLIER_TEST_NO_SUCH_KEY": "k"}):
            self.assertIsInstance(build_search(s, FakeHttp({})), BraveSearch)


if __name__ == "__main__":
    unittest.main()
