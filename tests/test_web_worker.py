"""Web app worker: order, statuses, thread ownership, structure, static files. No Playwright, no network, no model."""

from __future__ import annotations

import re
import threading
import unittest
from pathlib import Path

from job_applier.web import server, worker

from .webtest_util import WebBase

WEB = Path(server.__file__).resolve().parent


class WorkerTests(WebBase):
    def make_worker(self, process):
        w = worker.Worker(self.settings, process=process)
        self.addCleanup(w.stop)
        return w

    def test_processes_oldest_first_and_updates_statuses(self):
        jobs = [self.add_job(f"Engineer {i}") for i in range(3)]
        for j in jobs:
            self.db.select_job(j.job_id)
        seen, seen_status = [], []
        threads = set()

        def fake(job_id, report):
            from job_applier.db import Database
            seen.append(job_id)
            threads.add(threading.current_thread().name)
            report("filling", "filling")
            with_db = Database(self.data / "jobs.db")
            seen_status.append(with_db.get_selection(job_id)["status"])
            with_db.close()
            return ("needs_you", "login") if job_id == jobs[1].job_id else ("ready_to_review", "filled")

        w = self.make_worker(fake)
        w.start()
        w.start_batch()
        self.assertTrue(w.idle.wait(10))
        self.assertEqual(seen, [j.job_id for j in jobs])
        self.assertEqual(seen_status, ["filling"] * 3)
        self.assertEqual(threads, {"job-applier-worker"})
        self.assertEqual([r["status"] for r in self.db.list_selections()], ["ready_to_review", "needs_you", "ready_to_review"])

    def test_failure_does_not_stop_the_worker(self):
        a, b = self.add_job("Engineer A"), self.add_job("Engineer B")
        self.db.select_job(a.job_id)
        self.db.select_job(b.job_id)

        def fake(job_id, report):
            if job_id == a.job_id:
                raise RuntimeError("boom")
            return "ready_to_review", ""

        w = self.make_worker(fake)
        w.start()
        w.start_batch()
        self.assertTrue(w.idle.wait(10))
        self.assertEqual(self.db.get_selection(a.job_id)["status"], "failed")
        self.assertEqual(self.db.get_selection(b.job_id)["status"], "ready_to_review")

    def test_unknown_result_status_becomes_failed_and_cancelled_picks_are_skipped(self):
        a, b = self.add_job("Engineer A"), self.add_job("Engineer B")
        self.db.select_job(a.job_id)
        self.db.select_job(b.job_id)
        self.db.set_selection(b.job_id, "cancelled")
        ran = []
        w = self.make_worker(lambda j, r: (ran.append(j), ("weird", ""))[1])
        w.start()
        w.start_batch()
        self.assertTrue(w.idle.wait(10))
        self.assertEqual(ran, [a.job_id])
        self.assertEqual(self.db.get_selection(a.job_id)["status"], "failed")

    def test_restart_resets_half_done_picks(self):
        a = self.add_job("Engineer A")
        self.db.select_job(a.job_id)
        self.db.set_selection(a.job_id, "filling", "x")
        ran = []
        w = self.make_worker(lambda j, r: (ran.append(j), ("ready_to_review", ""))[1])
        w.start()
        self.assertTrue(w.idle.wait(10) and (self.db.get_selection(a.job_id)["status"] == "ready_to_review" or w.idle.wait(5)))
        deadline = 100
        while ran == [] and deadline:
            threading.Event().wait(0.05)
            deadline -= 1
        self.assertEqual(ran, [a.job_id])

    def test_http_threads_never_run_the_job(self):
        a = self.add_job("Engineer A")
        ran_in = []
        w = self.make_worker(lambda j, r: (ran_in.append(threading.current_thread().name), ("ready_to_review", ""))[1])
        self.app.worker = w
        w.start()
        token, csrf = self.pair()
        from job_applier.web import board
        st, out = self.api("/api/start", {"refs": [board.job_ref(a.job_id)]}, token, csrf)
        self.assertEqual(out["accepted"], [board.job_ref(a.job_id)])
        self.assertTrue(w.idle.wait(10))
        self.assertEqual(ran_in, ["job-applier-worker"])


class StructureTests(unittest.TestCase):
    def test_only_the_worker_module_reaches_playwright_or_the_fill_code(self):
        for f in WEB.glob("*.py"):
            text = f.read_text()
            if f.name == "worker.py":
                continue
            for banned in ("playwright", "apply.browser", "run_application", "from .. import cli", "_apply_one", "autoapply"):
                self.assertNotIn(banned, text, f"{f.name} mentions {banned}")

    def test_worker_imports_the_fill_code_lazily(self):
        head = (WEB / "worker.py").read_text().split("def default_process")[0]
        imports = [l for l in head.splitlines() if l.startswith(("import ", "from "))]
        self.assertFalse([l for l in imports if "playwright" in l or "cli" in l or "browser" in l or "autoapply" in l])

    def test_static_files_use_no_external_urls(self):
        files = list((WEB / "static").iterdir())
        self.assertTrue({f.name for f in files} >= {"board.js", "app.css"})
        for f in (f for f in files if f.suffix != ".png"):
            text = f.read_text()
            self.assertFalse(re.search(r"(https?:)?//[A-Za-z0-9.-]+\.[a-z]{2,}", text.replace("/*", "")), f.name)
            self.assertNotIn("@import", text)
            self.assertNotIn("url(", text)

    def test_views_have_no_external_resources_or_inline_handlers(self):
        text = (WEB / "views.py").read_text()
        self.assertNotIn('src="http', text)
        self.assertNotIn('href="http', text)
        self.assertNotIn("onclick", text)

    def test_no_non_loopback_bind_in_source(self):
        self.assertEqual(server.BIND_HOST, "127.0.0.1")


class SetupTests(unittest.TestCase):
    def test_setup_report_is_read_only_and_prints_steps(self):
        from types import SimpleNamespace
        from job_applier.web import commands
        calls = []

        def runner(argv, **kw):
            calls.append(argv[1:])
            out = "https://mac.tail1234.ts.net (tailnet only)\n|-- / proxy http://127.0.0.1:8765" if argv[1:] == ["serve", "status"] else "100.1.1.1 mac"
            return SimpleNamespace(returncode=0, stdout=out, stderr="")

        lines = commands.setup_report(8765, "", runner=runner, find=lambda: "/x/tailscale")
        text = "\n".join(lines)
        self.assertIn("tailscale serve --bg 8765", text)
        self.assertIn("https://mac.tail1234.ts.net", text)
        self.assertEqual(calls, [["status"], ["serve", "status"]])
        none = "\n".join(commands.setup_report(8765, "", find=lambda: ""))
        self.assertIn("not found", none)


if __name__ == "__main__":
    unittest.main()
