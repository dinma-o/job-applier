"""Per-company run results, the plain-words classification, the one-check-at-a-time lock, and the web pieces
(banner, sidebar status, Needs you list, start/stop/retry/fix-link endpoints). No network; the subprocess is mocked."""

from __future__ import annotations

import contextlib
import io
import json
import os
import signal
import time
import unittest
from unittest import mock

from job_applier import checks, cli
from job_applier.db import Database
from job_applier.fetchers.base import FetchError
from job_applier.models import Company, LinkStatus
from job_applier.pipeline import ingest as I
from job_applier.web import board, views

from .test_fetch_coverage import RunBase, settings
from .test_pipeline import FakeFetcher, mkjob
from .webtest_util import WebBase


class ClassifyTests(unittest.TestCase):
    def test_plain_reasons(self):
        cases = {
            "its site does not resolve in DNS (dead domain?), while other sites were reachable": ("need_link", checks.R_GONE),
            "DNS lookup failed for x.com": ("need_link", checks.R_GONE),
            "no careers URL": ("need_link", checks.R_NO_LINK),
            "browser could not open https://x: net::ERR_CERT_DATE_INVALID": ("need_link", checks.R_CERT),
            "workable oops: HTTP 404 for https://apply.workable.com/x": ("need_link", checks.R_404),
            "timed out after 300s": ("retry", checks.R_SLOW),
            "Page.goto: Timeout 30000ms exceeded.": ("retry", checks.R_SLOW),
            "workday x: HTTP 429 for https://x": ("retry", checks.R_BUSY),
            "HTTP 503 for https://x": ("retry", checks.R_SILENT),
            "Page.goto: net::ERR_HTTP2_PROTOCOL_ERROR at https://x": ("retry", checks.R_SILENT),
            "IncompleteRead(0 bytes read)": ("retry", checks.R_CUT),
            "Exceeded 30 redirects": ("retry", checks.R_REDIRECT),
            "something odd": ("retry", checks.R_SILENT),
        }
        for err, want in cases.items():
            self.assertEqual(checks.classify(err), want, err)

    def test_no_jargon_in_any_reason(self):
        words = " ".join(v for k, v in vars(checks).items() if k.startswith("R_")).lower()
        for bad in ("dns", "http", "ats", "scope", "timeout", "429"):
            self.assertNotIn(bad, words)


class ResultRecordingTests(RunBase):
    def rows(self, run_id=None):
        q = "SELECT company_id, status, kind, message FROM fetch_company_results"
        if run_id:
            return {r[0]: tuple(r[1:]) for r in self.db.conn.execute(q + " WHERE run_id = ?", (run_id,))}
        return {r[0]: tuple(r[1:]) for r in self.db.conn.execute(q)}

    def test_every_company_gets_a_row(self):
        for cid in ("a", "b", "c", "d"):
            self.add(cid)
        fetcher = FakeFetcher({"a": [[mkjob("Backend Engineer", cid="a")]], "b": [[]], "c": [FetchError("HTTP 500")],
                               "d": [FetchError("HTTP 404 for https://x")]})
        rep = self.run_ingest(fetcher)
        got = self.rows(rep.summary_id)
        self.assertEqual(got["a"][0], "ok")
        self.assertEqual(got["b"][0], "empty")
        self.assertEqual(got["c"], ("failed", "retry", checks.R_SILENT))
        self.assertEqual(got["d"], ("failed", "need_link", checks.R_404))

    def test_no_source_is_named(self):
        self.add("nolink", ats=I.AtsType.UNKNOWN)
        self.add("ok1")
        rep = self.run_ingest(FakeFetcher({"ok1": [[]]}))
        self.assertEqual(self.rows(rep.summary_id)["nolink"], ("no_source", "need_link", checks.R_NO_LINK))

    def test_three_failures_in_a_row_stay_retryable_with_a_plain_reason(self):
        self.add("a")
        fetcher = FakeFetcher({"a": [FetchError("HTTP 500")] * 3})
        kinds = []
        for _ in range(3):
            rep = self.run_ingest(fetcher)
            kinds.append(self.rows(rep.summary_id)["a"][1:])
        self.assertEqual(kinds[0], ("retry", checks.R_SILENT))
        self.assertEqual(kinds[1], ("retry", checks.R_SILENT))
        self.assertEqual(kinds[2], ("retry", checks.R_REPEAT))  # never "need a new link"
        self.assertEqual(checks.retry_ids(self.db), ["a"])
        self.assertEqual(checks.status(self.db)["link_n"], 0)

    def test_repeated_transient_failures_never_become_need_link(self):
        errs = {"t0": "timed out after 300s", "t1": "Page.goto: Timeout 30000ms exceeded.", "t2": "HTTP 503 for https://x",
                "t3": "net::ERR_HTTP2_PROTOCOL_ERROR", "t4": "IncompleteRead(0 bytes read)", "t5": "Exceeded 30 redirects",
                "t6": "workday x: HTTP 429 for https://x"}
        for cid in errs:
            self.add(cid)
        fetcher = FakeFetcher({cid: [FetchError(e)] * 5 for cid, e in errs.items()})
        for _ in range(5):
            rep = self.run_ingest(fetcher)
            for cid, err in errs.items():
                self.assertEqual(self.rows(rep.summary_id)[cid][1], "retry", err)
        st = checks.status(self.db)
        self.assertEqual(st["need_link"], [])
        self.assertEqual(sorted(i["id"] for i in st["retry"] + st["wait"]), sorted(errs))

    def test_real_dead_links_still_need_a_new_link_on_the_first_failure(self):
        self.add("d")
        rep = self.run_ingest(FakeFetcher({"d": [FetchError("DNS lookup failed for x.com")]}))
        self.assertEqual(self.rows(rep.summary_id)["d"][1:], ("need_link", checks.R_GONE))

    def test_a_success_breaks_the_streak(self):
        self.add("a")
        fetcher = FakeFetcher({"a": [FetchError("HTTP 500"), [], FetchError("HTTP 500"), FetchError("HTTP 500")]})
        last = None
        for _ in range(4):
            last = self.run_ingest(fetcher)
        self.assertEqual(self.rows(last.summary_id)["a"][1], "retry")

    def test_stopped_run_records_every_remaining_company_as_not_checked(self):
        for cid in ("a", "b", "c"):
            self.add(cid)
        fetcher = FakeFetcher({"a": [[]], "b": [[]], "c": [[]]})
        rep = self.run_ingest(fetcher, stop=lambda: True)
        self.assertTrue(rep.stopped)
        got = self.rows(rep.summary_id)
        self.assertEqual(sorted(got), ["a", "b", "c"])
        self.assertTrue(all(v == ("not_checked", "retry", checks.R_STOPPED) for v in got.values()))
        st = checks.status(self.db)
        self.assertEqual((st["state"], len(st["not_checked"])), ("red", 3))
        self.assertEqual((st["checked"], st["total"]), (0, 3))

    def test_progress_reports_each_company(self):
        for cid in ("a", "b"):
            self.add(cid)
        seen = []
        self.run_ingest(FakeFetcher({"a": [[mkjob("Backend Engineer", cid="a")]], "b": [[]]}),
                        progress=lambda d, t, n: seen.append((d, t, n)))
        self.assertEqual([s[0] for s in seen], [1, 2])
        self.assertEqual(seen[-1][1:], (2, 1))


