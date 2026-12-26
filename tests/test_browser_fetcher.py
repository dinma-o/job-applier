"""The browser fallback fetcher: extraction from rendered pages (no network, no browser needed)."""

from __future__ import annotations

import unittest

from job_applier.fetchers.base import FetchError
from job_applier.fetchers.browser import (
    BrowserFallbackFetcher, Rendered, extract_jobs, jobs_from_json, jobs_from_links, listing_link,
)
from job_applier.models import AtsType, Company

CO = Company(company_id="acme", name="Acme", careers_url="https://acme.example/careers")
PAGE = "https://acme.example/careers"


class JsonExtractionTests(unittest.TestCase):
    def test_finds_job_list_in_nested_api_json(self):
        payload = {"data": {"results": [
            {"id": 11, "title": "Software Developer", "location": {"city": "Calgary", "region": "AB"}, "url": "/jobs/11/dev"},
            {"id": 12, "title": "Data Engineer Intern", "locations": ["Toronto, ON", "Remote"], "url": "/jobs/12/data"},
            {"id": 13, "title": "Field Technician", "location": "Edmonton, AB", "url": "https://acme.example/jobs/13/tech"},
        ], "total": 3}}
        jobs = jobs_from_json(CO, payload, PAGE)
        self.assertEqual([j.title for j in jobs], ["Software Developer", "Data Engineer Intern", "Field Technician"])
        self.assertEqual(jobs[0].url, "https://acme.example/jobs/11/dev")
        self.assertEqual(jobs[0].location, "Calgary, AB")
        self.assertEqual(jobs[1].location, "Toronto, ON; Remote")
        self.assertEqual({j.source for j in jobs}, {"browser"})
        self.assertEqual(len({j.job_id for j in jobs}), 3)

    def test_ignores_json_that_is_not_a_job_list(self):
        self.assertEqual(jobs_from_json(CO, {"menu": [{"name": "Home", "url": "/"}, {"name": "About", "url": "/jobs/201/a", "location": "Calgary"}]}, PAGE), [])
        self.assertEqual(jobs_from_json(CO, [{"title": "Only one", "id": 1}], PAGE), [])  # a single record is not a list
        self.assertEqual(jobs_from_json(CO, "text", PAGE), [])

    def test_hostile_json_is_bounded(self):
        deep: object = {"title": "x" * 10, "id": 1}
        for _ in range(50):
            deep = {"next": deep}
        self.assertEqual(jobs_from_json(CO, deep, PAGE), [])


class LinkExtractionTests(unittest.TestCase):
    def test_keeps_posting_links_and_drops_navigation(self):
        anchors = [
            {"href": "https://acme.example/jobs/12345/software-developer", "text": "Software Developer",
             "context": "Software Developer\nCalgary, AB\nFull time"},
            {"href": "https://acme.example/jobs/", "text": "Search jobs", "context": ""},
            {"href": "https://acme.example/careers", "text": "Careers", "context": ""},
            {"href": "https://acme.example/about", "text": "About us and our long story here", "context": ""},
            {"href": "https://www.linkedin.com/company/acme/jobs/777", "text": "Follow us on LinkedIn today", "context": ""},
            {"href": "mailto:hr@acme.example", "text": "Email HR for roles", "context": ""},
            {"href": "https://acme.example/jobs/12345/software-developer#apply", "text": "Software Developer", "context": ""},
        ]
        jobs = jobs_from_links(CO, anchors, PAGE)
        self.assertEqual([j.title for j in jobs], ["Software Developer"])
        self.assertEqual(jobs[0].location, "Calgary, AB")

    def test_a_job_path_without_an_id_is_not_a_posting(self):
        anchors = [{"href": "https://acme.example/jobs/students", "text": "Students and new graduates", "context": ""}]
        self.assertEqual(jobs_from_links(CO, anchors, PAGE), [])


