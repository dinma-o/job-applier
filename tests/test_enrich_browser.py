"""Description extraction for browser-fallback jobs: every route and every rejection (synthetic pages, no network)."""

from __future__ import annotations

import json
import unittest
from datetime import datetime, timezone
from unittest import mock

from job_applier.db import Database
from job_applier.fetchers import browser as B
from job_applier.fetchers.browser import (
    AtsRef, BrowserFallbackFetcher, EnrichRejected, Rendered, ats_refs, page_text, posting_url, prose_ok,
)
from job_applier.fetchers.jsonld import jsonld_description
from job_applier.models import AtsType, Company, Job, Stage
from job_applier.net import HttpError, HttpResponse
from job_applier.pipeline import ingest as I
from job_applier.pipeline.ingest import EnrichReport, enrich_missing

NOW = datetime(2026, 12, 14, 12, 0, tzinfo=timezone.utc)
CO = Company(company_id="acme", name="Acme", careers_url="https://acme.example/careers")

BODY = ("<h2>About the role</h2><p>" + "You will design, build and operate reliable software for our customers every day. " * 4 +
        "</p><h2>Responsibilities</h2><ul><li>Write and review production code with your team every week.</li>"
        "<li>Work with product managers to plan and ship new features for customers.</li></ul>"
        "<h2>Requirements</h2><p>Experience with Python, testing and distributed systems is expected from candidates.</p>")
COOKIE = '<div class="cookie-banner"><p>We use cookies to improve your experience on this website and for advertising. ' \
         'Accept all cookies or manage your consent preferences in the settings dialog below, thank you.</p></div>'
NAV = "<nav><a href='/a'>Home</a><a href='/b'>Careers</a><a href='/c'>About</a></nav>"


def page(inner: str, head: str = "") -> str:
    return f"<html><head><title>Job</title>{head}</head><body>{COOKIE}{NAV}{inner}<footer>Contact us. Privacy.</footer></body></html>"


def jsonld(desc: str, title: str = "Developer") -> str:
    return '<script type="application/ld+json">' + json.dumps(
        {"@context": "https://schema.org", "@type": "JobPosting", "title": title, "description": desc}) + "</script>"


class Resp:
    def __init__(self, body="", status=200, url=""):
        self.body, self.status, self.url = body, status, url

    def text(self):
        return self.body if isinstance(self.body, str) else json.dumps(self.body)

    def json(self):
        return self.body

    def raise_for_status(self):
        if self.status >= 400:
            raise HttpError(f"HTTP {self.status} for {self.url}")
        return self


class FakeHttp:
    def __init__(self, routes):
        self.routes, self.calls = routes, []

    def get(self, url, **kw):
        self.calls.append(url)
        for prefix, resp in self.routes.items():
            if url.startswith(prefix):
                return resp if isinstance(resp, Resp) else Resp(resp, url=url)
        return Resp("", 404, url)


def job(url="https://acme.example/careers/jobs/12345/developer", **kw) -> Job:
    base = dict(job_id="j1", company_id="acme", source="browser", source_job_id="12345", title="Developer",
                url=url, apply_url=url)
    base.update(kw)
    return Job(**base)


class NoRender:
    def __call__(self, url):
        raise AssertionError(f"should not render {url}")