class StatusTests(unittest.TestCase):
    def setUp(self):
        self.db = Database(":memory:")
        self.addCleanup(self.db.close)
        for cid in ("a", "b", "c", "d"):
            self.db.upsert_company(Company(company_id=cid, name=cid.upper()))

    def run_row(self, rows, scope="all", stopped=False):
        sid = self.db.record_fetch_summary(started_at="2026-12-25T10:00:00+00:00", scope=scope, active=4, attempted=4, ok=0,
                                           empty=0, failed=0, skipped_no_source=0, deferred=0, detail={"stopped": stopped})
        self.db.record_company_results(sid, [(c, s, k, m, 0, "") for c, s, k, m in rows])
        return sid

    def test_healthy(self):
        self.run_row([(c, "ok", "", "") for c in "abcd"])
        st = checks.status(self.db)
        self.assertEqual((st["state"], st["unread"], st["read"], st["of"]), ("healthy", 0, 4, 4))

    def test_amber_counts_retry_and_link(self):
        self.run_row([("a", "ok", "", ""), ("b", "failed", "retry", "Site too slow"),
                      ("c", "failed", "need_link", "Page not found"), ("d", "no_source", "need_link", "No careers link")])
        st = checks.status(self.db)
        self.assertEqual((st["state"], st["unread"], st["retry_n"], st["link_n"]), ("amber", 3, 1, 2))
        self.assertEqual(checks.retry_ids(self.db), ["b"])

    def test_a_later_retry_clears_the_company(self):
        self.run_row([("a", "ok", "", ""), ("b", "failed", "retry", "Site too slow"), ("c", "ok", "", ""), ("d", "ok", "", "")])
        self.run_row([("b", "ok", "", "")], scope="subset")
        self.assertEqual(checks.status(self.db)["state"], "healthy")

    def test_red_only_while_companies_were_never_reached(self):
        self.run_row([("a", "ok", "", "")] + [(c, "not_checked", "retry", checks.R_STOPPED) for c in "bcd"], stopped=True)
        st = checks.status(self.db)
        self.assertEqual((st["state"], st["checked"], st["total"]), ("red", 1, 4))
        self.run_row([(c, "ok", "", "") for c in "bcd"], scope="subset")
        self.assertEqual(checks.status(self.db)["state"], "healthy")

    def test_inactive_companies_are_not_listed(self):
        self.run_row([("a", "failed", "retry", "Site too slow")] + [(c, "ok", "", "") for c in "bcd"])
        self.db.upsert_company(Company(company_id="a", name="A", active=False))
        self.assertEqual(checks.status(self.db)["unread"], 0)


class LockTests(unittest.TestCase):
    def setUp(self):
        import tempfile
        from pathlib import Path
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name)

    def test_second_run_is_refused_then_allowed_after_release(self):
        self.assertTrue(checks.acquire_lock(self.dir, "cli"))
        self.assertFalse(checks.acquire_lock(self.dir, "web"))
        checks.release_lock(self.dir)
        self.assertTrue(checks.acquire_lock(self.dir, "web"))

    def test_a_dead_process_does_not_hold_the_lock(self):
        (self.dir / checks.LOCK_NAME).write_text(json.dumps({"pid": 2 ** 22 + 12345, "ts": time.time()}))
        self.assertIsNone(checks.read_lock(self.dir))
        self.assertTrue(checks.acquire_lock(self.dir, "cli"))

    def test_pending_web_lock_is_taken_over_by_its_own_process_only(self):
        self.assertTrue(checks.acquire_lock(self.dir, "web", pending=True, nonce="abc"))
        self.assertFalse(checks.acquire_lock(self.dir, "cli"))
        with mock.patch.dict(os.environ, {"JOB_APPLIER_LOCK_NONCE": "wrong"}):
            self.assertFalse(checks.acquire_lock(self.dir, "cli"))
        with mock.patch.dict(os.environ, {"JOB_APPLIER_LOCK_NONCE": "abc"}):
            self.assertTrue(checks.acquire_lock(self.dir, "cli"))
        lock = checks.read_lock(self.dir)
        self.assertEqual((lock["source"], lock["pending"]), ("web", False))

    def test_pending_lock_that_never_started_goes_stale(self):
        checks.acquire_lock(self.dir, "web", pending=True, nonce="abc")
        self.assertIsNone(checks.read_lock(self.dir, now=time.time() + checks.PENDING_SECONDS + 5))

    def test_cli_fetch_refuses_while_another_check_runs(self):
        checks.acquire_lock(self.dir, "web")
        ctx = type("C", (), {"db": None, "args": type("A", (), {"company": None, "force": False})(),
                             "settings": type("S", (), {"ingest": settings(), "data_dir": self.dir})()})()
        with self.assertRaises(checks.AlreadyRunning):
            cli._run_fetch(ctx)

    def test_stop_signals_only_a_job_applier_fetch(self):
        checks.acquire_lock(self.dir, "cli")
        sent = []
        ok, _ = checks.stop_running(self.dir, kill=lambda pid, sig: sent.append((pid, sig)),
                                    command_of=lambda pid: "/usr/bin/python3 -m job_applier fetch --force")
        self.assertTrue(ok)
        self.assertEqual(sent, [(os.getpid(), signal.SIGTERM)])
        ok, _ = checks.stop_running(self.dir, kill=lambda *a: sent.append(a), command_of=lambda pid: "/bin/vim notes.txt")
        self.assertFalse(ok)
        self.assertEqual(len(sent), 1)

    def test_progress_is_read_for_the_lock_holder(self):
        checks.acquire_lock(self.dir, "cli", scope="full")
        p = checks.Progress(self.dir, "full")
        p.update(212, 556, 3, force=True)
        run = checks.running(self.dir)
        self.assertEqual((run["done"], run["total"], run["new"], run["starting"]), (212, 556, 3, False))

    def test_commands(self):
        with mock.patch("job_applier.checks.shutil.which", return_value=None):
            self.assertEqual(checks.build_command("daily", python="py")[-2:], ["fetch", "--force"])  # what ./run daily fetches
            self.assertEqual(checks.build_command("full", python="py")[-1], "--force")
            self.assertEqual(checks.build_command("retry", python="py")[-1], "--retry-unread")
            self.assertEqual(checks.build_command("retry", ["a", "b"], python="py")[-2:], ["--companies", "a,b"])
        with mock.patch("job_applier.checks.shutil.which", return_value="/usr/bin/caffeinate"):
            self.assertEqual(checks.build_command("quick", python="py")[:3], ["caffeinate", "-i", "py"])

    def test_battery_parse_and_silence(self):
        out = type("R", (), {"stdout": "Now drawing from 'Battery Power'\n -InternalBattery-0 (id=1)\t34%; discharging"})()
        with mock.patch("job_applier.checks.sys.platform", "darwin"):
            self.assertEqual(checks.battery(run=lambda *a, **k: out), {"on_battery": True, "percent": 34})
            self.assertIsNone(checks.battery(run=mock.Mock(side_effect=OSError)))
        with mock.patch("job_applier.checks.sys.platform", "linux"):
            self.assertIsNone(checks.battery(run=lambda *a, **k: out))


class FixLinkTests(unittest.TestCase):
    def test_url_validation(self):
        self.assertEqual(checks.clean_url("https://x.com/careers"), "https://x.com/careers")
        self.assertEqual(checks.clean_url("stripe.com/jobs"), "https://stripe.com/jobs")
        for bad in ("", "javascript:alert(1)", "ftp://x.com", "https://", "not a url", "https://nodot", "http://a.com/ b"):
            self.assertIsNone(checks.clean_url(bad), bad)

    def test_sheet_is_updated_with_a_backup(self):
        import tempfile
        from pathlib import Path
        with tempfile.TemporaryDirectory() as t:
            f = Path(t) / "Companies.csv"
            f.write_text("Company,Careers URL,Notes\nOld Co,https://dead.example,keep me\nOther,https://o.com,x\n", encoding="utf-8")
            self.assertTrue(checks.update_sheet_link(f, "old-co", "https://new.example/careers"))
            self.assertIn("Old Co,https://new.example/careers,keep me", f.read_text())
            self.assertIn("Other,https://o.com,x", f.read_text())
            baks = list(Path(t).glob("Companies.csv.bak-*"))
            self.assertEqual(len(baks), 1)
            self.assertIn("https://dead.example", baks[0].read_text())
            self.assertFalse(checks.update_sheet_link(f, "nobody", "https://z.com"))


