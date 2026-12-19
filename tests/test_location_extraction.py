"""Location recovery: Workday detail parsing, the Canada-facet marker, browser/JSON-LD extraction, `relocate`.

No network: fakes only. Companies are Acme / Exampleton."""

from __future__ import annotations

import json
import unittest
from dataclasses import replace
from datetime import datetime, timezone

from job_applier.db import Database
from job_applier.fetchers.base import FetchError
from job_applier.fetchers.browser import (BrowserFallbackFetcher, EnrichRejected, Rendered, jobs_from_links,
                                          location_from_page)
from job_applier.fetchers.jsonld import JsonLdFetcher, posting_location
from job_applier.fetchers.workday import WorkdayFetcher, detail_location, set_pacer
from job_applier.models import AtsType, Company, Criteria, Job, Remote, Stage
from job_applier.net import HttpResponse
from job_applier.pipeline.filter import CANADA_FACET, location_status
from job_applier.pipeline.relocate import candidates, format_report, relocate
from tests.test_workday_pacing import HOST, FakeTime, ScriptedHttp, company, r

NOW = datetime(2026, 12, 19, 12, 0, tzinfo=timezone.utc)
CRIT = Criteria(title_include=["engineer"], title_exclude=["senior"],
                locations_include=["Canada", "Toronto", "Calgary", "ON", "AB", "Remote - Canada"],
                locations_ambiguous=["London"])


def wjob(n=1, location="2 Locations", scope="", stage=None, title="Software Engineer") -> Job:
    path = f"/job/Multiple/E-{n}_JR{n}"
    return Job(job_id=Job.make_id("acme", "workday", path), company_id="acme", source="workday",
               source_job_id=path, title=title, location=location, url=f"https://{HOST}/Careers{path}",
               location_scope=scope)


def detail(location="Toronto, ON", extra=(), country="Canada") -> dict:
    info = {"location": location, "additionalLocations": list(extra), "jobDescription": "<p>x</p>",
            "externalUrl": f"https://{HOST}/Careers/x"}
    if country:
        info["country"] = {"descriptor": country}
    return {"jobPostingInfo": info}


class WorkdayDetailLocationTests(unittest.TestCase):
    def test_single_location_gets_the_country(self):
        self.assertEqual(detail_location(detail("Toronto, ON")["jobPostingInfo"]), "Toronto, ON, Canada")

    def test_country_is_not_repeated(self):
        self.assertEqual(detail_location(detail("Toronto, Canada")["jobPostingInfo"]), "Toronto, Canada")

    def test_additional_locations_are_joined(self):
        info = detail("Toronto, ON", ["Calgary, AB, Canada", "Toronto, ON"])["jobPostingInfo"]
        self.assertEqual(detail_location(info), "Toronto, ON, Canada; Calgary, AB, Canada; Toronto, ON")

    def test_no_location_fields_gives_empty(self):
        self.assertEqual(detail_location({"jobDescription": "x"}), "")
        self.assertEqual(detail_location({"country": {"descriptor": "Canada"}}), "")

    def test_enrich_replaces_a_placeholder_with_the_full_list(self):
        http = ScriptedHttp([r(200, detail("Toronto, ON", ["Calgary, AB"]))])
        set_pacer(http, FakeTime().pacer())
        out = WorkdayFetcher().enrich(wjob(), company(), http)
        self.assertEqual(out.location, "Toronto, ON, Canada; Calgary, AB")
        self.assertEqual(location_status(out, CRIT), "ok")


def facet_page(n=2, loc="2 Locations"):
    return {"facets": [{"facetParameter": "locationCountry", "values": [{"descriptor": "Canada", "id": "abc"}]}],
            "jobPostings": [{"title": f"Engineer {i}", "externalPath": f"/job/Multiple/E-{i}_JR{i}",
                             "locationsText": loc, "postedOn": "Posted Today"} for i in range(n)]}


class FacetScopeTests(unittest.TestCase):
    def fetch(self, body):
        http = ScriptedHttp([r(200, body)])
        set_pacer(http, FakeTime().pacer())
        return WorkdayFetcher().fetch(company(), http, search_terms=["engineer"])

    def test_facet_mode_marks_jobs_canada_scoped(self):
        jobs = self.fetch(facet_page())
        self.assertEqual({j.location_scope for j in jobs}, {CANADA_FACET})

    def test_search_term_mode_leaves_scope_empty(self):
        body = facet_page()
        body["facets"] = []
        jobs = self.fetch(body)
        self.assertEqual({j.location_scope for j in jobs}, {""})

    def test_unfetchable_facet_job_counts_as_canada(self):
        j = wjob(scope=CANADA_FACET)
        self.assertEqual(location_status(j, CRIT), "ok")
        self.assertEqual(location_status(replace(j, location=""), CRIT), "ok")

    def test_search_term_job_stays_provisional(self):
        self.assertEqual(location_status(wjob(), CRIT), "provisional")
        self.assertEqual(location_status(wjob(location=""), CRIT), "provisional")

    def test_marker_never_overrides_a_real_non_canadian_location(self):
        self.assertEqual(location_status(wjob(location="Austin, TX, United States", scope=CANADA_FACET), CRIT), "out")

    def test_scope_is_stored_and_survives_a_listing_without_it(self):
        db = Database(":memory:")
        self.addCleanup(db.close)
        db.upsert_company(company())
        db.upsert_seen_jobs([wjob(scope=CANADA_FACET)], now=NOW.isoformat())
        db.upsert_seen_jobs([wjob(scope="")], now=NOW.isoformat())
        self.assertEqual(db.get_job(wjob().job_id).job.location_scope, CANADA_FACET)