class ExtractionRoutes(unittest.TestCase):
    def test_jsonld_description_escaped_html(self):
        esc = "&lt;p&gt;" + "Build things and ship them to customers with a great team. " * 8 + "&lt;/p&gt;&lt;h2&gt;Requirements&lt;/h2&gt;&lt;ul&gt;&lt;li&gt;Python&lt;/li&gt;&lt;/ul&gt;"
        got = page_text(page(jsonld(esc)), "https://acme.example/x", "Developer")
        self.assertEqual(got.route, "jsonld")
        self.assertIn("Requirements", got.text)
        self.assertNotIn("&lt;", got.text)
        self.assertNotIn("<p>", got.text)

    def test_jsonld_listing_with_several_postings_needs_title_match(self):
        two = jsonld("<p>" + "x " * 200 + "</p>", "Other") + jsonld("<p>" + "y " * 200 + "</p>", "Third")
        self.assertEqual(jsonld_description(two, "Developer"), "")
        self.assertTrue(jsonld_description(two, "other").startswith("x"))

    def test_main_container_drops_cookie_and_navigation(self):
        got = page_text(page(f"<main>{BODY}</main>"), "https://acme.example/x")
        self.assertEqual(got.route, "main")
        self.assertIn("Responsibilities", got.text)
        self.assertNotIn("cookies", got.text)
        self.assertNotIn("Careers", got.text.split("\n")[0])

    def test_description_class_container(self):
        got = page_text(page(f"<div class='wrap'><div class='job-description'>{BODY}</div><div>Share this job</div></div>"),
                        "https://acme.example/x")
        self.assertEqual(got.route, "description")
        self.assertNotIn("Share this job", got.text)

    def test_id_and_data_testid_description(self):
        for attr in ("id='job-description'", "data-testid='posting-description'"):
            got = page_text(page(f"<section {attr}>{BODY}</section>"), "https://acme.example/x")
            self.assertEqual(got.route, "description", attr)

    def test_block_fallback_picks_tightest_block_with_headings(self):
        inner = f"<div><div>Similar roles</div><div class='x'>{BODY}</div></div>"
        got = page_text(page(inner), "https://acme.example/x")
        self.assertEqual(got.route, "block")
        self.assertIn("About the role", got.text)
        self.assertNotIn("Similar roles", got.text)

    def test_truncated_to_max_length(self):
        big = "<main><h2>Responsibilities</h2>" + "".join(f"<p>{'Line of real prose about the work number %d. ' % i * 3}</p>" for i in range(1000)) + "</main>"
        self.assertLessEqual(len(page_text(page(big), "https://acme.example/x").text), B.MAX_DESCRIPTION_CHARS)


class Rejections(unittest.TestCase):
    def test_mega_menu_with_loose_words_is_not_a_posting(self):
        menu = "<div>" + "".join(f"<p>Explore our consulting solutions and the skills and experience of our people number {i} in detail.</p>" for i in range(12)) + "</div>"
        self.assertEqual(page_text(page(menu), "https://acme.example/x").reason, "no_text")

    def test_cookie_banner_only_is_never_a_description(self):
        html = f"<html><body><main>{COOKIE}</main></body></html>"
        got = page_text(html, "https://acme.example/x")
        self.assertEqual((got.text, got.reason), ("", "no_text"))
        self.assertFalse(prose_ok("We use cookies. " * 40))

    def test_short_or_keywordless_text_rejected(self):
        self.assertEqual(page_text(page("<main><p>Apply now for this exciting job.</p></main>"), "https://a.example/x").reason, "no_text")
        words = "<main><p>" + "Lovely weather today across the whole region and beyond the hills nearby. " * 8 + "</p></main>"
        self.assertEqual(page_text(page(words), "https://a.example/x").reason, "no_text")

    def test_listing_page_rejected(self):
        links = "".join(f"<li><a href='/careers/jobs/{1000 + i}/role-{i}'>Role {i}</a></li>" for i in range(20))
        got = page_text(page(f"<main><h2>Open roles</h2><ul>{links}</ul></main>"), "https://acme.example/careers")
        self.assertEqual((got.text, got.reason), ("", "listing"))

    def test_bot_wall_rejected(self):
        html = "<html><head><title>Just a moment...</title></head><body><h1>Verify you are human</h1><p>Checking your browser.</p></body></html>"
        got = page_text(html, "https://acme.example/x")
        self.assertEqual((got.text, got.reason), ("", "wall"))