class WebChecksBase(WebBase):
    def setUp(self):
        super().setUp()
        patcher = mock.patch.object(checks, "proc_start", return_value="")  # no `ps` calls (some tests mock Popen)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.token, self.csrf = self.pair()
        for cid, name in (("kinaxis", "Kinaxis"), ("honeywell", "Honeywell"), ("emera", "Emera"), ("okco", "OkCo")):
            self.db.upsert_company(Company(company_id=cid, name=name, careers_url="https://old.example/x"))

    def seed_run(self, rows, scope="all", stopped=False):
        sid = self.db.record_fetch_summary(started_at=board._utc_iso() if hasattr(board, "_utc_iso") else "2026-12-25T10:00:00+00:00",
                                           scope=scope, active=5, attempted=4, ok=0, empty=0, failed=0, skipped_no_source=0,
                                           deferred=0, detail={"stopped": stopped})
        self.db.record_company_results(sid, [(c, s, k, m, 0, "") for c, s, k, m in rows])
        return sid

    def amber(self):
        self.seed_run([("kinaxis", "failed", "need_link", checks.R_GONE), ("honeywell", "failed", "retry", checks.R_SLOW),
                       ("emera", "failed", "retry", checks.R_SILENT), ("okco", "ok", "", ""), ("acme", "ok", "", "")])

    def get(self, path):
        st, _, body = self.request("GET", path, cookie=self.token)
        return st, body.decode()

    def _no_dns(self):
        p = mock.patch.object(checks, "resolves_public", return_value=True)
        p.start()
        self.addCleanup(p.stop)


class WebChecksTests(WebChecksBase):
    def test_healthy_has_no_banner(self):
        self.seed_run([(c, "ok", "", "") for c in ("kinaxis", "honeywell", "emera", "okco", "acme")])
        _, html = self.get("/")
        self.assertNotIn('id="checkbanner"', html)
        self.assertIn("All 5 read", html)

    def test_summary_fallback_when_run_has_no_company_rows(self):
        self.db.record_fetch_summary(started_at="2026-12-25T10:00:00+00:00", scope="all", active=556, attempted=556, ok=548,
                                     empty=8, failed=8, skipped_no_source=0, deferred=0, detail={})
        _, html = self.get("/")
        self.assertIn("548 of 556 read", html)
        self.assertNotIn("All 0 read", html)
        self.assertIn('dotc am', html)

    def test_summary_fallback_all_read_is_green(self):
        self.db.record_fetch_summary(started_at="2026-12-25T10:00:00+00:00", scope="all", active=10, attempted=10, ok=10,
                                     empty=0, failed=0, skipped_no_source=0, deferred=0, detail={})
        _, html = self.get("/")
        self.assertIn("All 10 read", html)
        self.assertNotIn("All 0 read", html)

    def test_amber_banner_and_footer(self):
        self.amber()
        _, html = self.get("/")
        self.assertIn("3 companies weren&#x27;t checked in today&#x27;s full check.".replace("&#x27;", "'"), html.replace("&#x27;", "'"))
        self.assertIn("2 can be retried now · 1 needs a new link", html)
        self.assertIn("Retry 2", html)
        self.assertIn('href="/settings#companies"', html)
        self.assertIn("3 not checked", html)
        self.assertIn("Check now", html)

    def test_red_banner_when_run_stopped_early(self):
        self.seed_run([("acme", "ok", "", "")] + [(c, "not_checked", "retry", checks.R_STOPPED)
                                                  for c in ("kinaxis", "honeywell", "emera", "okco")], stopped=True)
        _, html = self.get("/")
        self.assertIn("check stopped early.", html)
        self.assertIn("Only 1 of 5 companies were checked.", html)
        self.assertIn("Run again", html)
        self.assertIn('class="ban red"', html)

    def test_needs_page_names_every_unread_company_with_a_reason(self):
        self.amber()
        _, html = self.get("/needs")
        self.assertIn('id="unchecked"', html)
        for name, why in (("Kinaxis", checks.R_GONE), ("Honeywell", checks.R_SLOW), ("Emera", "Site didn")):
            self.assertIn(name, html)
            self.assertIn(why, html)
        self.assertIn("Need a new link · 1", html)
        self.assertIn("Retry all 2", html)
        self.assertIn("Fix link", html)

    def test_stopped_page_lists_all_not_checked(self):
        names = [f"Co{i:03d}" for i in range(60)]
        for i, n in enumerate(names):
            self.db.upsert_company(Company(company_id=f"co{i:03d}", name=n))
        self.seed_run([(f"co{i:03d}", "not_checked", "retry", checks.R_STOPPED) for i in range(60)], stopped=True)
        _, html = self.get("/needs")
        self.assertIn("Not checked (check stopped early) · 60", html)  # now a collapsed list under a one-line summary with Run again
        for n in names:
            self.assertIn(n, html)
        self.assertIn('id="cfilter"', html)

    def test_badge_counts_applications_plus_need_link_only(self):
        self.amber()
        _, html = self.get("/")
        self.assertIn('<span class="badge ">1</span>', html.replace('badge "', 'badge "'))  # 1 need-link, 0 applications
        self.assertIn("1 need you", html)  # the hidden counter line

    def test_endpoints_need_auth_and_csrf(self):
        for path in ("/api/checks/start", "/api/checks/stop", "/api/checks/fix-link"):
            st, _, _ = self.request("POST", path, json_body={"mode": "quick"})
            self.assertEqual(st, 401)
            st, _, _ = self.request("POST", path, json_body={"mode": "quick"}, cookie=self.token)
            self.assertEqual(st, 403)
        st, _, _ = self.request("GET", "/api/checks/status")
        self.assertEqual(st, 401)

    def test_start_builds_the_command_and_blocks_a_second_run(self):
        with mock.patch("job_applier.checks.subprocess.Popen") as popen:
            st, j = self.api("/api/checks/start", {"mode": "full"}, self.token, self.csrf)
            self.assertEqual((st, j["ok"]), (200, True))
            cmd = popen.call_args.args[0]
            self.assertIn("job_applier", cmd)
            self.assertEqual(cmd[-2:], ["fetch", "--force"])
            self.assertEqual(popen.call_args.kwargs["cwd"], str(self.root))
            st, j = self.api("/api/checks/start", {"mode": "quick"}, self.token, self.csrf)
            self.assertEqual((st, j["ok"]), (409, False))
            self.assertEqual(popen.call_count, 1)
        _, html = self.get("/")
        self.assertIn("Starting the check", html)
        self.assertIn("data-stop", html)
        st, _, body = self.request("GET", "/api/checks/status", cookie=self.token)
        self.assertTrue(json.loads(body)["running"])

    def test_retry_modes(self):
        self.amber()
        with mock.patch("job_applier.checks.subprocess.Popen") as popen:
            st, _ = self.api("/api/checks/start", {"mode": "retry"}, self.token, self.csrf)
            self.assertEqual(st, 200)
            self.assertEqual(popen.call_args.args[0][-1], "--retry-unread")
        checks.release_lock(self.data)
        (self.data / checks.LOCK_NAME).unlink(missing_ok=True)
        with mock.patch("job_applier.checks.subprocess.Popen") as popen:
            st, _ = self.api("/api/checks/start", {"mode": "retry", "ids": ["honeywell", "nope"]}, self.token, self.csrf)
            self.assertEqual(st, 200)
            self.assertEqual(popen.call_args.args[0][-2:], ["--companies", "honeywell"])
        (self.data / checks.LOCK_NAME).unlink(missing_ok=True)
        st, j = self.api("/api/checks/start", {"mode": "bogus"}, self.token, self.csrf)
        self.assertEqual(st, 400)

    def test_nothing_to_retry(self):
        self.seed_run([(c, "ok", "", "") for c in ("kinaxis", "honeywell", "emera", "okco", "acme")])
        st, j = self.api("/api/checks/start", {"mode": "retry"}, self.token, self.csrf)
        self.assertEqual(st, 409)

    def test_stop_only_signals_a_real_fetch(self):
        checks.acquire_lock(self.data, "cli")
        with mock.patch("job_applier.checks.os.kill") as kill, \
                mock.patch("job_applier.checks._command_of", return_value="python -m job_applier fetch"):
            st, j = self.api("/api/checks/stop", {}, self.token, self.csrf)
            self.assertEqual((st, j["ok"]), (200, True))
            self.assertIn(mock.call(os.getpid(), signal.SIGTERM), kill.call_args_list)
        with mock.patch("job_applier.checks.os.kill") as kill, \
                mock.patch("job_applier.checks._command_of", return_value="/Applications/Safari"):
            st, j = self.api("/api/checks/stop", {}, self.token, self.csrf)
            self.assertEqual(st, 409)
            self.assertNotIn(mock.call(os.getpid(), signal.SIGTERM), kill.call_args_list)

    def test_fix_link_validates_updates_sheet_and_queues_a_retry(self):
        self._no_dns()  # resolves_public would do a real DNS lookup inside the server thread (10 s client timeout)
        self.settings.paths.companies_source = "data/Companies.csv"
        sheet = self.data / "Companies.csv"
        sheet.write_text("Company,Careers URL\nKinaxis,https://dead.example\n", encoding="utf-8")
        st, j = self.api("/api/checks/fix-link", {"company_id": "kinaxis", "url": "javascript:alert(1)"}, self.token, self.csrf)
        self.assertEqual(st, 400)
        self.assertIn("dead.example", sheet.read_text())
        with mock.patch("job_applier.checks.subprocess.Popen") as popen:
            st, j = self.api("/api/checks/fix-link", {"company_id": "kinaxis", "url": "kinaxis.com/careers"}, self.token, self.csrf)
        self.assertEqual((st, j["ok"], j["started"], j["sheet"]), (200, True, True, True))
        self.assertIn("https://kinaxis.com/careers", sheet.read_text())
        self.assertTrue(list(self.data.glob("Companies.csv.bak-*")))
        c = self.db.get_company("kinaxis")
        self.assertEqual((c.careers_url, c.link_status), ("https://kinaxis.com/careers", LinkStatus.UNCHECKED))
        self.assertEqual(popen.call_args.args[0][-2:], ["--companies", "kinaxis"])
        st, j = self.api("/api/checks/fix-link", {"company_id": "nobody", "url": "https://a.com"}, self.token, self.csrf)
        self.assertEqual(st, 400)