class JsonLdLocationTests(unittest.TestCase):
    def test_array_of_places(self):
        p = {"jobLocation": [{"address": {"addressLocality": "Toronto", "addressRegion": "ON", "addressCountry": "CA"}},
                             {"address": {"addressLocality": "Calgary", "addressRegion": "AB",
                                          "addressCountry": {"name": "Canada"}}}]}
        self.assertEqual(posting_location(p), "Toronto, ON, Canada; Calgary, AB, Canada")

    def test_canada_requirement_alone(self):
        self.assertEqual(posting_location({"applicantLocationRequirements": {"@type": "Country", "name": "Canada"}}),
                         "Canada")

    def test_telecommute_with_canada_requirement(self):
        p = {"jobLocationType": "TELECOMMUTE", "applicantLocationRequirements": [{"name": "Canada"}]}
        self.assertEqual(posting_location(p), "Remote - Canada")

    def test_job_location_wins_over_requirements(self):
        p = {"jobLocation": {"address": "Ottawa, ON"}, "applicantLocationRequirements": {"name": "Canada"}}
        self.assertEqual(posting_location(p), "Ottawa, ON")

    def test_nothing_stated_is_empty(self):
        self.assertEqual(posting_location({"jobLocationType": "TELECOMMUTE"}), "")
        self.assertEqual(posting_location({}), "")

    def test_fetcher_job_carries_the_remote_canada_location(self):
        page = ('<script type="application/ld+json">' + json.dumps({
            "@type": "JobPosting", "title": "Engineer", "url": "https://acme.example/j/1",
            "jobLocationType": "TELECOMMUTE", "applicantLocationRequirements": {"@type": "Country", "name": "Canada"},
        }) + "</script>")

        class Http:
            def get(self, url, *, params=None, headers=None, max_bytes=None):
                return HttpResponse(status=200, url=url, headers={}, body=page.encode())

        co = Company(company_id="acme", name="Acme", careers_url="https://acme.example/careers")
        (job,) = JsonLdFetcher().fetch(co, Http(), search_terms=[])
        self.assertEqual((job.location, job.remote), ("Remote - Canada", Remote.REMOTE))


def ld_page(**posting) -> str:
    return '<html><script type="application/ld+json">' + json.dumps({"@type": "JobPosting", "title": "Engineer",
                                                                    **posting}) + "</script></html>"