class AtsRoutes(unittest.TestCase):
    def test_ref_detection(self):
        self.assertEqual(ats_refs("https://boards.greenhouse.io/spacex/jobs/89356450"), {AtsRef("greenhouse", "spacex", "89356450")})
        self.assertEqual(ats_refs('<a href="https://jobs.lever.co/acme/0a1b2c3d-1111-2222-3333-444455556666/apply">'),
                         {AtsRef("lever", "acme", "0a1b2c3d-1111-2222-3333-444455556666")})
        self.assertEqual(ats_refs('<iframe src="https://jobs.ashbyhq.com/tw/160763e5-5036-404e-9e79-f5c38b466168/application?embed=js">'),
                         {AtsRef("ashby", "tw", "160763e5-5036-404e-9e79-f5c38b466168")})
        html = '<script src="https://app.greenhouse.io/embed/job_board/js?for=fastly&amp;autoload=false"></script>'
        self.assertEqual(ats_refs(html, "https://f.example/jobs/apply?gh_jid=8446667"), {AtsRef("greenhouse", "fastly", "8446667")})
        self.assertEqual(ats_refs("https://acme.example/x"), set())

    def test_url_on_greenhouse_uses_api_without_loading_the_page(self):
        content = "&lt;p&gt;" + "Own the reliability of our servers and the data centers around the world. " * 5 + "&lt;/p&gt;&lt;h2&gt;Requirements&lt;/h2&gt;"
        http = FakeHttp({"https://boards-api.greenhouse.io/v1/boards/spacex/jobs/89356450": {"content": content}})
        f = BrowserFallbackFetcher(renderer=NoRender())
        out = f.enrich(job("https://boards.greenhouse.io/spacex/jobs/89356450"), CO, http)
        self.assertIn("Requirements", out.description_text)
        self.assertEqual(len(http.calls), 1)

    def test_company_page_framing_one_ashby_posting_follows_the_api(self):
        uid = "160763e5-5036-404e-9e79-f5c38b466168"
        shell = page(f'<main><p>Apply</p><iframe src="https://jobs.ashbyhq.com/tw/{uid}/application?embed=js"></iframe></main>')
        plain = "Lead the advisory work for our clients and grow the practice. " * 8 + "\nRequirements\nExperience advising clients."
        http = FakeHttp({"https://acme.example/careers/jobs/": shell,
                         "https://api.ashbyhq.com/posting-api/job-board/tw": {"jobs": [{"id": "other"}, {"id": uid, "descriptionPlain": plain}]}})
        out = BrowserFallbackFetcher(renderer=NoRender()).enrich(job(), CO, http)
        self.assertIn("Requirements", out.description_text)

    def test_two_different_postings_are_not_followed(self):
        a, b = "0a1b2c3d-1111-2222-3333-444455556666", "0a1b2c3d-1111-2222-3333-444455557777"
        shell = page(f'<a href="https://jobs.lever.co/x/{a}">a</a><a href="https://jobs.lever.co/x/{b}">b</a>')
        rendered = Rendered(url="https://acme.example/x", html=shell)
        http = FakeHttp({"https://acme.example/": shell})
        with self.assertRaises(EnrichRejected) as cm:
            BrowserFallbackFetcher(renderer=lambda u: rendered).enrich(job(), CO, http)
        self.assertEqual(cm.exception.reason, "no_text")


class EnrichFlow(unittest.TestCase):
    def test_plain_http_page_needs_no_browser(self):
        http = FakeHttp({"https://acme.example/careers/jobs/": page(f"<main>{BODY}</main>")})
        out = BrowserFallbackFetcher(renderer=NoRender()).enrich(job(), CO, http)
        self.assertIn("Responsibilities", out.description_text)

    def test_js_shell_falls_back_to_rendered_page(self):
        http = FakeHttp({"https://acme.example/careers/jobs/": "<html><body><div id='root'></div></body></html>"})
        seen = []

        def render(url):
            seen.append(url)
            return Rendered(url=url, html=page(f"<main>{BODY}</main>"))

        out = BrowserFallbackFetcher(renderer=render).enrich(job(), CO, http)
        self.assertEqual(len(seen), 1)
        self.assertIn("Requirements", out.description_text)

    def test_rendered_wall_is_reported(self):
        wall = "<html><head><title>Access denied</title></head><body>Access denied. Request blocked.</body></html>"
        http = FakeHttp({"https://acme.example/": "<html></html>"})
        with self.assertRaises(EnrichRejected) as cm:
            BrowserFallbackFetcher(renderer=lambda u: Rendered(url=u, html=wall)).enrich(job(), CO, http)
        self.assertEqual(cm.exception.reason, "wall")

    def test_http_wall_page_is_not_rendered(self):
        wall = "<html><head><title>Just a moment...</title></head><body>Verify you are human</body></html>"
        with self.assertRaises(EnrichRejected) as cm:
            BrowserFallbackFetcher(renderer=NoRender()).enrich(job(), CO, FakeHttp({"https://acme.example/": wall}))
        self.assertEqual(cm.exception.reason, "wall")

    def test_http_403_is_a_wall_and_429_is_rate_limited(self):
        for status, reason in ((403, "wall"), (429, "rate_limited")):
            http = FakeHttp({"https://acme.example/": Resp("", status)})
            with self.assertRaises(EnrichRejected) as cm:
                BrowserFallbackFetcher(renderer=NoRender()).enrich(job(), CO, http)
            self.assertEqual(cm.exception.reason, reason)
            self.assertIn(str(status), str(cm.exception))  # enrich_missing's retry looks for "429"

    def test_listing_page_rejected(self):
        links = "".join(f"<li><a href='/careers/jobs/{2000 + i}/r'>Role number {i}</a></li>" for i in range(15))
        http = FakeHttp({"https://acme.example/": page(f"<main><ul>{links}</ul></main>")})
        with self.assertRaises(EnrichRejected) as cm:
            BrowserFallbackFetcher(renderer=NoRender()).enrich(job(), CO, http)
        self.assertEqual(cm.exception.reason, "listing")

    def test_posting_url_rewrites_and_listing_urls(self):
        uid = "ce50ce64-bce7-40e5-8b07-362045e73ad1"
        self.assertEqual(posting_url(job("https://x.careers.hibob.com/", source_job_id=uid), CO), f"https://x.careers.hibob.com/jobs/{uid}")
        board = "https://recruiting.ultipro.ca/ABC123/JobBoard/664818ff-3594-4bec-9f30-3394e59e19f3/?q=&o=postedDateDesc"
        self.assertEqual(posting_url(job(board, source_job_id=uid), CO),
                         f"https://recruiting.ultipro.ca/ABC123/JobBoard/664818ff-3594-4bec-9f30-3394e59e19f3/OpportunityDetail?opportunityId={uid}")
        self.assertEqual(posting_url(job("https://secure.collage.co/jobs/n/64644/apply"), CO), "https://secure.collage.co/jobs/n/64644")
        with self.assertRaises(EnrichRejected) as cm:
            posting_url(job("https://acme.example/careers/"), CO)
        self.assertEqual(cm.exception.reason, "listing")
        with self.assertRaises(EnrichRejected):
            posting_url(job("https://other.example/"), CO)

    def test_non_browser_job_untouched(self):
        j = job(source="workday")
        self.assertIs(BrowserFallbackFetcher(renderer=NoRender()).enrich(j, CO, FakeHttp({})), j)


