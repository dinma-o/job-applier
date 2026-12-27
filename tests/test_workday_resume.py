"""Workday list paging survives a failed page: retried with backoff, resumed, partial only after the retries fail.

No network and no real sleeping: the pacer gets a fake clock/sleep."""

from __future__ import annotations

import json
import unittest

from job_applier.fetchers._common import HostPacer
from job_applier.fetchers.base import FetchError
from job_applier.fetchers.workday import (FACET_MAX_PAGES, MAX_PAGES, PAGE_RETRY_DELAYS, PAGE_SIZE,
                                          WorkdayFetcher, set_pacer)
from job_applier.models import AtsType, Company
from job_applier.net import HttpError, HttpResponse

HOST = "wd3.myworkdayjobs.com"
FACET = {"facets": [{"facetParameter": "locationCountry", "values": [{"descriptor": "Canada", "id": "ca1"}]}]}


class FakeTime:
    def __init__(self) -> None:
        self.now = 1000.0
        self.sleeps: list[float] = []

    def sleep(self, d: float) -> None:
        self.sleeps.append(d)
        self.now += d

    def pacer(self) -> HostPacer:
        return HostPacer(sleep=self.sleep, clock=lambda: self.now, rng=lambda: 0.0)


def posting(i: int) -> dict:
    return {"title": f"Engineer {i}", "externalPath": f"/job/Toronto/E-{i}_JR{i}", "locationsText": "Toronto, ON",
            "postedOn": "Posted Today"}


class Http:
    """total postings, 20 a page. ``fail`` maps page number -> list of outcomes consumed in order
    (an Exception to raise, an int status to answer with, None to succeed)."""

    def __init__(self, total: int, fail=None, facet: bool = True):
        self.total, self.fail, self.facet = total, dict(fail or {}), facet
        self.calls: list[dict] = []

    def post_json(self, url, payload, *, headers=None, max_bytes=None):
        self.calls.append(payload)
        page = payload["offset"] // PAGE_SIZE
        queue = self.fail.get(page) or []
        outcome = queue.pop(0) if queue else None
        if isinstance(outcome, Exception):
            raise outcome
        if isinstance(outcome, int):
            return HttpResponse(status=outcome, url=url, headers={}, body=b"{}")
        rows = [posting(i) for i in range(payload["offset"], min(self.total, payload["offset"] + PAGE_SIZE))]
        body = {"jobPostings": rows}
        if payload["offset"] == 0 and self.facet:
            body.update(FACET)
        return HttpResponse(status=200, url=url, headers={}, body=json.dumps(body).encode())

    def pages(self) -> list[int]:
        return [c["offset"] // PAGE_SIZE for c in self.calls]

    def without_429_retry(self):
        return self


def company() -> Company:
    return Company(company_id="acme", name="Acme", ats_type=AtsType.WORKDAY,
                   ats_config={"host": HOST, "tenant": "acme", "site": "Careers"})


def run(http, ft=None):
    ft = ft or FakeTime()
    set_pacer(http, ft.pacer())
    result = WorkdayFetcher().fetch(company(), http, search_terms=["x"])
    return result, ft


class ResumeTests(unittest.TestCase):
    def test_page_fails_once_then_succeeds_gives_the_full_list(self):
        http = Http(100, fail={3: [503]})
        result, ft = run(http)
        self.assertEqual(len(list(result)), 100)
        self.assertFalse(result.partial)
        self.assertEqual(http.pages().count(3), 2)
        self.assertEqual(ft.sleeps, [PAGE_RETRY_DELAYS[0]])

    def test_dns_error_mid_list_is_retried(self):
        http = Http(90, fail={2: [HttpError("POST u failed: <urlopen error [Errno 8] nodename nor servname provided>")]})
        result, _ = run(http)
        self.assertEqual(len(list(result)), 90)
        self.assertFalse(result.partial)

    def test_timeout_and_reset_back_to_back(self):
        http = Http(100, fail={1: [HttpError("POST u failed: timed out"), HttpError("POST u failed: reset by peer")]})
        result, ft = run(http)
        self.assertEqual(len(list(result)), 100)
        self.assertEqual(ft.sleeps, list(PAGE_RETRY_DELAYS[:2]))

    def test_all_retries_fail_keeps_earlier_pages_as_partial(self):
        http = Http(200, fail={4: [503] * 10})
        result, ft = run(http)
        self.assertEqual(len(list(result)), 4 * PAGE_SIZE)
        self.assertTrue(result.partial)
        self.assertEqual(http.pages().count(4), len(PAGE_RETRY_DELAYS) + 1)
        self.assertEqual(ft.sleeps, list(PAGE_RETRY_DELAYS))
        self.assertNotIn(5, http.pages())

    def test_rate_limit_mid_list_is_retried_too(self):
        http = Http(100, fail={2: [429] * 4})
        result, _ = run(http)
        self.assertEqual(len(list(result)), 100)
        self.assertFalse(result.partial)

    def test_client_error_is_not_retried(self):
        http = Http(200, fail={2: [404, 404, 404, 404]})
        result, ft = run(http)
        self.assertEqual(len(list(result)), 2 * PAGE_SIZE)
        self.assertTrue(result.partial)
        self.assertEqual(http.pages().count(2), 1)
        self.assertEqual(ft.sleeps, [])

    def test_first_page_failure_still_raises(self):
        http = Http(100, fail={0: [HttpError("POST u failed: boom")] * 20})
        set_pacer(http, FakeTime().pacer())
        with self.assertRaises(FetchError):
            WorkdayFetcher().fetch(company(), http, search_terms=["x"])


class CapTests(unittest.TestCase):
    def test_canada_facet_cap_is_raised(self):
        self.assertGreaterEqual(FACET_MAX_PAGES, 100)
        self.assertGreater(FACET_MAX_PAGES, MAX_PAGES)
        http = Http(700)  # 35 pages: the old 25-page cap would have cut this
        result, _ = run(http)
        self.assertEqual(len(list(result)), 700)
        self.assertFalse(result.partial)
        self.assertEqual(len(http.calls), 37)  # the first page + 35 full facet pages + the empty last one

    def test_facet_list_past_the_cap_is_partial(self):
        http = Http(FACET_MAX_PAGES * PAGE_SIZE + 500)
        result, _ = run(http)
        self.assertEqual(len(list(result)), FACET_MAX_PAGES * PAGE_SIZE)
        self.assertTrue(result.partial)

    def test_term_search_cap_unchanged(self):
        http = Http(10_000, facet=False)
        result, _ = run(http)
        self.assertEqual(len(list(result)), MAX_PAGES * PAGE_SIZE)
        self.assertEqual(MAX_PAGES, 10)


if __name__ == "__main__":
    unittest.main()