def _ago(days=0.0, minutes=0.0):
    from datetime import datetime, timedelta, timezone
    return (datetime.now(timezone.utc) - timedelta(days=days, minutes=minutes)).replace(microsecond=0).isoformat()


class SilentZeroTests(WebChecksBase):
    def reads(self, cid, days_and_counts):
        for d, n in days_and_counts:
            self.db.record_fetch_run(cid, started_at=_ago(d), ok=True, job_count=n)

    def test_showed_jobs_before_then_nothing_for_two_weeks(self):
        self.add_job("Software Engineer")  # acme has listed a job
        self.reads("acme", [(30, 4), (20, 0), (10, 0), (1, 0)])
        st = checks.status(self.db)
        self.assertEqual([(i["id"], i["reason"]) for i in st["need_link"]], [("acme", checks.R_SILENT_BEFORE)])
        self.assertEqual((st["link_n"], st["unread"]), (1, 0))

    def test_zeros_for_less_than_two_weeks_are_fine(self):
        self.add_job("Software Engineer")
        self.reads("acme", [(30, 4), (10, 0), (1, 0)])
        self.assertEqual(checks.status(self.db)["need_link"], [])

    def test_never_shown_a_job_after_five_reads(self):
        self.reads("okco", [(20, 0), (15, 0), (10, 0), (5, 0), (2, 0)])
        self.reads("emera", [(20, 0), (10, 0), (5, 0), (2, 0)])  # only 4 different days
        st = checks.status(self.db)
        self.assertEqual([(i["id"], i["reason"]) for i in st["need_link"]], [("okco", checks.R_NEVER)])

    def test_they_show_in_needs_you_and_the_badge_but_not_the_banner(self):
        self.reads("okco", [(20, 0), (15, 0), (10, 0), (5, 0), (2, 0)])
        _, html = self.get("/needs")
        self.assertIn("OkCo", html)
        self.assertIn("Never shown a job", html)
        self.assertIn("Need a new link · 1", html)
        _, home = self.get("/")
        self.assertNotIn('class="ban"', home)  # no amber banner
        self.assertNotIn('class="ban red"', home)
        self.assertNotIn("weren't checked", home)
        self.assertNotIn("1 need you", home)  # a quiet "never shown a job" company is on the Needs-you page, not in the badge

    def test_banner_panel_and_page_counts_agree(self):
        import re
        self.amber()  # 1 need-link (kinaxis) + 2 retry
        self.reads("okco", [(20, 0), (15, 0), (10, 0), (5, 0), (2, 0)])  # + 1 silent zero
        st = checks.status(self.db)
        self.assertEqual((st["unread"], st["run_link_n"], st["silent_n"], st["link_n"]), (3, 1, 1, 2))
        _, home = self.get("/")
        banner = re.search(r'id="checkbanner">(.*?)</div></div>', home, re.S).group(1)
        text = re.sub(r"<[^>]+>", " ", banner).replace("&#x27;", "'")
        self.assertIn("3 companies weren't checked", text)
        self.assertIn("1 needs a new link · 1 other showing no jobs for 2 weeks", text)
        self.assertIn("need a new link", home)  # the badge counts companies the last check could not read (run_link_n)
        _, needs = self.get("/needs")
        self.assertIn("Need a new link · 1", needs)  # the badge's companies; the quiet zero sits in a collapsed list
        self.assertIn("Read fine, but showing no jobs for a while · 1", needs)
        self.assertIn('href="/settings#companies"', needs)
        self.assertIn("1 needs a new link. 2 can be retried.", needs)  # the badge's words, not the unread count
        self.assertNotIn('2 companies need a new link', home)  # the badge phrase: companies the check could not read; quiet zeros are listed on /needs only

    def test_snooze_hides_it_from_badge_and_banner_then_it_comes_back(self):
        self.amber()
        before = checks.status(self.db)
        self.assertEqual(before["unread"], 3)
        st, j = self.api("/api/checks/exit", {"company_id": "kinaxis", "action": "snooze"}, self.token, self.csrf)
        self.assertEqual((st, j["ok"]), (200, True))
        after = checks.status(self.db)
        self.assertEqual((after["unread"], after["link_n"]), (2, 0))
        _, home = self.get("/")
        self.assertNotIn("need a new link", home)
        later = checks.status(self.db, now=checks.now_utc() + __import__("datetime").timedelta(days=8))
        self.assertEqual(later["link_n"], 1)

    def test_snooze_and_stop_tracking_can_be_undone(self):
        self.settings.paths.companies_source = "data/Companies.csv"
        sheet = self.data / "Companies.csv"
        sheet.write_text("Company,Careers URL,Active\nKinaxis,https://dead.example,yes\n", encoding="utf-8")
        self.amber()
        self.api("/api/checks/exit", {"company_id": "kinaxis", "action": "snooze"}, self.token, self.csrf)
        self.assertEqual(checks.status(self.db)["link_n"], 0)
        st, j = self.api("/api/checks/exit", {"company_id": "kinaxis", "action": "unsnooze"}, self.token, self.csrf)
        self.assertEqual((st, j["ok"]), (200, True))
        self.assertEqual(checks.status(self.db)["link_n"], 1)
        self.api("/api/checks/exit", {"company_id": "kinaxis", "action": "stop"}, self.token, self.csrf)
        self.assertFalse(self.db.get_company("kinaxis").active)
        st, j = self.api("/api/checks/exit", {"company_id": "kinaxis", "action": "restart"}, self.token, self.csrf)
        self.assertEqual((st, j["ok"]), (200, True))
        self.assertTrue(self.db.get_company("kinaxis").active)
        self.assertIn("Kinaxis,https://dead.example,yes", sheet.read_text())

    def test_needs_page_confirms_in_the_page_and_offers_add_company(self):
        self.amber()
        _, html = self.get("/needs")
        self.assertIn("/static/needs.js", html)
        self.assertIn('href="/companies/add"', html)
        js = self.request("GET", "/static/needs.js")[2].decode()
        self.assertNotIn("window.confirm", js)
        self.assertIn("Undo", js)

    def test_dead_ends_link_back_and_errors_are_plain(self):
        st, html = self.get("/nothing-here")
        self.assertEqual(st, 404)
        self.assertIn('href="/"', html)
        self.assertIn("Back to Home", html)  # the Board became Home at / (UI reorg); same URL
        st, hd, body = self.request("POST", "/api/checks/start", json_body={}, cookie=self.token)
        self.assertEqual(st, 403)
        self.assertIn("Reload", __import__("json").loads(body)["message"])
        for bad in ("Failed (", "Refused."):
            for f in ("board.js", "checks.js", "review.js", "applied.js", "devices.js", "ui.js"):
                self.assertNotIn(bad, self.request("GET", "/static/" + f)[2].decode(), f)

    def test_pair_page_is_phone_copy_off_the_mac_and_shows_commands_on_it(self):
        self.request("GET", "/pair")
        _, _, phone = self.request("GET", "/pair", headers={"X-Forwarded-Host": "mac.example.ts.net", "X-Forwarded-For": "100.64.0.9"})
        text = phone.decode()
        self.assertNotIn("./run", text)
        self.assertNotIn("8765", text)
        self.assertIn("Show a pairing code", text)
        self.assertIn('<label for="code">Pairing code</label>', text)
        _, _, mac = self.request("GET", "/pair")
        self.assertIn("./run web pair", mac.decode())
        self.assertNotIn("8765", mac.decode())

    def test_stop_tracking_updates_the_sheet_with_a_backup(self):
        self.settings.paths.companies_source = "data/Companies.csv"
        sheet = self.data / "Companies.csv"
        sheet.write_text("Company,Careers URL,Active\nKinaxis,https://dead.example,yes\nEmera,https://e.com,yes\n", encoding="utf-8")
        self.amber()
        st, j = self.api("/api/checks/exit", {"company_id": "kinaxis", "action": "stop"}, self.token, self.csrf)
        self.assertEqual(st, 200)
        self.assertIn("Kinaxis,https://dead.example,no", sheet.read_text())
        self.assertIn("Emera,https://e.com,yes", sheet.read_text())
        self.assertTrue(list(self.data.glob("Companies.csv.bak-before-stop-tracking-*")))
        self.assertFalse(self.db.get_company("kinaxis").active)
        self.assertEqual(checks.status(self.db)["link_n"], 0)

    def test_manual_only_adds_to_the_list_and_deactivates(self):
        from job_applier import manual_only
        self.amber()
        st, j = self.api("/api/checks/exit", {"company_id": "kinaxis", "action": "manual"}, self.token, self.csrf)
        self.assertEqual(st, 200)
        rows = manual_only.load_manual_only(self.settings.path(self.settings.paths.manual_only))
        self.assertEqual([r["company"] for r in rows], ["Kinaxis"])
        self.assertFalse(self.db.get_company("kinaxis").active)
        st, j = self.api("/api/checks/exit", {"company_id": "kinaxis", "action": "nonsense"}, self.token, self.csrf)
        self.assertEqual(st, 400)

    def test_exit_needs_csrf(self):
        st, _, _ = self.request("POST", "/api/checks/exit", json_body={"company_id": "kinaxis", "action": "snooze"}, cookie=self.token)
        self.assertEqual(st, 403)


