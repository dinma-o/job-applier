"""Per-fetch hints the ingest run hands to a fetcher without changing the fetcher interface.

The hints live in thread-local storage and are set by ``use`` around one company's fetch (on the thread that runs it).
Fetchers read them with ``current()``; with nothing set every field has its normal default, so a fetcher used on its
own (tests, board repair) behaves exactly as before.

* ``first_budget`` / ``first_retries``: a Workday tenant that timed out last run gets a short first-request budget.
* ``browser_timeout_ms`` / ``quick``: a browser site that timed out last run, or that has never shown a job, is read
  with a shorter page timeout, no retry and no "load more" clicks.
* ``known_ids``: Workday posting paths already stored (used only when ``stop_at_known`` is on, decision D2).
"""

from __future__ import annotations

import contextlib
import threading
from dataclasses import dataclass, field

_local = threading.local()


@dataclass
class Hints:
    first_budget: float = 0.0  # 0 = the fetcher's own default
    first_retries: int = -1  # -1 = the fetcher's own default
    browser_timeout_ms: int = 0  # 0 = default
    quick: bool = False  # no networkidle wait, no load-more clicks, no retry
    stop_at_known: bool = False
    known_ids: frozenset = field(default_factory=frozenset)


_DEFAULT = Hints()


def current() -> Hints:
    return getattr(_local, "hints", None) or _DEFAULT


@contextlib.contextmanager
def use(hints: Hints | None):
    prev = getattr(_local, "hints", None)
    _local.hints = hints
    try:
        yield
    finally:
        _local.hints = prev
