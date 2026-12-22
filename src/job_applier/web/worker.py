"""The single worker thread. It alone drives Playwright (its sync API must stay on one thread).

HTTP threads only put commands on ``Worker.commands`` (and wait for the answer); the worker takes the picked jobs
one at a time, oldest first: tailor, then fill in unattended mode, then park the job at review. A filled page stays
open (up to ``[web] max_open_reviews``) in one long-lived browser context while the worker goes on with the next
job in a new tab. While a job waits at a human step the worker is inside that job's hand-off wait and serves the
live-view commands (frame, click, type, keys) from that wait loop, so Playwright is never used from two places.

Nothing is submitted unless the owner typed ``submit`` for that job: the server validates the word and the state and
queues a "submit" command; ``Worker.approve`` returns "submit" only for such a recorded confirmation.
"""

from __future__ import annotations

import argparse
import inspect
import logging
import queue
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Callable

from ..apply import handoff as handoff_mod
from ..config import Settings
from ..db import Database
from . import plain, review

log = logging.getLogger("job_applier.web")

# a function that tailors and fills one job: process(job_id, report[, hooks]) -> (status, message)
# report(status, message) updates the selections row while the job runs
Process = Callable[..., tuple[str, str]]

_QUEUE_TO_SELECTION = {"needs_human": "needs_you", "ready_to_review": "ready_to_review", "submitted": "submitted",
                       "skipped": "skipped", "held": "held", "failed": "failed"}
_STATUS_OK = frozenset(_QUEUE_TO_SELECTION.values())
KEYS = {"Enter": "Enter", "Tab": "Tab", "Backspace": "Backspace"}
SCROLL = {"ScrollUp": -500, "ScrollDown": 500}
MAX_TYPE = 500
FRAME_MIN_INTERVAL = 0.65  # about 1.5 frames a second at most
FRAME_QUALITY = 60
LIVE_KINDS = frozenset({"frame", "click", "type", "key"})


@dataclass
class Cmd:
    """A request from an HTTP thread. ``deadline`` (monotonic) lets the worker drop a live command nobody waits for."""

    kind: str
    job_id: str
    args: dict = field(default_factory=dict)
    deadline: float | None = None
    done: threading.Event = field(default_factory=threading.Event)
    result: dict = field(default_factory=dict)


@dataclass
class Hooks:
    """What the real fill code gets from the worker (see ``cli._apply_one``)."""

    job_id: str
    company: str
    handoff: Any
    browser_ctx: Any
    park: Callable[[Any], str | None]
    approve: Callable[..., str]
    assist: Callable[[str], None]
    reopen: bool = False


class WebHandoff(handoff_mod.Handoff):
    """The hand-off for one job: its sleep serves the worker's commands, and the worker hears when the wait ends."""

    on_end: Callable[[str], None] | None = None

    def wait(self, reason: str, check, *, page_kind: str = "") -> str:
        self.page_kind = page_kind  # type: ignore[attr-defined]
        got = super().wait(reason, check, page_kind=page_kind)
        if self.on_end is not None:
            self.on_end(got)
        return got