class PacingTests(WebChecksBase):
    def busy_run(self, minutes_ago):
        sid = self.db.record_fetch_summary(started_at=_ago(0, minutes_ago), scope="all", active=5, attempted=4, ok=0, empty=0,
                                           failed=1, skipped_no_source=0, deferred=0, detail={})
        self.db.record_company_results(sid, [("honeywell", "failed", "retry", checks.R_BUSY, 0, ""), ("emera", "failed", "retry", checks.R_SLOW, 0, "")])
        self.db.conn.execute("UPDATE fetch_company_results SET at = ?", (_ago(0, minutes_ago),))
        self.db.conn.commit()

    def test_a_busy_site_waits_for_its_cooldown(self):
        self.busy_run(5)
        st = checks.status(self.db)
        self.assertEqual([i["id"] for i in st["wait"]], ["honeywell"])
        self.assertEqual(checks.retry_ids(self.db), ["emera"])
        self.assertEqual(st["unread"], 2)
        _, html = self.get("/needs")
        self.assertIn("Retry after", html)
        self.assertIn("Retry all 1", html)
        _, home = self.get("/")
        self.assertRegex(home, r"1 (can be retried )?after \d\d:\d\d")
        s, j = self.api("/api/checks/start", {"mode": "retry", "ids": ["honeywell"]}, self.token, self.csrf)
        self.assertEqual(s, 409)
        self.assertIn("Retry after", j["message"])

    def test_after_the_cooldown_it_can_be_retried(self):
        self.busy_run(checks.BUSY_COOLDOWN_MINUTES + 5)
        self.assertEqual(sorted(checks.retry_ids(self.db)), ["emera", "honeywell"])
        self.assertEqual(checks.status(self.db)["wait"], [])

    def test_busy_and_slow_workday_never_become_need_link(self):
        from job_applier.models import AtsType
        for cid, ats in (("wd", AtsType.WORKDAY), ("gh", AtsType.GREENHOUSE)):
            self.db.upsert_company(Company(company_id=cid, name=cid.upper(), ats_type=ats))
        for _ in range(3):
            sid = self.db.record_fetch_summary(started_at=_ago(), scope="all", active=2, attempted=2, ok=0, empty=0, failed=2,
                                               skipped_no_source=0, deferred=0, detail={})
            rep = I.IngestReport()
            rep.companies_failed = [("wd", "timed out after 300s"), ("gh", "HTTP 429 for https://x")]
            self.db.record_company_results(sid, checks.rows_from_report(self.db, rep, sid))
        rows = {r[0]: r[1:] for r in self.db.conn.execute("SELECT company_id, kind, message FROM fetch_company_results WHERE run_id = (SELECT MAX(run_id) FROM fetch_company_results)")}
        self.assertEqual(rows["wd"][0], "retry")
        self.assertEqual(rows["gh"][0], "retry")


class ResumeAndStopTests(WebChecksBase):
    def test_run_again_covers_only_the_unreached(self):
        self.seed_run([("kinaxis", "failed", "retry", checks.R_SLOW), ("honeywell", "not_checked", "retry", checks.R_STOPPED),
                       ("emera", "not_checked", "retry", checks.R_STOPPED)], stopped=True)
        self.assertEqual(sorted(checks.unreached_ids(self.db)), ["emera", "honeywell"])
        self.assertEqual(sorted(checks.retry_ids(self.db)), ["emera", "honeywell", "kinaxis"])
        self.assertEqual(checks.build_command("resume", python="py")[-1], "--unreached")
        with mock.patch("job_applier.checks.subprocess.Popen") as popen:
            st, j = self.api("/api/checks/start", {"mode": "resume"}, self.token, self.csrf)
        self.assertEqual(st, 200)
        self.assertEqual(popen.call_args.args[0][-2:], ["fetch", "--unreached"])
        _, html = self.get("/")
        self.assertNotIn('data-start="resume"', html)  # running now: no banner

    def test_run_again_buttons_say_resume(self):
        self.seed_run([("acme", "ok", "", "")] + [(c, "not_checked", "retry", checks.R_STOPPED) for c in ("kinaxis", "honeywell")], stopped=True)
        _, html = self.get("/")
        self.assertIn('data-start="resume"', html)
        _, needs = self.get("/needs")
        self.assertIn('data-start="resume"', needs)

    def test_nothing_unreached_is_refused(self):
        st, j = self.api("/api/checks/start", {"mode": "resume"}, self.token, self.csrf)
        self.assertEqual(st, 409)

    def test_a_stopped_run_does_not_age_jobs(self):
        j = self.add_job("Software Engineer")
        self.db.conn.execute("UPDATE companies SET ats_type = 'greenhouse' WHERE company_id = 'acme'")
        self.db.conn.commit()

        class F:
            ats_type = I.AtsType.GREENHOUSE

            def fetch(self, *a, **k):
                raise AssertionError("must not be fetched")

        with mock.patch.object(I, "get_fetcher", lambda ats: F()):
            from tests.test_fetch_coverage import criteria
            rep = I.ingest_all(self.db, object(), criteria(title_include=["engineer"]), settings(), stop=lambda: True)
        self.assertTrue(rep.stopped)
        row = self.db.conn.execute("SELECT missed_runs, closed_at FROM jobs WHERE job_id = ?", (j.job_id,)).fetchone()
        self.assertEqual((row["missed_runs"], row["closed_at"]), (0, None))
        self.assertTrue(self.db.get_job(j.job_id).is_open)