class EnrichMissingTests(unittest.TestCase):
    def setUp(self):
        self.db = Database(":memory:")
        self.addCleanup(self.db.close)
        self.db.upsert_company(Company(company_id="acme", name="Acme", careers_url="https://acme.example/careers", ats_type=AtsType.NONE))

    def add(self, n, title, url=None):
        j = Job(job_id=f"j{n}", company_id="acme", source="browser", source_job_id=str(n), title=title,
                url=url or f"https://acme.example/careers/jobs/{n}00/x", apply_url="")
        self.db.upsert_seen_jobs([j], now=NOW.isoformat())
        self.db.set_stage(j.job_id, Stage.PASSED_FILTER)
        return j

    def run_enrich(self, outcomes, **kw):
        order = []

        class Fake(BrowserFallbackFetcher):
            def enrich(inner, job, company, http):
                order.append(job.title)
                out = outcomes.get(job.title, "ok")
                if out == "ok":
                    return B.dataclasses.replace(job, description_text="Responsibilities and requirements. " * 20)
                if out == "same":
                    return job
                raise EnrichRejected(out, "x")

        rep = EnrichReport()
        with mock.patch.object(I, "get_fetcher", lambda ats: Fake(renderer=NoRender())), mock.patch.object(I, "_sleep", lambda d: None):
            res = enrich_missing(self.db, object(), now=NOW, report=rep, **kw)
        return res, rep, order

    def test_reasons_are_counted(self):
        for n, t in enumerate(["ok", "wall", "no_text", "rate_limited", "same"]):
            self.add(n, t)
        (enriched, missing), rep, _ = self.run_enrich({"wall": "wall", "no_text": "no_text", "rate_limited": "rate_limited", "same": "same"})
        self.assertEqual((enriched, missing), (1, 4))
        self.assertEqual(rep.reasons, {"wall": 1, "no_text": 2, "rate_limited": 1})

    def test_shared_listing_url_is_skipped_without_a_page_load(self):
        for n in range(3):
            self.add(n, f"T{n}", url="https://acme.example/careers/all")
        _, rep, order = self.run_enrich({})
        self.assertEqual(order, [])
        self.assertEqual(rep.reasons, {"listing": 3})

    def test_cap_and_priority(self):
        for n, t in enumerate(["Plumber", "Data Scientist", "Python Developer", "Cook"]):
            self.add(n, t)
        (enriched, missing), rep, order = self.run_enrich({}, browser_limit=2, priority_terms=["developer", "data"])
        self.assertEqual(sorted(order), ["Data Scientist", "Python Developer"])
        self.assertEqual((enriched, missing, rep.reasons, rep.browser_attempts), (2, 2, {"over_cap": 2}, 2))

    def test_default_cap_is_60(self):
        self.assertEqual(I.BROWSER_ENRICH_PER_RUN, 60)
        from job_applier.config import IngestSettings
        self.assertEqual(IngestSettings().browser_enrich_per_run, 60)


if __name__ == "__main__":
    unittest.main()