class ExtractOrderTests(unittest.TestCase):
    LD = ('<script type="application/ld+json">{"@type":"JobPosting","title":"Rendered Dev","url":"https://acme.example/j/1",'
          '"identifier":"J1","jobLocation":{"address":{"addressLocality":"Calgary","addressRegion":"AB"}}}</script>')

    def test_json_ld_in_the_rendered_page_wins_over_everything(self):
        page = Rendered(url=PAGE, html=self.LD,
                        json_payloads=[[{"id": 1, "title": "From API one", "url": "/jobs/201/a", "location": "Calgary"}, {"id": 2, "title": "From API two", "url": "/jobs/202/b", "location": "Calgary"}]],
                        anchors=[{"href": "https://acme.example/jobs/999/x", "text": "From a link", "context": ""}])
        self.assertEqual([j.title for j in extract_jobs(CO, page)], ["Rendered Dev"])

    def test_falls_through_to_api_json_then_links(self):
        api = Rendered(url=PAGE, json_payloads=[[{"id": 1, "title": "From API one", "url": "/jobs/201/a", "location": "Calgary"}, {"id": 2, "title": "From API two", "url": "/jobs/202/b", "location": "Calgary"}]],
                       anchors=[{"href": "https://acme.example/jobs/999/x", "text": "From a link", "context": ""}])
        self.assertEqual([j.title for j in extract_jobs(CO, api)], ["From API one", "From API two"])
        links = Rendered(url=PAGE, anchors=api.anchors)
        self.assertEqual([j.title for j in extract_jobs(CO, links)], ["From a link"])


class _FakeJsonLd:
    def __init__(self, jobs=None, error=None):
        self.jobs, self.error = jobs or [], error

    def fetch(self, company, http, *, search_terms):
        if self.error:
            raise self.error
        return self.jobs


class FetcherFlowTests(unittest.TestCase):
    def _fetcher(self, jsonld, rendered):
        calls: list[str] = []
        f = BrowserFallbackFetcher(renderer=lambda url: (calls.append(url), rendered)[1])
        f._jsonld = jsonld
        return f, calls

    def test_plain_json_ld_result_is_used_without_opening_a_browser(self):
        marker = object()
        f, calls = self._fetcher(_FakeJsonLd(jobs=[marker]), Rendered(url=PAGE))
        self.assertEqual(f.fetch(CO, None, search_terms=[]), [marker])
        self.assertEqual(calls, [])

    def test_empty_or_failed_plain_fetch_falls_back_to_the_browser(self):
        rendered = Rendered(url=PAGE, anchors=[{"href": "https://acme.example/jobs/555/dev", "text": "Backend Developer", "context": ""}])
        for jsonld in (_FakeJsonLd(), _FakeJsonLd(error=FetchError("HTTP 403"))):
            f, calls = self._fetcher(jsonld, rendered)
            self.assertEqual([j.title for j in f.fetch(CO, None, search_terms=[])], ["Backend Developer"])
            self.assertEqual(calls, [PAGE])

    def test_company_without_a_url_is_an_error_not_zero_jobs(self):
        f, _ = self._fetcher(_FakeJsonLd(), Rendered(url=PAGE))
        with self.assertRaises(FetchError):
            f.fetch(Company(company_id="x", name="X"), None, search_terms=[])

    def test_registry_uses_it_for_custom_careers_sites(self):
        from job_applier.fetchers.registry import get_fetcher
        self.assertIsInstance(get_fetcher(AtsType.NONE), BrowserFallbackFetcher)


if __name__ == "__main__":
    unittest.main()


class RealBrowserTest(unittest.TestCase):
    """One end-to-end check with a real headless browser on a page that draws its jobs with JavaScript."""

    def test_js_rendered_page_and_json_endpoint(self):
        try:
            from playwright.sync_api import sync_playwright  # noqa: F401
        except ImportError:
            self.skipTest("playwright not installed")
        import http.server, json, threading
        from job_applier.fetchers.browser import render_with_playwright

        page = """<html><body><div id=app>Loading...</div><script>
          fetch('/api/jobs').then(r => r.json()).then(d => {
            document.getElementById('app').innerHTML = d.jobs.map(j =>
              '<li><a href="/jobs/' + j.id + '/x">' + j.title + '</a><span>' + j.loc + '</span></li>').join('');});
        </script></body></html>"""
        data = {"jobs": [{"id": 1001, "title": "Software Developer", "loc": "Calgary, AB", "url": "/jobs/1001/x"},
                         {"id": 1002, "title": "Data Analyst", "loc": "Remote, Canada", "url": "/jobs/1002/x"}]}

        class H(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                body, ctype = ((json.dumps(data), "application/json") if self.path.startswith("/api")
                               else (page, "text/html"))
                self.send_response(200); self.send_header("Content-Type", ctype); self.end_headers()
                self.wfile.write(body.encode())

            def log_message(self, *a):
                pass

        srv = http.server.HTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.shutdown)
        url = f"http://127.0.0.1:{srv.server_port}/careers"
        rendered = render_with_playwright(url, timeout_ms=15000, load_more=0, allow_private=True)
        jobs = extract_jobs(CO, rendered)
        self.assertEqual(sorted(j.title for j in jobs), ["Data Analyst", "Software Developer"])
        self.assertTrue(all(j.url.startswith("http://127.0.0.1") for j in jobs))