class LinkTestTests(WebChecksBase):
    def run_test(self, result, url="https://new.example/careers"):
        self.app.prober = lambda db, settings, cid, u: result
        st, j = self.api("/api/checks/test-link", {"company_id": "kinaxis", "url": url}, self.token, self.csrf)
        self.assertEqual((st, j["ok"]), (200, True))
        for _ in range(100):
            s, _, body = self.request("GET", f"/api/checks/test-link?id={j['id']}", cookie=self.token)
            res = json.loads(body)
            if res.get("state") == "done":
                return res
            time.sleep(0.05)
        self.fail("link test never finished")

    def test_found_openings(self):
        res = self.run_test({"ok": True, "found": 7})
        self.assertEqual((res["ok"], res["found"]), (True, 7))

    def test_could_not_read(self):
        res = self.run_test({"ok": False, "found": 0})
        self.assertEqual((res["ok"], res["found"]), (False, 0))

    def test_bad_address_and_auth(self):
        st, j = self.api("/api/checks/test-link", {"company_id": "kinaxis", "url": "javascript:x"}, self.token, self.csrf)
        self.assertEqual(st, 400)
        st, _, _ = self.request("POST", "/api/checks/test-link", json_body={"company_id": "kinaxis", "url": "https://a.com"}, cookie=self.token)
        self.assertEqual(st, 403)
        st, _, _ = self.request("GET", "/api/checks/test-link?id=x")
        self.assertEqual(st, 401)

    def test_probe_uses_the_normal_fetcher_once_and_saves_nothing(self):
        class F:
            def __init__(self):
                self.calls = []

            def fetch(self, company, http, *, search_terms):
                self.calls.append(company.careers_url)
                return [object(), object()]

        f = F()
        res = checks.probe_link(self.db, self.settings, "kinaxis", "https://new.example/c", http=object(), fetcher_for=lambda ats: f)
        self.assertEqual(res, {"ok": True, "found": 2})
        self.assertEqual(f.calls, ["https://new.example/c"])
        self.assertEqual(self.db.get_company("kinaxis").careers_url, "https://old.example/x")
        boom = type("B", (), {"fetch": lambda self, *a, **k: (_ for _ in ()).throw(RuntimeError("x"))})()
        self.assertEqual(checks.probe_link(self.db, self.settings, "kinaxis", "https://n.example", http=object(), fetcher_for=lambda a: boom)["ok"], False)


class LockSafetyTests(unittest.TestCase):
    def setUp(self):
        import contextlib, io, tempfile
        from pathlib import Path
        from types import SimpleNamespace
        from job_applier.config import IngestSettings, Settings
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.dir = self.root / "data"
        self.dir.mkdir()
        self.db = Database(self.dir / "jobs.db")
        self.addCleanup(self.db.close)
        self.settings = Settings(root=self.root, ingest=IngestSettings(wait_for_network_minutes=2))
        self.args = SimpleNamespace(score_limit=None, company=None, companies="", force=False, retry_unread=False, unreached=False)
        self.ctx = SimpleNamespace(db=self.db, settings=self.settings, args=self.args, network_probe=lambda h: True,
                                   sleep=lambda s: None)
        self.quiet = contextlib.redirect_stdout(io.StringIO())
        self.quiet.__enter__()
        self.addCleanup(self.quiet.__exit__, None, None, None)

    def test_pending_lock_is_taken_over_before_the_network_wait(self):
        self.assertTrue(checks.acquire_lock(self.dir, "web", scope="full", pending=True, nonce="n1"))
        seen = []

        def offline_wait(ctx, **kw):
            seen.append(checks.read_lock(self.dir))
            # a second start while we wait offline must be refused, even after the pending window would have lapsed
            seen.append(checks.acquire_lock(self.dir, "web", pending=True, nonce="n2"))
            seen.append(checks.read_lock(self.dir, now=time.time() + checks.PENDING_SECONDS + 60))
            return False

        with mock.patch.dict(os.environ, {"JOB_APPLIER_LOCK_NONCE": "n1"}), mock.patch.object(cli, "_network_ok", side_effect=offline_wait):
            self.assertEqual(cli.cmd_fetch(self.ctx), 1)
        lock, second, much_later = seen
        self.assertEqual((lock["pid"], lock["pending"], lock["source"]), (os.getpid(), False, "web"))
        self.assertFalse(second)
        self.assertIsNotNone(much_later)  # a live holder never goes stale
        self.assertIsNone(checks.read_lock(self.dir))  # and it was released on the way out

    def test_early_exits_release_the_lock(self):
        self.args.retry_unread = True
        with mock.patch.object(checks, "retry_ids", return_value=[]):
            self.assertEqual(cli.cmd_fetch(self.ctx), 0)  # nothing to retry
        self.assertIsNone(checks.read_lock(self.dir))
        self.args.retry_unread = False
        self.ctx.network_probe = lambda h: False
        self.assertEqual(cli.cmd_fetch(self.ctx), 1)  # offline, gave up
        self.assertIsNone(checks.read_lock(self.dir))
        self.ctx.network_probe = lambda h: True
        with mock.patch.object(cli, "_run_fetch", side_effect=RuntimeError("boom")):
            with self.assertRaises(RuntimeError):
                cli.cmd_fetch(self.ctx)
        self.assertIsNone(checks.read_lock(self.dir))
        self.assertFalse(cli._HELD_LOCKS)

    def test_lock_timestamp_is_refreshed_while_running(self):
        checks.acquire_lock(self.dir, "cli")
        first = checks.read_lock(self.dir)["ts"]
        time.sleep(0.02)
        hb = checks.Heartbeat(self.dir, every=0.01).start()
        time.sleep(0.15)
        hb.stop()
        self.assertGreater(checks.read_lock(self.dir)["ts"], first)

    def test_two_starters_on_a_stale_lock_cannot_both_win(self):
        import threading
        for _ in range(15):
            checks.release_lock(self.dir)
            (self.dir / checks.LOCK_NAME).write_text(json.dumps({"pid": 2 ** 22 + 99, "ts": time.time(), "pending": False}))
            barrier, wins = threading.Barrier(2), []

            def start():
                barrier.wait()
                wins.append(checks.acquire_lock(self.dir, "cli"))

            ts = [threading.Thread(target=start) for _ in range(2)]
            [t.start() for t in ts]
            [t.join() for t in ts]
            self.assertEqual(sorted(wins), [False, True])

    def test_a_reused_pid_is_not_a_live_lock(self):
        checks.acquire_lock(self.dir, "cli")
        lock = json.loads((self.dir / checks.LOCK_NAME).read_text())
        self.assertTrue(lock["started"])  # this process's start time is stored
        self.assertIsNotNone(checks.read_lock(self.dir))
        (self.dir / checks.LOCK_NAME).write_text(json.dumps({**lock, "started": "Mon Jan  1 00:00:00 2001"}))
        self.assertIsNone(checks.read_lock(self.dir))  # same pid, different process: stale
        self.assertTrue(checks.acquire_lock(self.dir, "cli"))

    def test_daily_stops_after_a_stopped_fetch(self):
        report = type("R", (), {"stopped": True, "outage_aborted": False, "canary_warnings": [],
                                "summary_lines": lambda self: ["fetch summary"]})()
        out = io.StringIO()
        boom = AssertionError("must not run after a stopped fetch")
        with mock.patch.object(cli, "_run_fetch", return_value=report), contextlib.redirect_stdout(out), \
             mock.patch.object(cli, "_run_board_repair", side_effect=boom), mock.patch.object(cli, "_run_liveness", side_effect=boom), \
             mock.patch.object(cli, "_run_daily_score", side_effect=boom), mock.patch.object(cli, "_run_sync", side_effect=boom), \
             mock.patch.object(cli, "_run_digest", side_effect=boom), mock.patch.object(cli, "_run_dashboard", side_effect=boom), \
             mock.patch.object(cli, "_notify_iphone", side_effect=boom), mock.patch.object(cli, "_notify_unchecked"):
            self.assertEqual(cli.cmd_daily(self.ctx), 1)
        self.assertIn("stopped before it finished", out.getvalue())
        self.assertIsNone(checks.read_lock(self.dir))

    def test_daily_board_repair_runs_under_the_lock_and_is_skipped_when_someone_else_holds_it(self):
        report = type("R", (), {"stopped": False, "outage_aborted": False, "canary_warnings": [],
                                "summary_lines": lambda self: []})()
        held = []
        patches = [mock.patch.object(cli, n) for n in ("_run_liveness", "_run_daily_score", "_run_sync", "_run_digest",
                                                       "_run_dashboard", "_notify_iphone", "_notify_unchecked")]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        cli._run_liveness.return_value = type("L", (), {"summary_lines": lambda self: []})()
        with mock.patch.object(cli, "_run_fetch", return_value=report), \
             mock.patch.object(cli, "_run_board_repair", side_effect=lambda ctx, extra: held.append(checks.read_lock(self.dir))):
            self.assertEqual(cli.cmd_daily(self.ctx), 0)
        self.assertEqual(held[0]["pid"], os.getpid())
        # someone else already holds the lock: the whole daily fetch (and with it the repair) is skipped
        (self.dir / checks.LOCK_NAME).write_text(json.dumps({"pid": os.getppid(), "ts": time.time(), "pending": False}))
        with mock.patch.object(cli, "_run_fetch", side_effect=AssertionError), \
             mock.patch.object(cli, "_run_board_repair", side_effect=AssertionError):
            self.assertEqual(cli.cmd_daily(self.ctx), 0)