class BrowserLocationTests(unittest.TestCase):
    def test_json_ld_job_location(self):
        html = ld_page(jobLocation={"address": {"addressLocality": "Toronto", "addressRegion": "ON",
                                                "addressCountry": "Canada"}})
        self.assertEqual(location_from_page(html, "Engineer"), "Toronto, ON, Canada")

    def test_workday_markup(self):
        html = '<div data-automation-id="locations"><dl><dt>locations</dt><dd>Calgary, AB</dd></dl></div>'
        self.assertEqual(location_from_page(html), "Calgary, AB")

    def test_icims_and_successfactors_markup(self):
        self.assertEqual(location_from_page('<dl><dt>Location</dt><dd class="iCIMS_JobHeaderField">CA-ON-Toronto</dd></dl>'),
                         "CA-ON-Toronto")
        self.assertEqual(location_from_page('<span class="jobGeoLocation">Ottawa, ON, CA</span>'), "Ottawa, ON, CA")

    def test_microdata(self):
        html = '<span itemprop="jobLocation"><span itemprop="addressLocality">Halifax, NS</span></span>'
        self.assertEqual(location_from_page(html), "Halifax, NS")

    def test_labelled_line_and_label_then_value(self):
        self.assertEqual(location_from_page("<main><p>Location: Vancouver, BC</p></main>"), "Vancouver, BC")
        self.assertEqual(location_from_page("<main><p>Location</p><p>Montreal, QC</p></main>"), "Montreal, QC")

    def test_never_guesses(self):
        self.assertEqual(location_from_page("<html><body><h1>Engineer</h1><p>Join our team in a great city.</p></body></html>"), "")
        self.assertEqual(location_from_page('<div class="location-filter">All locations</div>'), "")
        self.assertEqual(location_from_page('<span class="job-location">2 Locations</span>'), "")
        self.assertEqual(location_from_page(""), "")

    def test_card_with_a_location_label(self):
        anchors = [{"href": "/jobs/12345", "text": "Software Engineer",
                    "context": "Software Engineer\nLocation: Toronto, ON\nFull time"}]
        co = Company(company_id="acme", name="Acme")
        (job,) = jobs_from_links(co, anchors, "https://acme.example/careers")
        self.assertEqual(job.location, "Toronto, ON")

    def test_card_without_a_location_stays_empty(self):
        anchors = [{"href": "/jobs/12345", "text": "Software Engineer", "context": "Software Engineer\nFull time"}]
        (job,) = jobs_from_links(Company(company_id="acme", name="Acme"), anchors, "https://acme.example/careers")
        self.assertEqual(job.location, "")

    def test_detail_location_over_http_then_render_fallback(self):
        co = Company(company_id="acme", name="Acme", careers_url="https://acme.example/careers")
        job = Job(job_id="acme:browser:1", company_id="acme", source="browser", source_job_id="1", title="Engineer",
                  url="https://acme.example/jobs/12345")
        pages = {"https://acme.example/jobs/12345": "<html><p>nothing here</p></html>"}

        class Http:
            def get(self, url, *, params=None, headers=None, max_bytes=None):
                return HttpResponse(status=200, url=url, headers={}, body=pages[url].encode())

        rendered = []

        def render(url):
            rendered.append(url)
            return Rendered(url=url, html="<p>Location: Calgary, AB</p>")

        f = BrowserFallbackFetcher(renderer=render, detail_renderer=render)
        self.assertEqual(f.detail_location(job, co, Http()), "Calgary, AB")
        self.assertEqual(len(rendered), 1)
        pages["https://acme.example/jobs/12345"] = ld_page(jobLocation={"address": "Toronto, ON"})
        self.assertEqual(f.detail_location(job, co, Http()), "Toronto, ON")
        self.assertEqual(len(rendered), 1)  # JSON-LD over HTTP: no render needed

    def test_listing_url_is_rejected_not_fetched(self):
        co = Company(company_id="acme", name="Acme", careers_url="https://acme.example/careers")
        job = Job(job_id="acme:browser:1", company_id="acme", source="browser", source_job_id="1", title="Engineer",
                  url="https://acme.example/careers")
        with self.assertRaises(EnrichRejected):
            BrowserFallbackFetcher().detail_location(job, co, object())

    def test_with_text_fills_only_a_missing_location(self):
        html = "<p>Location: Calgary, AB</p>"
        empty = Job(job_id="a", company_id="acme", source="browser", source_job_id="1", title="Engineer")
        self.assertEqual(BrowserFallbackFetcher._with_text(empty, "text", html).location, "Calgary, AB")
        real = replace(empty, location="Toronto, ON")
        self.assertEqual(BrowserFallbackFetcher._with_text(real, "text", html).location, "Toronto, ON")


class NoCalls:
    """An http client that fails the test if touched."""

    def get(self, *a, **k):
        raise AssertionError("network call in a dry run")

    post_json = get