class Worker:
    def __init__(self, settings: Settings, *, process: Process | None = None, backend: Any = None,
                 alert: Callable[..., Any] | None = None):
        self.settings = settings
        self.backend = backend
        self._process = process
        self.alert = alert
        self.commands: "queue.Queue[Any]" = queue.Queue()
        self.thread: threading.Thread | None = None
        self.idle = threading.Event()
        self.idle.set()
        # review state: written by the worker thread, read (as snapshots) by HTTP threads
        self.parked: dict[str, Any] = {}  # job_id -> Parked (page kept open at review)
        self.held: list[Any] = []  # pages left open on purpose after Hold
        self.waiting: dict[str, WebHandoff] = {}  # job_id -> the hand-off currently waiting
        self.decisions: dict[str, tuple[str, bool]] = {}  # job_id -> ("submit", ack): a typed confirmation, used once
        self.reopen: list[str] = []
        self.frames: dict[str, tuple[float, bytes]] = {}
        self.db: Database | None = None
        self._stopping = False
        self._alerted: set[str] = set()

    # ---------------------------------------------------------------- called from HTTP threads (queue puts only)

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

    def can_interact(self, job_id: str) -> bool:
        """Is there a live page for this job (waiting at a human step, or parked at review)?"""
        h = self.waiting.get(job_id)
        return job_id in self.parked or (h is not None and h.page is not None)

    def has_parked(self, job_id: str) -> bool:
        return job_id in self.parked

    def request(self, kind: str, job_id: str, wait: float = 6.0, **args) -> dict:
        """Ask the worker thread to do something with a job's page. Never touches Playwright here."""
        cmd = Cmd(kind, job_id, args, deadline=time.monotonic() + wait if kind in LIVE_KINDS else None)
        self.commands.put(cmd)
        if not cmd.done.wait(wait):
            return {"ok": False, "busy": True, "message": "The Mac is busy with another step; try again in a moment."}
        return cmd.result

    def frame(self, job_id: str) -> dict:
        """The latest JPEG of the job's page; at most one capture per FRAME_MIN_INTERVAL."""
        hit = self.frames.get(job_id)
        if hit and time.monotonic() - hit[0] < FRAME_MIN_INTERVAL:
            return {"ok": True, "jpeg": hit[1]}
        return self.request("frame", job_id)

    # ---------------------------------------------------------------- the worker thread

    def run(self) -> None:
        db = self.db = Database(self.settings.data_dir / "jobs.db")  # this thread's own connection
        try:
            for row in db.list_selections(["tailoring", "filling"]):  # left over from a crash
                db.set_selection(row["job_id"], "selected", "restarted; will run again")
            if db.list_selections(["selected"]):
                self.commands.put("start")  # picks made before this start are not forgotten
            while True:
                cmd = self.commands.get()
                if cmd == "stop":
                    return
                if isinstance(cmd, Cmd):
                    self.handle(cmd)
                elif cmd == "start":
                    self.drain(db)
                    if self.commands.empty():
                        self.idle.set()
        finally:
            self.shutdown()
            db.close()
            self.db = None

    def shutdown(self) -> None:
        for p in list(self.parked.values()):
            self._close(p.page)
        self.parked.clear()
        rel = getattr(self.backend, "release", None)
        if rel:
            try:
                rel(force=True)
            except Exception:  # noqa: BLE001
                pass

    def pump(self, seconds: float) -> None:
        """Serve queued commands for up to ``seconds`` (called from inside a hand-off wait, and between jobs)."""
        end = time.monotonic() + max(0.0, seconds)
        while True:
            left = end - time.monotonic()
            try:
                cmd = self.commands.get(timeout=left) if left > 0 else self.commands.get_nowait()
            except queue.Empty:
                return
            if cmd == "stop":
                self.commands.put("stop")
                self._stopping = True
                for jid in list(self.waiting):  # a stop ends every open wait
                    handoff_mod.signal_skip(jid, self.settings.data_dir)
                time.sleep(min(0.2, max(0.0, left)))
                return
            if isinstance(cmd, Cmd):
                self.handle(cmd)
            # "start" while a job runs: drain() looks at the table again when this job is done

    def drain(self, db: Database) -> int:
        """Process the picked jobs, oldest first, until none is left. Returns how many were run."""
        n = 0
        while True:
            self.pump(0)
            if self._stopping:
                return n
            if self.reopen:
                self.run_one(db, self.reopen.pop(0), reopen=True)
                n += 1
                continue
            row = next(iter(db.list_selections(["selected"])), None)
            if row is None:
                rel = getattr(self.backend, "release", None)
                if rel and not self.parked and not self.held:
                    rel()
                return n
            self.run_one(db, row["job_id"])
            n += 1

    # ---------------------------------------------------------------- one job

    def _company(self, db: Database, job_id: str) -> str:
        st = db.get_job(job_id)
        c = db.get_company(st.job.company_id) if st else None
        return (c.name if c else (st.job.company_id if st else "")) or ""

    def run_one(self, db: Database, job_id: str, *, reopen: bool = False) -> None:
        company = self._company(db, job_id)

        def report(status: str, message: str = "") -> None:
            db.set_selection(job_id, status, plain.scrub(message, 300))

        hand = WebHandoff(data_dir=self.settings.data_dir, wait_minutes=self.settings.handoff.wait_minutes,
                          company=company, job_id=job_id, sleep=self.pump, poll=1.0)

        def on_wait(who: str, reason: str) -> None:
            words = plain.plain_reason(reason, company, hand.message, getattr(hand, "page_kind", ""))
            log.info("hand-off: reason=%s detail=%s", reason, hand.message[:200])  # raw text stays in the server log
            self.waiting[job_id] = hand
            report("needs_you", words)
            self._send_alert(job_id, company, words, "/needs", "needs")

        def on_end(outcome: str) -> None:
            if outcome in ("cleared", "resumed"):
                report("filling", "continuing")

        hand.notify, hand.on_end = on_wait, on_end
        hooks = Hooks(job_id, company, hand, self._context(), self._park_cb(db, job_id, company, reopen),
                      lambda summary=None: self.approve(job_id), lambda message: log.info("assist: %s", message[:200]),
                      reopen)
        report("filling" if reopen else "tailoring", "reopening to submit" if reopen else "starting")
        try:
            status, message = self._run_process(job_id, report, hooks)
        except Exception as e:  # noqa: BLE001 - one job never stops the worker
            log.warning("worker: job failed: %s", type(e).__name__)
            status, message = "failed", f"{type(e).__name__}: {str(e)[:200]}"
        finally:
            self.waiting.pop(job_id, None)
            self.decisions.pop(job_id, None)
        if status not in _STATUS_OK:
            status = "failed"
        if status == "ready_to_review":
            if reopen and job_id in self.parked:
                message = "Some required fields are still empty; check them in the live view"
            elif job_id in self.parked:
                message = "Filled; waiting for your review"
            else:
                message = "Filled and saved; the page is closed and reopens when you submit"
        elif status == "submitted":
            message = "Submitted"
        report(status, message)
        if status == "needs_you":
            self._send_alert(job_id, company, message, "/needs", "needs")
        elif status == "ready_to_review":
            self._send_alert(job_id, company, "ready to review", f"/review/{self._ref(job_id)}", "review")

    def _run_process(self, job_id: str, report, hooks: Hooks):
        fn = self._process
        if fn is None:
            if self.backend is None:
                self.backend = RealBackend(self.settings)
            fn = self.backend.process
        try:
            takes_hooks = len(inspect.signature(fn).parameters) >= 3
        except (TypeError, ValueError):
            takes_hooks = False
        return fn(job_id, report, hooks) if takes_hooks else fn(job_id, report)

    def _context(self):
        ctx = getattr(self.backend, "context", None)
        return ctx() if ctx else None

    @staticmethod
    def _ref(job_id: str) -> str:
        from .board import job_ref
        return job_ref(job_id)

    def _send_alert(self, job_id: str, company: str, words: str, path: str, kind: str) -> None:
        key = f"{job_id}|{kind}"
        if key in self._alerted:
            return
        self._alerted.add(key)
        try:
            if self.alert is not None:
                self.alert(self.settings, company, words, path, f"web|{key}")
            else:
                from .. import notify
                notify.web_alert(self.settings, company, words, path, f"web|{key}")
        except Exception as e:  # noqa: BLE001 - an alert never breaks the worker
            log.warning("web alert failed: %s", type(e).__name__)

    # ---------------------------------------------------------------- review: park, approve

    def approve(self, job_id: str) -> str:
        """The decision for a job at review: "submit" only for a recorded typed confirmation (consumed once)."""
        d = self.decisions.pop(job_id, None)
        return "submit" if d and d[0] == "submit" else "hold"

    def _park_cb(self, db: Database, job_id: str, company: str, reopen: bool):
        def park(parked) -> str | None:
            empty = [plain.scrub(x, 120) for x in self._required_blockers(list(parked.acc.required_empty))]
            st = db.get_job(job_id)
            folder = review.packet_folder(self.settings, st, company) if st is not None else None
            opened = reopen or len(self.parked) < max(0, self.settings.web.max_open_reviews)
            if folder is not None:
                review.write_state(folder, {"required_empty": empty, "open": opened})
            if reopen:
                if self.approve(job_id) == "submit" and not self._recheck(parked):
                    return "submit"
                parked.keep = True  # the owner's attention is needed: keep it open whatever the cap
                self.parked[job_id] = parked
                return None
            if opened:
                parked.keep = True
                self.parked[job_id] = parked
            return None
        return park

    def _required_blockers(self, labels: list[str]) -> list[str]:
        fn = getattr(self.backend, "required_blockers", None)
        return fn(labels) if fn else list(labels)

    def _recheck(self, parked) -> list[str]:
        fn = getattr(self.backend, "required_empty", None)
        return fn(parked) if fn else []

    # ---------------------------------------------------------------- commands from HTTP threads

    def handle(self, cmd: Cmd) -> None:
        try:
            if cmd.deadline is not None and time.monotonic() > cmd.deadline:
                cmd.result = {"ok": False, "busy": True, "message": "too late"}
            elif cmd.kind in LIVE_KINDS:
                cmd.result = self._live(cmd)
            else:
                cmd.result = self._review(cmd)
        except Exception as e:  # noqa: BLE001 - a dead page or a crash never stops the worker
            log.warning("worker command %s failed: %s", cmd.kind, type(e).__name__)
            cmd.result = {"ok": False, "message": "The page is not available any more."}
            p = self.parked.get(cmd.job_id)
            if p is not None and self._closed(p.page):
                self.parked.pop(cmd.job_id, None)
        finally:
            cmd.done.set()

    def _page_for(self, job_id: str):
        p = self.parked.get(job_id)
        if p is not None:
            return p.page
        h = self.waiting.get(job_id)
        return h.page if h is not None else None

    def _live(self, cmd: Cmd) -> dict:
        page = self._page_for(cmd.job_id)
        if page is None:
            return {"ok": False, "gone": True, "message": "This job is not waiting at a step right now."}
        k, a = cmd.kind, cmd.args
        if k == "frame":
            data = page.screenshot(type="jpeg", quality=FRAME_QUALITY, scale="css", timeout=5000)
            self.frames[cmd.job_id] = (time.monotonic(), data)
            return {"ok": True, "jpeg": data}
        if k == "click":
            w, h = page.evaluate("[window.innerWidth, window.innerHeight]")
            page.mouse.click(float(a["x"]) * w, float(a["y"]) * h)
        elif k == "type":
            page.keyboard.type(str(a.get("text", ""))[:MAX_TYPE])  # the text is never logged
        elif k == "key":
            name = a.get("key")
            if name in KEYS:
                page.keyboard.press(KEYS[name])
            elif name in SCROLL:
                page.mouse.wheel(0, SCROLL[name])
            elif name == "Back":
                page.go_back(timeout=15000)
            else:
                return {"ok": False, "message": "unknown key"}
        self.frames.pop(cmd.job_id, None)  # the next frame shows the effect
        return {"ok": True}

    def _review(self, cmd: Cmd) -> dict:
        db = self.db
        jid = cmd.job_id
        if db is None:
            return {"ok": False, "message": "worker not running"}
        if cmd.kind == "submit":
            ack = bool(cmd.args.get("ack"))
            self.decisions[jid] = ("submit", ack)  # the server has checked the typed word and the state
            parked = self.parked.get(jid)
            if parked is None:  # a closed review: reopen it through the normal fill path, then submit there
                if db.get_selection(jid) is None:
                    db.select_job(jid)
                db.set_selection(jid, "filling", "reopening to submit")
                self.reopen.append(jid)
                self.commands.put("start")
                return {"ok": True, "message": "Reopening the application to submit it."}
            if self.approve(jid) != "submit":
                return {"ok": False, "message": "Not confirmed."}
            empty = [] if ack else self._recheck(parked)
            if empty:
                db.set_selection(jid, "ready_to_review", f"{len(empty)} required field(s) are still empty")
                return {"ok": False, "message": f"{len(empty)} required field(s) are still empty. Fill them in the live view first."}
            db.set_selection(jid, "filling", "submitting")
            status, message = self.backend.submit(jid, parked) if self.backend is not None else ("failed", "no backend")
            self.parked.pop(jid, None)
            self._close(parked.page)
            self.frames.pop(jid, None)
            db.set_selection(jid, status if status in _STATUS_OK else "failed", plain.scrub(message, 300))
            return {"ok": True, "message": message, "status": status}
        if cmd.kind in ("hold", "skip"):
            from ..models import QueueStatus
            parked = self.parked.pop(jid, None)
            if cmd.kind == "hold":
                if parked is not None:
                    self.held.append(parked.page)  # left open on purpose: you finish it by hand on the Mac
                db.set_queue(jid, QueueStatus.HELD, detail="held from the web app")
                db.set_selection(jid, "held", "Held: you will finish it yourself")
            else:
                if parked is not None:
                    self._close(parked.page)
                db.set_queue(jid, QueueStatus.SKIPPED, detail="skipped from the web app")
                db.set_selection(jid, "skipped", "Skipped")
            self.frames.pop(jid, None)
            return {"ok": True, "message": "Held." if cmd.kind == "hold" else "Skipped."}
        return {"ok": False, "message": "unknown command"}

    @staticmethod
    def _closed(page) -> bool:
        try:
            return bool(page.is_closed())
        except Exception:  # noqa: BLE001
            return True

    @staticmethod
    def _close(page) -> None:
        try:
            page.close()
        except Exception:  # noqa: BLE001
            pass