class SilentDaysTests(WebChecksBase):
    def reads(self, cid, pairs):
        for d, n in pairs:
            self.db.record_fetch_run(cid, started_at=_ago(d), ok=True, job_count=n)

    def test_many_retries_in_one_day_count_once(self):
        self.reads("okco", [(20, 0)] + [(1.0 - i / 100, 0) for i in range(30)])  # 31 reads, 2 days
        self.assertEqual(checks.status(self.db)["need_link"], [])
        self.add_job("Software Engineer")
        self.reads("acme", [(30, 3), (16, 0), (15.9, 0), (15.8, 0), (15.7, 0), (15.6, 0)])  # one zero day, many reads
        self.assertEqual(checks.status(self.db)["need_link"], [])

    def test_never_shown_needs_five_days_over_two_weeks(self):
        self.reads("okco", [(14, 0), (10, 0), (6, 0), (3, 0), (1, 0)])  # 5 days, 13 days wide
        self.assertEqual(checks.status(self.db)["need_link"], [])
        self.reads("okco", [(16, 0)])
        self.assertEqual([i["reason"] for i in checks.status(self.db)["need_link"]], [checks.R_NEVER])

    def test_nothing_for_two_weeks_needs_three_zero_days_over_two_weeks(self):
        self.add_job("Software Engineer")
        self.reads("acme", [(40, 4), (16, 0), (8, 0), (1, 0)])
        self.assertEqual([i["reason"] for i in checks.status(self.db)["need_link"]], [checks.R_SILENT_BEFORE])
        self.reads("emera", [(40, 4), (16, 0), (1, 0)])  # only two zero days
        self.assertEqual([i["id"] for i in checks.status(self.db)["need_link"]], ["acme"])

    def test_a_non_zero_read_clears_it(self):
        self.add_job("Software Engineer")
        self.reads("acme", [(40, 4), (16, 0), (8, 0), (1, 0)])
        self.assertEqual(len(checks.status(self.db)["need_link"]), 1)
        self.reads("acme", [(0.001, 2)])
        self.assertEqual(checks.status(self.db)["need_link"], [])


class UrlSafetyTests(unittest.TestCase):
    def test_non_public_addresses_are_refused(self):
        for bad in ("http://127.0.0.1/x", "http://localhost/x", "https://localhost.localdomain/x", "http://10.0.0.5/jobs",
                    "http://192.168.1.1/", "http://169.254.169.254/latest/meta-data", "http://[::1]/x", "http://" + str(0x7F000001) + "/",
                    "http://0x7f.0.0.1/", "https://printer.local/x", "https://nas.home.arpa/x", "file:///etc/passwd",
                    "gopher://x.com", "https://user:pw" + chr(64) + "x.com/", "http://8.8.8.8/", "127.0.0.1", "localhost:8080/x"):
            self.assertIsNone(checks.clean_url(bad), bad)
        self.assertEqual(checks.clean_url("https://stripe.com/jobs"), "https://stripe.com/jobs")

    def test_a_name_that_resolves_to_a_private_address_is_refused(self):
        import socket
        priv = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("10.1.2.3", 443))]
        with mock.patch("job_applier.net.socket.getaddrinfo", return_value=priv):
            self.assertFalse(checks.resolves_public("https://sneaky.example.com/x"))
            ok, msg, sheet = checks.fix_link(Database(":memory:"), type("S", (), {})(), "a", "https://sneaky.example.com/x")
            self.assertFalse(ok)
        pub = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443))]
        with mock.patch("job_applier.net.socket.getaddrinfo", return_value=pub):
            self.assertTrue(checks.resolves_public("https://fine.example.com/x"))
        with mock.patch("job_applier.net.socket.getaddrinfo", side_effect=socket.gaierror):
            self.assertTrue(checks.resolves_public("https://dead.example.com/x"))  # dead domain is the fetch's business

    def test_the_browser_refuses_private_addresses(self):
        from job_applier.fetchers.base import FetchError
        from job_applier.fetchers import browser
        for url in ("http://127.0.0.1:8080/x", "http://169.254.169.254/", "file:///etc/hosts", "http://intranet.local/"):
            with self.assertRaises(FetchError):
                browser.render_with_playwright(url)
            with self.assertRaises(FetchError):
                browser.RenderService(workers=1).render(url)
        aborted = []
        route = type("Rt", (), {"request": type("Rq", (), {"resource_type": "document", "url": "http://10.0.0.1/x"})(),
                                "abort": lambda self: aborted.append(1), "continue_": lambda self: aborted.append(0)})()
        browser._block_noise(route)  # e.g. a redirect target
        self.assertEqual(aborted, [1])


