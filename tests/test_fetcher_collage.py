"""Collage HR fetcher: recorded board/posting HTML, junk guard, config checks."""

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

from job_applier.fetchers.collage import CollageFetcher, config_from_url, detect_config

BOARD = "https://secure.collage.co/jobs/veerum"
CFG = {"token": "veerum"}


def co(cfg=None):
    return Company(company_id="veerum", name="Veerum", ats_type=AtsType.COLLAGE, ats_config=CFG if cfg is None else cfg)


def board_html():
    return (FIXTURES / "collage_board.html").read_bytes()


class CollageFetchTests(unittest.TestCase):
    def test_maps_board(self):
        jobs = CollageFetcher().fetch(co(), FakeHttp({BOARD: board_html()}), search_terms=[])
        self.assertEqual(len(jobs), 4)
        j = next(j for j in jobs if j.title == "Junior Software Developer")
        self.assertEqual(j.source_job_id, "67549")
        self.assertEqual(j.url, f"{BOARD}/67549")
        self.assertEqual(j.location, "Calgary, AB, Canada")
        self.assertEqual(j.department, "Technology")
        self.assertEqual(j.remote, Remote.HYBRID)
        self.assertEqual(j.employment_type, "full-time")
        us = next(j for j in jobs if j.source_job_id == "67690")
        self.assertEqual(us.location, "Houston, TX")

    def test_remote_canada_location(self):
        html = board_html().replace(b"Calgary, AB", b"Canada").replace(b"Hybrid", b"Remote")
        jobs = CollageFetcher().fetch(co(), FakeHttp({BOARD: html}), search_terms=[])
        j = next(j for j in jobs if j.source_job_id == "67549")
        self.assertEqual((j.location, j.remote), ("Canada", Remote.REMOTE))

    def test_junk_title_skipped(self):
        html = board_html().replace(b"Junior Software Developer", b"Showing 1 location")
        jobs = CollageFetcher().fetch(co(), FakeHttp({BOARD: html}), search_terms=[])
        self.assertEqual(len(jobs), 3)

    def test_empty_board_ok_but_foreign_page_raises(self):
        empty = b'<html><body><div class="ATS"><div class="Container"></div></div></body></html>'
        with self.assertRaises(FetchError):
            CollageFetcher().fetch(co(), FakeHttp({BOARD: empty}), search_terms=[])
        zero = b'<html><body><div class="ATS"><h1 class="ATS-department">X</h1><ul class="ATS-positions"></ul></div></body></html>'
        self.assertEqual(list(CollageFetcher().fetch(co(), FakeHttp({BOARD: zero}), search_terms=[])), [])

    def test_http_error_raises(self):
        with self.assertRaises(FetchError):
            CollageFetcher().fetch(co(), FakeHttp({BOARD: HttpError("x")}), search_terms=[])
        with self.assertRaises(FetchError):
            CollageFetcher().fetch(co(), FakeHttp({}), search_terms=[])

    def test_bad_config(self):
        for cfg in ({}, {"token": "a/b"}, {"token": ".."}, {"token": 5}):
            http = FakeHttp({})
            with self.assertRaises(FetchError):
                CollageFetcher().fetch(co(cfg), http, search_terms=[])
            self.assertEqual(http.calls, [])

    def test_enrich_reads_description(self):
        http = FakeHttp({BOARD: board_html(), f"{BOARD}/67549": (FIXTURES / "collage_posting.html").read_bytes()})
        job = next(j for j in CollageFetcher().fetch(co(), http, search_terms=[]) if j.source_job_id == "67549")
        out = CollageFetcher().enrich(job, co(), http)
        self.assertIn("digital twin", out.description_text)
        self.assertNotIn("<", out.description_text)
        self.assertEqual(out.location, "Calgary, AB, Canada")

    def test_enrich_missing_description_raises(self):
        job = CollageFetcher().fetch(co(), FakeHttp({BOARD: board_html()}), search_terms=[])[0]
        with self.assertRaises(FetchError):
            CollageFetcher().enrich(job, co(), FakeHttp({job.url: b"<html><body>hi</body></html>"}))


class CollageDetectTests(unittest.TestCase):
    def test_config_from_url(self):
        self.assertEqual(config_from_url("https://secure.collage.co/jobs/veerum"), {"token": "veerum"})
        self.assertEqual(config_from_url("https://secure.collage.co/jobs/CANImmunize/66498/apply"), {"token": "canimmunize"})
        self.assertIsNone(config_from_url("https://secure.collage.co/other/veerum"))
        self.assertIsNone(config_from_url("https://evil.example/jobs/veerum"))

    def test_detect_config(self):
        html = '<a href="https://secure.collage.co/jobs/veerum/67549">Apply</a>'
        self.assertEqual(detect_config(html, "https://veerum.com/careers"), {"token": "veerum"})
        self.assertEqual(detect_config("", "https://secure.collage.co/jobs/veerum"), {"token": "veerum"})
        self.assertIsNone(detect_config("<html></html>", "https://veerum.com/careers"))


if __name__ == "__main__":
    unittest.main()
