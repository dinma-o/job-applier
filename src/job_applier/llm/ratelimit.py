"""Local request budget: a per-minute sliding window and a per-day counter.

Why: free LLM tiers have small limits; we stop locally instead of getting banned
or billed. The daily counter is persisted (JSON, atomic replace) so it survives
restarts. The minute window is in-memory only: after a restart at worst one
minute of requests is double-counted-free, which the provider's own 429 handling
covers. Cached responses never reach this class.
"""

from __future__ import annotations

import json
import logging
import os
import time
from collections import deque
from collections.abc import Callable
from datetime import date
from pathlib import Path

from .base import LLMBudgetExceeded

log = logging.getLogger(__name__)

WINDOW_SECONDS = 60.0


class RateLimiter:
    def __init__(
        self,
        rpm: int,
        rpd: int,
        state_path: Path,
        *,
        clock: Callable[[], float] = time.time,
        sleep: Callable[[float], None] = time.sleep,
        today: Callable[[], str] = lambda: date.today().isoformat(),
    ):
        self.rpm = rpm
        self.rpd = rpd
        self.state_path = Path(state_path)
        self._clock = clock
        self._sleep = sleep
        self._today = today
        self._recent: deque[float] = deque()

    def acquire(self) -> None:
        """Block until a request is allowed; raise LLMBudgetExceeded if the day is used up."""
        state = self._load()
        if state["count"] >= self.rpd:
            raise LLMBudgetExceeded(
                f"daily LLM budget of {self.rpd} requests used; remaining jobs wait until "
                "tomorrow (raise [llm.limits] requests_per_day to change)"
            )
        self._wait_for_window()
        self._recent.append(self._clock())
        state["count"] += 1
        self._save(state)

    def _wait_for_window(self) -> None:
        now = self._clock()
        while self._recent and now - self._recent[0] >= WINDOW_SECONDS:
            self._recent.popleft()
        if self.rpm > 0 and len(self._recent) >= self.rpm:
            wait = WINDOW_SECONDS - (now - self._recent[0])
            if wait > 0:
                log.info("per-minute LLM limit reached; sleeping %.1fs", wait)
                self._sleep(wait)
            now = self._clock()
            while self._recent and now - self._recent[0] >= WINDOW_SECONDS:
                self._recent.popleft()

    def _load(self) -> dict:
        today = self._today()
        try:
            data = json.loads(self.state_path.read_text())
            if data.get("date") == today and isinstance(data.get("count"), int):
                return {"date": today, "count": data["count"]}
        except (OSError, ValueError, AttributeError):
            pass
        return {"date": today, "count": 0}

    def _save(self, state: dict) -> None:
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.state_path.with_suffix(self.state_path.suffix + ".tmp")
        tmp.write_text(json.dumps(state))
        os.replace(tmp, self.state_path)