class FalsePositiveTests(unittest.TestCase):
    def test_cookie_and_menu_config_json_is_not_a_job_list(self):
        consent = {"groups": [{"id": "C0001", "name": "Strictly necessary"}, {"id": "C0002", "name": "GDPR with performance"},
                              {"id": "C0003", "name": "Targeting cookies"}]}
        self.assertEqual(jobs_from_json(CO, consent, PAGE), [])
        menu = [{"name": "Engineering", "url": "/teams/eng", "id": 1}, {"name": "Design", "url": "/teams/design", "id": 2}]
        self.assertEqual(jobs_from_json(CO, menu, PAGE), [])

    def test_name_key_counts_when_the_link_is_a_posting(self):
        rows = [{"name": "Backend Developer", "url": "/jobs/501/backend", "id": 501},
                {"name": "Data Engineer", "url": "/jobs/502/data", "id": 502}]
        self.assertEqual(len(jobs_from_json(CO, rows, PAGE)), 2)


class NavigationJsonTests(unittest.TestCase):
    def test_site_navigation_and_social_json_is_not_postings(self):
        nav = [{"title": "Quick Links", "url": "/search?location=canada", "id": "a1"},
               {"title": "Shop Mac", "url": "/search?location=canada&x=1", "id": "a2"},
               {"title": "Facebook", "url": "https://borrowell.com/careers", "id": "a3"},
               {"title": "Tech careers", "url": "/career-types/tech", "id": "a4"}]
        self.assertEqual(jobs_from_json(CO, nav, PAGE), [])


class ListingHopTests(unittest.TestCase):
    def test_follows_a_view_all_jobs_link_once(self):
        landing = Rendered(url=PAGE, anchors=[{"href": "https://acme.example/about", "text": "About us", "context": ""},
                                              {"href": "https://jobs.acme.example/search", "text": "View all jobs", "context": ""}])
        listing = Rendered(url="https://jobs.acme.example/search",
                           anchors=[{"href": "https://jobs.acme.example/jobs/7001/dev", "text": "Backend Developer", "context": ""}])
        seen: list[str] = []
        f = BrowserFallbackFetcher(renderer=lambda u: (seen.append(u), landing if u == PAGE else listing)[1])
        f._jsonld = _FakeJsonLd()
        self.assertEqual([j.title for j in f.fetch(CO, None, search_terms=[])], ["Backend Developer"])
        self.assertEqual(seen, [PAGE, "https://jobs.acme.example/search"])

    def test_listing_link_ignores_other_sites_and_ordinary_links(self):
        page = Rendered(url=PAGE, anchors=[{"href": "https://evil.example/jobs", "text": "View all jobs", "context": ""},
                                           {"href": "https://acme.example/news", "text": "Our latest news", "context": ""}])
        self.assertEqual(listing_link(page), "")

    def test_skip_to_content_is_not_a_job(self):
        anchors = [{"href": "https://acme.example/jobs/12345/x", "text": "Skip to main content", "context": ""}]
        self.assertEqual(jobs_from_links(CO, anchors, PAGE), [])


class StaleLinkTests(unittest.TestCase):
    def test_dead_careers_link_is_reported_not_rendered(self):
        from dataclasses import replace
        from job_applier.models import LinkStatus
        calls: list[str] = []
        f = BrowserFallbackFetcher(renderer=lambda u: (calls.append(u), Rendered(url=u))[1])
        f._jsonld = _FakeJsonLd()
        with self.assertRaises(FetchError):
            f.fetch(replace(CO, link_status=LinkStatus.STALE), None, search_terms=[])
        self.assertEqual(calls, [])
