"""The single worker thread. It alone drives Playwright (its sync API must stay on one thread).

HTTP threads only put commands on ``Worker.commands`` and read the selections table. The worker takes the
picked jobs one at a time, oldest first: tailor, then fill in unattended mode (hand-off if enabled), then park
the job at ready_to_review (plan and screenshots saved) exactly like ``./run autoapply --unattended``.
Nothing here ever submits.
"""

from __future__ import annotations

import argparse
import logging
import queue
import threading
from typing import Callable

from ..config import Settings
from ..db import Database

log = logging.getLogger("job_applier.web")

# a function that tailors and fills one job: process(job_id, report) -> (status, message)
# report(status, message) updates the selections row while the job runs
Process = Callable[[str, Callable[[str, str], None]], tuple[str, str]]

_QUEUE_TO_SELECTION = {"needs_human": "needs_you", "ready_to_review": "ready_to_review", "submitted": "submitted",
                       "skipped": "skipped", "held": "held", "failed": "failed"}


class Worker:
    def __init__(self, settings: Settings, *, process: Process | None = None):
        self.settings = settings
        self.process = process or default_process(settings)
        self.commands: "queue.Queue[str]" = queue.Queue()
        self.thread: threading.Thread | None = None
        self.idle = threading.Event()
        self.idle.set()

    # called from HTTP threads: only a queue put
    def start_batch(self) -> None:
        self.idle.clear()
        self.commands.put("start")

    def start(self) -> None:
        self.thread = threading.Thread(target=self.run, name="job-applier-worker", daemon=True)
        self.thread.start()

    def stop(self, timeout: float = 5.0) -> None:
        self.commands.put("stop")
        if self.thread is not None:
            self.thread.join(timeout)

    def run(self) -> None:
        db = Database(self.settings.data_dir / "jobs.db")  # this thread's own connection
        try:
            for row in db.list_selections(["tailoring", "filling"]):  # left over from a crash
                db.set_selection(row["job_id"], "selected", "restarted; will run again")
            if db.list_selections(["selected"]):
                self.commands.put("start")  # picks made before this start are not forgotten
            while True:
                cmd = self.commands.get()
                if cmd == "stop":
                    return
                if cmd == "start":
                    self.drain(db)
                    if self.commands.empty():
                        self.idle.set()
        finally:
            db.close()

    def drain(self, db: Database) -> int:
        """Process the picked jobs, oldest first, until none is left. Returns how many were run."""
        n = 0
        while True:
            if not self.commands.empty():  # a stop request waits behind us
                try:
                    cmd = self.commands.get_nowait()
                except queue.Empty:
                    cmd = ""
                if cmd == "stop":
                    self.commands.put("stop")
                    return n
            row = next(iter(db.list_selections(["selected"])), None)
            if row is None:
                return n
            self.run_one(db, row["job_id"])
            n += 1

    def run_one(self, db: Database, job_id: str) -> None:
        def report(status: str, message: str = "") -> None:
            db.set_selection(job_id, status, message)

        report("tailoring", "starting")
        try:
            status, message = self.process(job_id, report)
        except Exception as e:  # noqa: BLE001 - one job never stops the worker
            log.warning("worker: job failed: %s", type(e).__name__)
            status, message = "failed", f"{type(e).__name__}: {str(e)[:200]}"
        report(status if status in _STATUS_OK else "failed", message)


_STATUS_OK = frozenset(_QUEUE_TO_SELECTION.values())


def default_process(settings: Settings) -> Process:
    """The real tailor + fill, built lazily in the worker thread (Playwright, the model and the profile are
    only touched here). It reuses the existing CLI steps, so the result is the same as `autoapply --unattended`."""
    state: dict = {}

    def process(job_id: str, report: Callable[[str, str], None]) -> tuple[str, str]:
        from .. import autoapply as aa
        from .. import cli
        from ..models import QueueStatus
        from ..pipeline import tailor_queue

        if "ctx" not in state:
            args = argparse.Namespace(refs=[], force=False, unattended=True, headless=False, regenerate=False,
                                      no_critique=False, prepare_only=False, provider=None, limit=None,
                                      min_match=None)
            state["ctx"] = cli.Context(args)  # its database connection belongs to this thread
        ctx = state["ctx"]
        st = ctx.db.get_job(job_id)
        criteria = ctx.criteria()
        why = tailor_queue.selection_refusal(ctx.db, st, criteria, getattr(criteria, "max_required_years", 0))
        if why:
            return "failed", f"refused: {why}"
        llm = ctx.llm("packet")
        try:
            apply_llm = ctx.llm("apply")
        except Exception:  # noqa: BLE001 - no apply model: the mapper then uses the answer bank only
            apply_llm = None
        if aa.load_prepared(ctx.db, st, ctx.settings, ctx.profile()) is None:
            report("tailoring", "writing the tailored resume and cover note")
            aa.prepare(ctx.db, llm, st, ctx.profile(), criteria, ctx.settings, critique=True)
        report("filling", "filling the application form")
        cli._apply_one(ctx, st, 1, 1, unattended=True, llm=llm, apply_llm=apply_llm, reuse=True)
        q = ctx.db.get_queue(job_id)
        if q is None:
            return "failed", "no result recorded (the model provider may be busy); try again later"
        detail = q["detail"] or q["reason"] or ""
        if q["status"] == QueueStatus.READY_TO_REVIEW and not detail:
            detail = "filled; waiting for your review"
        return _QUEUE_TO_SELECTION.get(q["status"], "failed"), detail

    return process
