"""Fetcher contract: one adapter per job source, all returning ``list[Job]``.

A fetcher must:
* use only the ``HttpClient`` it is given (never urllib directly),
* return an empty list only when the board really has zero jobs,
* raise ``FetchError`` for anything else (HTTP error, bad JSON, missing config).

That distinction matters: ``pipeline.ingest`` only marks jobs closed after a
*successful* fetch, so a raised error never wipes out open jobs.
"""

from __future__ import annotations

from typing import Protocol

from ..models import AtsType, Company, Job
from ..net import HttpClient


class FetchError(Exception):
    pass


class FetchResult(list):
    """A list of jobs that can say it is incomplete (a page failed, or a page cap was hit).

    ``pipeline.ingest`` stores the jobs but does NOT run ``mark_missing`` for a partial result: a job
    absent from an incomplete list is not evidence that it was closed.
    """

    def __init__(self, jobs=(), *, partial: bool = False, note: str = "") -> None:
        super().__init__(jobs)
        self.partial = partial
        self.note = note
        self.bot_blocked = False  # plain HTTP was refused (401/403/429 or a wall) but the browser read the jobs


MALFORMED_SKIP_LIMIT = 3  # more skipped malformed records than this and the list is treated as incomplete


def malformed_partial(skipped: int) -> bool:
    """True when too many records were skipped for a list to count as complete (nothing is closed from it)."""
    return skipped > MALFORMED_SKIP_LIMIT


class Fetcher(Protocol):
    ats_type: AtsType

    def fetch(self, company: Company, http: HttpClient, *, search_terms: list[str]) -> list[Job]:
        """``search_terms`` narrows huge boards (used by Workday, ignored elsewhere)."""
        ...


class EnrichingFetcher(Fetcher, Protocol):
    """Optional extension for sources whose list endpoint has no description
    (Workday). ``pipeline.ingest`` calls ``enrich`` only for NEW jobs that passed
    the title/location filter, so each detail page is fetched once, and only
    when it matters. Detect support with ``hasattr(fetcher, "enrich")``.
    """

    def enrich(self, job: Job, company: Company, http: HttpClient) -> Job:
        """Return a copy of ``job`` with description (and any better fields) filled."""
        ...
