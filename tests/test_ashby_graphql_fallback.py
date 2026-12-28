"""Ashby boards whose public posting API answers 404 are read through the board page's own job list (A120)."""

from __future__ import annotations

import json
import unittest

from job_applier.fetchers.ashby import API, GRAPHQL, AshbyFetcher
from job_applier.fetchers.base import FetchError
from job_applier.models import Company
from job_applier.net import HttpResponse


def _r(body, status=200):
    return HttpResponse(status=status, url="", headers={}, body=json.dumps(body).encode() if not isinstance(body, bytes) else body)


class FakeHttp:
    def __init__(self, get, post):
        self._get, self._post, self.posts = get, post, []

    def get(self, url, headers=None, **kw):
        return self._get

    def post_json(self, url, payload, headers=None, **kw):
        self.posts.append((url, payload))
        return self._post


BOARD = {"data": {"jobBoard": {"jobPostings": [
    {"id": "c870d157", "title": "Backend Engineer, Client Portal", "locationName": "Hybrid - Toronto",
     "workplaceType": "Hybrid", "employmentType": "FullTime", "secondaryLocations": [{"locationName": "San Francisco"}]}]}}}


class GraphqlFallback(unittest.TestCase):
    company = Company(company_id="acme", name="Acme", ats_config={"token": "acme"})

    def test_404_reads_the_board_page_list(self):
        http = FakeHttp(_r(b"nope", 404), _r(BOARD))
        jobs = AshbyFetcher().fetch(self.company, http, search_terms=[])
        self.assertEqual(len(jobs), 1)
        j = jobs[0]
        self.assertEqual(j.title, "Backend Engineer, Client Portal")
        self.assertEqual(j.location, "Hybrid - Toronto; San Francisco")
        self.assertEqual(j.url, "https://jobs.ashbyhq.com/acme/c870d157")
        self.assertEqual(http.posts[0][0], GRAPHQL)
        self.assertEqual(http.posts[0][1]["variables"], {"organizationHostedJobsPageName": "acme"})

    def test_no_board_either_raises(self):
        http = FakeHttp(_r(b"nope", 404), _r({"data": {"jobBoard": None}}))
        with self.assertRaises(FetchError):
            AshbyFetcher().fetch(self.company, http, search_terms=[])

    def test_other_errors_do_not_fall_back(self):
        http = FakeHttp(_r(b"busy", 500), _r(BOARD))
        with self.assertRaises(FetchError):
            AshbyFetcher().fetch(self.company, http, search_terms=[])
        self.assertEqual(http.posts, [])


if __name__ == "__main__":
    unittest.main()