# ------------------------------------------------------------------------ the real backend


class RealBackend:
    """The real tailor + fill + submit, built lazily in the worker thread (Playwright, the model and the profile
    are only touched here). It reuses the existing CLI steps (``cli._apply_one``), so a fill is the same as
    `autoapply --unattended` and a reopen-and-submit refills through the same `reuse=True` path as `./run review`."""

    def __init__(self, settings: Settings):
        self.settings = settings
        self._state: dict = {}

    def context(self):
        """One persistent browser context for all jobs; closed again when nothing is parked."""
        if "browser" not in self._state:
            from ..apply import browser
            self._state["browser"] = browser.open_context(self.settings.path(self.settings.auto.browser_profile),
                                                          headless=False)
        return self._state["browser"][1]

    def release(self, force: bool = False) -> None:
        b = self._state.pop("browser", None)
        if b is None:
            return
        for closer in (b[1].close, b[0].stop):
            try:
                closer()
            except Exception:  # noqa: BLE001
                pass

    def _ctx(self):
        if "ctx" not in self._state:
            from .. import cli
            args = argparse.Namespace(refs=[], force=False, unattended=True, headless=False, regenerate=False,
                                      no_critique=False, prepare_only=False, provider=None, limit=None,
                                      min_match=None)
            self._state["ctx"] = cli.Context(args)  # its database connection belongs to this thread
        return self._state["ctx"]

    def required_blockers(self, labels: list[str]) -> list[str]:
        from .. import cli
        return cli.required_blockers(labels)

    def required_empty(self, parked) -> list[str]:
        from ..apply import browser
        return self.required_blockers(browser.parked_required_empty(parked))

    def process(self, job_id: str, report: Callable[[str, str], None], hooks: Hooks) -> tuple[str, str]:
        from .. import autoapply as aa
        from .. import cli
        from ..pipeline import tailor_queue

        ctx = self._ctx()
        st = ctx.db.get_job(job_id)
        criteria = ctx.criteria()
        why = None if hooks.reopen else tailor_queue.selection_refusal(
            ctx.db, st, criteria, getattr(criteria, "max_required_years", 0))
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
        cli._apply_one(ctx, st, 1, 1, unattended=True, llm=llm, apply_llm=apply_llm, reuse=True, hooks=hooks)
        q = ctx.db.get_queue(job_id)
        if q is None:
            return "failed", "no result recorded (the model provider may be busy); try again later"
        detail = q["detail"] or q["reason"] or ""
        status = _QUEUE_TO_SELECTION.get(q["status"], "failed")
        if status == "needs_you":
            detail = plain.plain_reason(q["reason"] or "", hooks.company, detail)
        return status, detail

    def submit(self, job_id: str, parked) -> tuple[str, str]:
        """Click submit on a parked review page through the guarded browser code, then record the outcome the
        way the CLI does (applied record, queue row, application.json)."""
        from .. import autoapply as aa
        from ..apply import browser
        from ..models import QueueStatus

        ctx = self._ctx()
        st = ctx.db.get_job(job_id)
        result = browser.submit_parked(parked)
        company = ctx.db.get_company(st.job.company_id) if st else None
        name = company.name if company else ""

        def q(status, detail=""):
            ctx.db.set_queue(job_id, status, detail=detail)
            try:
                aa.sync_status(ctx.db, ctx.settings, st, name)
            except Exception:  # noqa: BLE001
                pass

        if result.status == "submitted":
            prepared = aa.load_prepared(ctx.db, st, ctx.settings, ctx.profile())
            if prepared is not None:
                aa.record_applied(ctx.db, st, prepared, "submitted from the web app")
            q(QueueStatus.SUBMITTED)
            return "submitted", f"Submitted to {plain.clean_company(name)}"
        if result.status == "submit_unconfirmed":
            q(QueueStatus.HELD, "No confirmation page detected")
            return "held", "No confirmation page was detected. Check the site yourself to see whether it went through."
        q(QueueStatus.HELD, "submit did not complete")
        return "failed", "The site did not accept the click (no submit button found). Finish it by hand."


def default_process(settings: Settings) -> Process:
    """A bare process function using the real backend (tailor + fill)."""
    backend = RealBackend(settings)

    def process(job_id: str, report: Callable[[str, str], None], hooks: Hooks | None = None) -> tuple[str, str]:
        if hooks is None:
            hooks = Hooks(job_id, "", None, None, lambda p: None, lambda s=None: "hold", lambda m: None)
        return backend.process(job_id, report, hooks)

    return process