class SheetEditTests(unittest.TestCase):
    def edit(self, raw: bytes, **kw):
        import tempfile
        from pathlib import Path
        with tempfile.TemporaryDirectory() as t:
            f = Path(t) / "Companies.csv"
            f.write_bytes(raw)
            ok = checks.update_sheet_link(f, "old-co", "https://new.example/c")
            return ok, f.read_bytes(), [b.read_bytes() for b in Path(t).glob("Companies.csv.bak-*")], raw

    def test_bom_and_crlf_are_kept(self):
        raw = b"\xef\xbb\xbfCompany,Careers URL,Notes\r\nOld Co,https://dead.example,keep\r\nOther,https://o.com,x\r\n"
        ok, new, baks, _ = self.edit(raw)
        self.assertTrue(ok)
        self.assertEqual(new, b"\xef\xbb\xbfCompany,Careers URL,Notes\r\nOld Co,https://new.example/c,keep\r\nOther,https://o.com,x\r\n")
        self.assertEqual(baks, [raw])

    def test_no_bom_lf_no_final_newline_and_quoting_are_kept(self):
        raw = b'"Company","Careers URL",Notes\n"Old Co","https://dead.example","a, ""b"""\nOther,https://o.com,x'
        ok, new, _, _ = self.edit(raw)
        self.assertTrue(ok)
        self.assertEqual(new, b'"Company","Careers URL",Notes\n"Old Co","https://new.example/c","a, ""b"""\nOther,https://o.com,x')

    def test_unquoted_stays_unquoted_and_multiline_fields_survive(self):
        raw = b'Company,Notes,Careers URL\r\n"Old Co","line1\r\nline2",https://dead.example\r\nOther,x,y\r\n'
        ok, new, _, _ = self.edit(raw)
        self.assertTrue(ok)
        self.assertEqual(new, b'Company,Notes,Careers URL\r\n"Old Co","line1\r\nline2",https://new.example/c\r\nOther,x,y\r\n')

    def test_xlsx_is_not_edited_and_the_endpoint_says_so(self):
        import tempfile
        from pathlib import Path
        with tempfile.TemporaryDirectory() as t:
            f = Path(t) / "Companies.xlsx"
            f.write_bytes(b"PK")
            self.assertFalse(checks.update_sheet_link(f, "old-co", "https://x.example/c"))
            self.assertEqual(f.read_bytes(), b"PK")


class XlsxNoteTests(WebChecksBase):
    def test_fix_link_says_to_update_the_sheet_when_it_cannot_be_edited(self):
        self._no_dns()
        self.settings.paths.companies_source = "data/Companies.xlsx"
        (self.data / "Companies.xlsx").write_bytes(b"PK")
        with mock.patch("job_applier.checks.subprocess.Popen"):
            st, j = self.api("/api/checks/fix-link", {"company_id": "kinaxis", "url": "kinaxis.com/careers"}, self.token, self.csrf)
        self.assertEqual((st, j["ok"], j["sheet"]), (200, True, False))
        self.assertIn("Saved in the app. Also update your company sheet, or the next import will undo this.", j["message"])
        self.amber()
        st, j = self.api("/api/checks/exit", {"company_id": "kinaxis", "action": "stop"}, self.token, self.csrf)
        self.assertIn("Also update your company sheet", j["message"])


class ProbeLimitTests(WebChecksBase):
    def test_at_most_two_probes_run_at_once_and_old_ones_are_pruned(self):
        import threading
        gate = threading.Event()
        self.app.prober = lambda db, settings, cid, u: (gate.wait(5), {"ok": True, "found": 1})[1]
        ids = []
        for _ in range(2):
            st, j = self.api("/api/checks/test-link", {"company_id": "kinaxis", "url": "https://new.example/c"}, self.token, self.csrf)
            self.assertEqual(st, 200)
            ids.append(j["id"])
        st, j = self.api("/api/checks/test-link", {"company_id": "kinaxis", "url": "https://new.example/c"}, self.token, self.csrf)
        self.assertEqual((st, j["ok"]), (429, False))
        self.assertIn("already being tested", j["message"])
        gate.set()
        for _ in range(100):
            if all(self.app.probes[i].get("state") == "done" for i in ids):
                break
            time.sleep(0.05)
        time.sleep(0.1)
        self.app.probes["old"] = {"state": "done", "ok": True, "found": 1, "at": time.time() - 2 * checks.PROBE_KEEP_SECONDS}
        self.app.prober = lambda db, settings, cid, u: {"ok": True, "found": 1}
        st, j = self.api("/api/checks/test-link", {"company_id": "kinaxis", "url": "https://new.example/c"}, self.token, self.csrf)
        self.assertEqual(st, 200)  # the slots were given back
        self.assertNotIn("old", self.app.probes)

    def test_private_address_is_refused_by_the_endpoint(self):
        st, j = self.api("/api/checks/test-link", {"company_id": "kinaxis", "url": "http://169.254.169.254/"}, self.token, self.csrf)
        self.assertEqual(st, 400)


class UncheckedAlertTests(unittest.TestCase):
    def test_only_when_notifications_are_already_on(self):
        from job_applier import notify
        db = Database(":memory:")
        self.addCleanup(db.close)
        db.upsert_company(Company(company_id="a", name="A"))
        sid = db.record_fetch_summary(started_at="2026-12-25T10:00:00+00:00", scope="all", active=1, attempted=1, ok=0, empty=0,
                                      failed=1, skipped_no_source=0, deferred=0, detail={})
        db.record_company_results(sid, [("a", "failed", "retry", "Site too slow", 0, "")])
        import tempfile
        from pathlib import Path
        from job_applier.config import Settings
        with tempfile.TemporaryDirectory() as t:
            s = Settings(root=Path(t))
            runner = mock.Mock()
            s.notify.enabled, s.notify.iphone, s.notify.quiet_hours = False, "reminders", ""
            self.assertIsNone(notify.unchecked_alert(s, db, runner=runner))
            s.notify.enabled, s.notify.iphone = True, "off"
            self.assertIsNone(notify.unchecked_alert(s, db, runner=runner))
            runner.assert_not_called()
            s.notify.iphone = "reminders"
            res = notify.unchecked_alert(s, db, runner=lambda *a, **k: type("P", (), {"returncode": 0, "stdout": "", "stderr": ""})())
            self.assertIsNotNone(res)


class NeedsBadgeAgreesTests(WebChecksBase):
    """The Needs-you number is one value: applications waiting on you + companies needing a new link (`link_n`). The
    sidebar, the phone tab's counts line, the Board block and the Needs-you page must all say the same number, also
    while a check is running and after a retry run (the owner once saw 62 where the lists held 12)."""

    def numbers(self):
        import re
        _, home = self.get("/")
        _, needs = self.get("/needs")
        side = int(re.search(r'href="/needs"[^>]*>.*?<span class="nl">Needs you</span><span class="badge ">(\d+)</span>', home, re.S).group(1))
        counts_line = int(re.search(r'id="counts">[^<]*?(\d+) need you', home).group(1))
        block = int(re.search(r'id="needsblock".*?class="hm-bignum">(\d+)</div>', home, re.S).group(1))  # Home's Needs-you tile
        page = int(re.search(r'<h1 class="ph">Needs you <small>(\d+):', needs).group(1))
        return side, counts_line, block, page

    def test_badge_equals_applications_plus_links_before_during_and_after_a_run(self):
        job = self.add_job()
        self.db.select_job(job.job_id)
        self.db.set_selection(job.job_id, "needs_you", "Sign in to Acme")
        self.amber()  # kinaxis needs a new link
        link_n = checks.status(self.db)["run_link_n"]
        self.assertEqual(link_n, 1)
        want = 1 + link_n
        self.assertEqual(self.numbers(), (want,) * 4)
        # during a running check
        self.assertTrue(checks.acquire_lock(self.data, "web", scope="all"))
        self.addCleanup(checks.release_lock, self.data)
        checks.Progress(self.data, "all").update(2, 5, 1, force=True)
        self.assertEqual(self.numbers(), (want,) * 4)
        checks.release_lock(self.data)
        # a retry run re-reads companies the full run listed; the newest result per company counts once
        self.seed_run([("kinaxis", "failed", "need_link", checks.R_GONE), ("emera", "ok", "", "")], scope="retry")
        self.assertEqual(checks.status(self.db)["run_link_n"], link_n)
        self.assertEqual(self.numbers(), (want,) * 4)

    def test_one_shared_counting_function(self):
        self.assertEqual(board.needs_counts([1, 2, 3], {"run_link_n": 2, "link_n": 40}), {"apps": 3, "companies": 2, "total": 5})
        self.assertEqual(board.needs_counts([], None)["total"], 0)


if __name__ == "__main__":
    unittest.main()