class RelocateTests(unittest.TestCase):
    def setUp(self):
        self.db = Database(":memory:")
        self.addCleanup(self.db.close)
        self.db.upsert_company(company())
        self.db.upsert_company(Company(company_id="exampleton", name="Exampleton", ats_type=AtsType.NONE,
                                       careers_url="https://exampleton.example/careers"))

    def add(self, job, stage=Stage.PROVISIONAL):
        self.db.upsert_seen_jobs([job], now=NOW.isoformat())
        self.db.set_stage(job.job_id, stage)
        return job

    def http(self, *bodies):
        http = ScriptedHttp([r(200, b) if not isinstance(b, HttpResponse) else b for b in bodies])
        set_pacer(http, FakeTime().pacer())
        return http

    def run_relocate(self, http, **kw):
        wd = kw.pop("workday", WorkdayFetcher())
        return relocate(self.db, CRIT, http, now=NOW, workday=wd, sleep=lambda s: None, **kw)

    def test_updates_location_and_rejudges_to_passed(self):
        j = self.add(wjob())
        rep = self.run_relocate(self.http(detail("Toronto, ON", ["Calgary, AB"])))
        got = self.db.get_job(j.job_id)
        self.assertEqual(got.job.location, "Toronto, ON, Canada; Calgary, AB")
        self.assertEqual(got.stage, Stage.PASSED_FILTER)
        self.assertEqual((rep.updated, rep.stages["passed_filter"]), (1, 1))

    def test_non_canadian_location_is_filtered_with_a_code(self):
        j = self.add(wjob())
        rep = self.run_relocate(self.http(detail("Austin, TX", country="United States")))
        got = self.db.get_job(j.job_id)
        self.assertEqual(got.stage, Stage.FILTERED_OUT)
        self.assertEqual(got.filter_code, "NON_CANADA")
        self.assertEqual(sum(rep.codes.values()), 1)

    def test_page_without_a_location_leaves_the_job_alone(self):
        j = self.add(wjob(scope=CANADA_FACET))
        rep = self.run_relocate(self.http({"jobPostingInfo": {"jobDescription": "<p>x</p>"}}))
        got = self.db.get_job(j.job_id)
        self.assertEqual((got.job.location, got.stage, rep.updated, rep.unchanged), ("2 Locations", Stage.PROVISIONAL, 0, 1))

    def test_a_placeholder_answer_never_blanks_or_replaces(self):
        j = self.add(wjob(location="Toronto, ON, Canada"), Stage.PASSED_FILTER)
        self.assertEqual(candidates(self.db), [])  # a real location is not a candidate at all
        self.db.upsert_seen_jobs([replace(j, location="2 Locations")], now=NOW.isoformat())
        self.db.upsert_seen_jobs([replace(j, location="")], now=NOW.isoformat())
        self.assertEqual(self.db.get_job(j.job_id).job.location, "Toronto, ON, Canada")

    def test_failures_are_counted_and_do_not_stop_the_batch(self):
        self.add(wjob(1))
        self.add(wjob(2))
        http = self.http(HttpResponse(status=404, url="", headers={}, body=b"{}"), detail("Toronto, ON"))
        rep = self.run_relocate(http)
        self.assertEqual((rep.failed, rep.updated), (1, 1))

    def test_rate_limit_stops_that_company_only(self):
        for n in (1, 2, 3):
            self.add(wjob(n))
        wd = WorkdayFetcher()

        def boom(job, co, http):
            from job_applier.fetchers._common import RateLimitedError
            raise RateLimitedError("HTTP 429")

        wd.detail_info = boom
        rep = self.run_relocate(NoCalls(), workday=wd)
        self.assertEqual((rep.rate_limited, rep.skipped, rep.updated), (1, 2, 0))

    def test_filtered_out_and_other_sources_are_not_candidates_of_workday(self):
        self.add(wjob(1), Stage.FILTERED_OUT)
        self.add(wjob(2))
        self.assertEqual([s.job.source_job_id for s in candidates(self.db, source="workday")], [wjob(2).source_job_id])

    def test_limit_and_workday_first(self):
        b = Job(job_id="exampleton:browser:1", company_id="exampleton", source="browser", source_job_id="1",
                title="Engineer", url="https://exampleton.example/jobs/12345")
        self.add(b)
        self.add(wjob(1))
        self.add(wjob(2))
        rep = self.run_relocate(self.http(detail("Toronto, ON")), limit=1)
        self.assertEqual(rep.selected["workday"], 1)
        self.assertEqual(rep.selected["browser"], 0)
        self.assertEqual(rep.skipped, 2)

    def test_browser_job_is_relocated_through_the_page(self):
        b = self.add(Job(job_id="exampleton:browser:1", company_id="exampleton", source="browser", source_job_id="1",
                         title="Engineer", url="https://exampleton.example/jobs/12345"))

        class Http:
            def get(self, url, *, params=None, headers=None, max_bytes=None):
                return HttpResponse(status=200, url=url, headers={}, body=ld_page(
                    jobLocation={"address": "Calgary, AB"}).encode())

        rep = self.run_relocate(Http(), source="browser", browser=BrowserFallbackFetcher(renderer=lambda u: 1 / 0))
        self.assertEqual(self.db.get_job(b.job_id).job.location, "Calgary, AB")
        self.assertEqual(self.db.get_job(b.job_id).stage, Stage.PASSED_FILTER)
        self.assertEqual(rep.updated, 1)

    def test_dry_run_makes_no_calls_and_writes_nothing(self):
        self.add(wjob(1))
        self.add(wjob(2, location=""))
        self.add(Job(job_id="exampleton:jsonld:1", company_id="exampleton", source="jsonld", source_job_id="1",
                     title="Engineer", url="https://exampleton.example/j/1"))
        rep = relocate(self.db, CRIT, NoCalls(), dry_run=True, now=NOW)
        self.assertEqual(dict(rep.candidates), {"workday": 2, "jsonld": 1})
        self.assertEqual(rep.updated + rep.failed, 0)
        self.assertEqual(self.db.get_job(wjob(1).job_id).job.location, "2 Locations")
        self.assertIn("Dry run", "\n".join(format_report(rep)))


if __name__ == "__main__":
    unittest.main()
