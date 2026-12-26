"""Daily-check reliability: sleep-aware caps, the summary row written at start, two phases, launch breadcrumbs,
`daily --if-needed`, the finish alert, the slow-lane speed-ups and the Maybe-backlog enrich controls.
No network, no sleeping, fake clocks and fake fetchers."""

from __future__ import annotations

import contextlib
import io
import json
import tempfile
import threading
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from job_applier import checks, cli, netcheck, notify
from job_applier.config import IngestSettings, NotifySettings, Settings
from job_applier.db import Database
from job_applier.fetchers import hints as fhints
from job_applier.fetchers.browser import BrowserFallbackFetcher
from job_applier.models import AtsType, Company, Job, Stage
from job_applier.pipeline import ingest as I
from tests.test_pipeline import FakeFetcher, criteria, mkjob

NOW = datetime(2026, 12, 26, 12, 0, tzinfo=timezone.utc)


def st(**kw) -> IngestSettings:
    base = dict(close_after_missed_runs=1, canary_drop_ratio=0.0, workers=1, company_timeout_seconds=0, max_run_seconds=0,
                max_wall_seconds=0)
    base.update(kw)
    return IngestSettings(**base)


class Clock:
    def __init__(self):
        self.t = 0.0

    def __call__(self):
        return self.t


class Base(unittest.TestCase):
    def setUp(self):
        self.db = Database(":memory:")
        self.addCleanup(self.db.close)
        self.crit = criteria(title_include=["engineer"], locations_include=["canada"])

    def add(self, cid, ats=AtsType.GREENHOUSE, **kw):
        self.db.upsert_company(Company(company_id=cid, name=cid.title(), ats_type=ats, **kw))

    def add_workday(self, cid, host="acme.wd5.myworkdayjobs.com"):
        self.add(cid, AtsType.WORKDAY, ats_config={"host": host, "tenant": cid, "site": "s"})


class SleepTests(unittest.TestCase):
    def test_meter_sees_a_sleep_as_wall_minus_monotonic(self):
        wall, mono = Clock(), Clock()
        m = netcheck.SleepMeter(wall=wall, mono=mono)
        wall.t, mono.t = 20, 20
        self.assertEqual(m.poll(), 0)
        wall.t, mono.t = 20 + 3 * 3600, 40  # the Mac slept 3 h
        self.assertAlmostEqual(m.poll(), 3 * 3600 - 20 + 20 - 20, delta=30)
        self.assertGreater(m.total, 3 * 3600 - 60)
        wall.t, mono.t = wall.t + 20, mono.t + 20
        self.assertEqual(m.poll(), 0)

    def test_heartbeat_records_sleep_and_calls_back_once(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        wall, mono = Clock(), Clock()
        seen = []
        hb = checks.Heartbeat(Path(tmp.name), meter=netcheck.SleepMeter(wall=wall, mono=mono), on_sleep=seen.append)
        wall.t, mono.t = 3 * 3600 + 20, 20
        hb.beat()
        wall.t, mono.t = wall.t + 20, mono.t + 20
        hb.beat()
        self.assertEqual(len(seen), 1)
        self.assertAlmostEqual(hb.slept_seconds, 3 * 3600, delta=60)


class SummaryRowTests(Base):
    def run_ingest(self, fetchers, st_=None, **kw):
        with mock.patch.object(I, "get_fetcher", lambda ats: fetchers.get(ats)):
            return I.ingest_all(self.db, object(), self.crit, st_ or st(), now=NOW, **kw)

    def test_row_exists_as_running_during_the_fetch_and_is_done_after(self):
        self.add("a")
        seen = []

        class Peek(FakeFetcher):
            def fetch(inner, company, http, *, search_terms):
                seen.append(self.db.conn.execute("SELECT state, finished_at, trigger FROM fetch_run_summaries").fetchall())
                return [mkjob("Backend Engineer", cid="a")]

        self.run_ingest({AtsType.GREENHOUSE: Peek({})}, trigger="launchd")
        self.assertEqual([(r["state"], r["finished_at"], r["trigger"]) for r in seen[0]], [("running", "", "launchd")])
        row = self.db.last_fetch_summary()
        self.assertEqual((row["state"], row["scope"], row["trigger"]), ("done", "all", "launchd"))
        self.assertTrue(row["finished_at"])
        self.assertEqual(row["ok"], 1)

    def test_a_running_row_never_replaces_the_last_result_and_is_abandoned_next_start(self):
        self.add("a")
        self.run_ingest({AtsType.GREENHOUSE: FakeFetcher({"a": [[]]})})
        good = checks.status(self.db)["run_id"]
        dead = self.db.start_fetch_summary(started_at="2026-12-26T01:00:00+00:00", scope="all")
        self.assertEqual(checks.status(self.db)["run_id"], good)
        self.assertEqual(self.db.abandon_running_summaries(), 1)
        self.assertEqual(self.db.conn.execute("SELECT state FROM fetch_run_summaries WHERE id=?", (dead,)).fetchone()[0],
                         "abandoned")
        st_ = checks.status(self.db)  # a dead run is shown as stopped early, never silently replaced by the day before
        self.assertEqual((st_["run_id"], st_["interrupted"]), (dead, True))

    def test_the_wall_cap_defers_without_failing_or_closing_anything(self):
        for cid in ("a", "b", "c"):
            self.add(cid)
        self.db.upsert_seen_jobs([mkjob("Backend Engineer", cid="b")], now="2026-12-20T00:00:00+00:00")
        mono, wall = Clock(), Clock()

        class Slow(FakeFetcher):
            def fetch(inner, company, http, *, search_terms):
                wall.t += 7200  # each company "takes" two real hours (the Mac slept)
                return [mkjob("Backend Engineer", cid=company.company_id)]

        rep = self.run_ingest({AtsType.GREENHOUSE: Slow({})}, st(max_wall_seconds=3600), clock=mono, wall_clock=wall)
        self.assertTrue(rep.wall_capped)
        self.assertEqual(rep.attempted, 1)
        self.assertEqual(len(rep.deferred), 2)
        self.assertEqual(rep.companies_failed, [])
        self.assertEqual(rep.closed_jobs, 0)
        self.assertEqual(self.db.last_fetch_summary()["state"], "stopped")
        rows = {r["company_id"]: r["status"] for r in self.db.conn.execute("SELECT company_id, status FROM fetch_company_results")}
        self.assertEqual(sorted(rows.values()), ["not_checked", "not_checked", "ok"])

    def test_slept_seconds_are_written_to_the_row(self):
        self.add("a")
        wall, mono = Clock(), Clock()
        meter = netcheck.SleepMeter(wall=wall, mono=mono)
        woke = []

        class Sleepy(FakeFetcher):
            def fetch(inner, company, http, *, search_terms):
                wall.t += 3 * 3600  # wall moves, monotonic does not
                return []

        class Two(Sleepy):
            pass

        self.add("b")
        self.run_ingest({AtsType.GREENHOUSE: Two({})}, sleep_meter=meter, on_wake=woke.append)
        self.assertEqual(len(woke), 1)  # the next company's start saw the sleep
        self.assertGreater(self.db.last_fetch_summary()["slept_seconds"], 3 * 3600 - 60)


class PhaseTests(Base):
    def test_phase_one_is_stored_and_visible_before_phase_two_starts(self):
        self.add("fast")
        self.add_workday("slow")
        events = []

        class Fast(FakeFetcher):
            ats_type = AtsType.GREENHOUSE

            def fetch(inner, company, http, *, search_terms):
                events.append("fast-fetch")
                return [mkjob("Backend Engineer", cid="fast")]

        class Slow(FakeFetcher):
            ats_type = AtsType.WORKDAY

            def fetch(inner, company, http, *, search_terms):
                events.append(("slow-fetch", [s.job.company_id for s in self.db.list_jobs()],
                               self.db.conn.execute("SELECT scope, state FROM fetch_run_summaries ORDER BY id").fetchall()))
                return []

        phases = []
        hook_rows = []
        fetchers = {AtsType.GREENHOUSE: Fast({}), AtsType.WORKDAY: Slow({})}
        with mock.patch.object(I, "get_fetcher", lambda ats: fetchers.get(ats)):
            rep = I.ingest_all(self.db, object(), self.crit, st(), now=NOW, phased=True, on_phase=phases.append,
                               on_phase1=lambda r: (events.append("hook"), hook_rows.append(r.new_jobs)))
        self.assertEqual(events[0], "fast-fetch")
        self.assertEqual(events[1], "hook")
        slow = events[2]
        self.assertEqual(slow[1], ["fast"])  # phase 1 roles are in the database when phase 2 starts
        self.assertIn(("phase1", "done"), [tuple(r) for r in slow[2]])
        self.assertEqual(hook_rows, [1])
        self.assertEqual(phases, [1, 2])
        self.assertEqual(rep.attempted, 2)  # every company, both phases
        # the full run keeps scope 'all'; the phase row never counts as the last full check
        self.assertEqual(checks.status(self.db)["scope"], "all")
        self.assertEqual(self.db.last_fetch_summary(scope="all")["phase"], 2)

    def test_unphased_runs_still_put_api_boards_first(self):
        self.add_workday("w")
        self.add("g")
        order = []

        class Rec(FakeFetcher):
            def fetch(inner, company, http, *, search_terms):
                order.append(company.company_id)
                return []

        fetchers = {AtsType.GREENHOUSE: Rec({}), AtsType.WORKDAY: Rec({})}
        fetchers[AtsType.WORKDAY].ats_type = AtsType.WORKDAY
        with mock.patch.object(I, "get_fetcher", lambda ats: fetchers.get(ats)):
            I.ingest_all(self.db, object(), self.crit, st(), now=NOW)
        self.assertEqual(order, ["g", "w"])


class SpeedUpTests(Base):
    def test_a_workday_tenant_that_timed_out_gets_a_short_budget_and_a_success_restores_it(self):
        self.add_workday("t")
        c = self.db.get_company("t")
        self.db.record_fetch_run("t", started_at="x", ok=False, error="timed out after 300s")
        h = I.build_hints(self.db, [c], st(), NOW)["t"]
        self.assertEqual((h.first_budget, h.first_retries), (60.0, 1))
        self.db.record_fetch_run("t", started_at="y", ok=True, job_count=3)
        self.assertNotIn("t", I.build_hints(self.db, [c], st(), NOW))

    def test_the_fetch_runs_with_the_hints_on_its_own_thread(self):
        self.add_workday("t")
        self.db.record_fetch_run("t", started_at="x", ok=False, error="timed out after 300s")
        got = []

        class Rec(FakeFetcher):
            ats_type = AtsType.WORKDAY

            def fetch(inner, company, http, *, search_terms):
                got.append(fhints.current().first_budget)
                return []

        with mock.patch.object(I, "get_fetcher", lambda ats: Rec({})):
            I.ingest_all(self.db, object(), self.crit, st(company_timeout_seconds=300), now=NOW)
        self.assertEqual(got, [60.0])
        self.assertEqual(fhints.current().first_budget, 0)  # nothing leaks

    def test_browser_slow_site_and_the_weekly_full_render_of_empty_sites(self):
        self.add("slow", AtsType.NONE, careers_url="https://x.invalid/c")
        self.add("empty", AtsType.NONE, careers_url="https://y.invalid/c")
        cs = [self.db.get_company("slow"), self.db.get_company("empty")]
        self.db.record_fetch_run("slow", started_at="x", ok=False, error="browser could not open: Timeout 30000ms")
        for _ in range(6):
            self.db.record_fetch_run("empty", started_at="x", ok=True, job_count=0, error="empty-fetch")
        fetcher = BrowserFallbackFetcher(renderer=lambda u: None)
        with mock.patch.object(I, "get_fetcher", lambda ats: fetcher):
            hints = I.build_hints(self.db, cs, st(), NOW)
            self.assertEqual((hints["slow"].quick, hints["slow"].browser_timeout_ms), (True, 20000))
            self.assertNotIn("empty", hints)  # no full render on record yet: it gets a full one first
            self.db.set_meta(I._full_render_key("empty"), NOW.date().isoformat())
            self.assertTrue(I.build_hints(self.db, cs, st(), NOW)["empty"].quick)
            later = NOW + timedelta(days=8)  # a week on: the full render is due again
            self.assertNotIn("empty", I.build_hints(self.db, cs, st(), later))
            self.assertNotIn("empty", I.build_hints(self.db, cs, st(fast_empty_sites=False), NOW))

    def test_a_site_that_has_shown_jobs_is_never_fast(self):
        self.add("s", AtsType.NONE, careers_url="https://x.invalid/c")
        self.db.upsert_seen_jobs([mkjob("Engineer", cid="s")], now="2026-12-01T00:00:00+00:00")
        for _ in range(8):
            self.db.record_fetch_run("s", started_at="x", ok=True, job_count=0, error="empty-fetch")
        self.db.set_meta(I._full_render_key("s"), NOW.date().isoformat())
        with mock.patch.object(I, "get_fetcher", lambda ats: BrowserFallbackFetcher(renderer=lambda u: None)):
            self.assertEqual(I.build_hints(self.db, [self.db.get_company("s")], st(), NOW), {})

    def test_cluster_gate_limits_each_cluster_and_the_total(self):
        gates = I._ClusterGates(1, 2)
        live = {"wd5": 0, "wd1": 0, "all": 0}
        peak = {"wd5": 0, "wd1": 0, "all": 0}
        lock = threading.Lock()

        def work(company):
            cl = I.workday_cluster(company)
            with gates.enter(company):
                with lock:
                    for k in (cl, "all"):
                        live[k] += 1
                        peak[k] = max(peak[k], live[k])
                time.sleep(0.02)
                with lock:
                    for k in (cl, "all"):
                        live[k] -= 1

        cs = [Company(company_id=f"c{i}", name="x", ats_type=AtsType.WORKDAY,
                      ats_config={"host": f"t{i}.{'wd5' if i % 3 else 'wd1'}.myworkdayjobs.com"}) for i in range(9)]
        ts = [threading.Thread(target=work, args=(c,)) for c in cs]
        [t.start() for t in ts]
        [t.join() for t in ts]
        self.assertEqual(peak["wd5"], 1)
        self.assertEqual(peak["wd1"], 1)
        self.assertLessEqual(peak["all"], 2)

    def test_cluster_gate_is_off_by_default(self):
        self.assertEqual(IngestSettings().workday_cluster_concurrency, 0)
        self.assertEqual(IngestSettings().workday_concurrency, 2)
        self.assertFalse(IngestSettings().workday_stop_at_known)


class WorkdayEarlyStopTests(unittest.TestCase):
    def test_a_page_of_known_postings_stops_paging_and_marks_the_list_partial(self):
        from job_applier.fetchers import workday

        def page(n):
            return {"jobPostings": [{"externalPath": f"/job/p{n}-{i}", "title": "t"} for i in range(20)]}

        calls = []

        def fake_page(ctx, url, facets, term, p, **kw):
            calls.append(p)
            return page(p)

        known = frozenset(f"/job/p1-{i}" for i in range(20))
        with mock.patch.object(workday, "_page", fake_page):
            with fhints.use(fhints.Hints(stop_at_known=True, known_ids=known)):
                out, partial = workday._paged(object(), "u", {"f": ["1"]}, "", label="x", first=None)
            self.assertEqual((len(out), partial), (40, True))
            calls.clear()
            out, partial = workday._paged(object(), "u", {"f": ["1"]}, "", label="x", first=None, max_pages=3)
            self.assertEqual((len(out), partial, calls), (60, True, [0, 1, 2]))  # hints off: the normal behaviour


class DailyCommandTests(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self.addCleanup(self._td.cleanup)
        self.dir = Path(self._td.name)
        (self.dir / "data").mkdir()
        self.db = Database(self.dir / "data" / "jobs.db")
        self.addCleanup(self.db.close)
        self.settings = Settings(root=self.dir, ingest=IngestSettings(wait_for_network_minutes=0))
        self.args = SimpleNamespace(score_limit=None, company=None, force=False, if_needed=False)
        self.ctx = SimpleNamespace(db=self.db, settings=self.settings, args=self.args, network_probe=lambda h: True,
                                   sleep=lambda s: None)

    def finished_run(self, when: datetime, state="done", scope="all"):
        rid = self.db.start_fetch_summary(started_at=when.isoformat(), scope=scope)
        self.db.finish_fetch_summary(rid, state=state)
        self.db.conn.execute("UPDATE fetch_run_summaries SET finished_at = ? WHERE id = ?", (when.isoformat(), rid))
        self.db.conn.commit()

    def test_ran_today_only_counts_a_normal_full_run_finished_today(self):
        now = datetime.now(timezone.utc)
        self.assertFalse(checks.ran_today(self.db, now))
        self.finished_run(now, state="stopped")
        self.finished_run(now, scope="phase1")
        self.finished_run(now - timedelta(days=1))
        self.assertFalse(checks.ran_today(self.db, now))
        self.finished_run(now)
        self.assertTrue(checks.ran_today(self.db, now))

    def test_if_needed_skips_when_a_run_finished_today_and_leaves_a_breadcrumb(self):
        self.finished_run(datetime.now(timezone.utc))
        self.args.if_needed = True
        out = io.StringIO()
        with mock.patch.object(cli, "_run_fetch", side_effect=AssertionError("must not fetch")), contextlib.redirect_stdout(out):
            self.assertEqual(cli.cmd_daily(self.ctx), 0)
        self.assertEqual([r["outcome"] for r in self.db.recent_daily_runs()], ["skipped: already ran today"])
        self.assertIn("=== daily start", out.getvalue())

    def test_if_needed_runs_when_nothing_finished_today_and_marks_the_breadcrumb_ran(self):
        self.args.if_needed = True
        report = SimpleNamespace(summary_lines=lambda: [], canary_warnings=[], outage_aborted=False)
        patches = [mock.patch.object(cli, n) for n in ("_run_liveness", "_run_daily_score", "_run_sync", "_run_digest",
                                                       "_run_dashboard", "_notify_iphone", "_notify_unchecked",
                                                       "_run_board_repair", "_notify_finished")]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        cli._run_liveness.return_value = SimpleNamespace(summary_lines=lambda: [])
        cli._notify_finished.return_value = True
        with mock.patch.object(cli, "_run_fetch", return_value=report), contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(cli.cmd_daily(self.ctx), 0)
        self.assertEqual([r["outcome"] for r in self.db.recent_daily_runs()], ["ran"])
        self.assertTrue(self.ctx.phased)
        self.assertFalse(cli._run_dashboard.call_args.kwargs["notify"])  # the finish alert already notified locally

    def test_every_other_outcome_leaves_a_breadcrumb(self):
        self.ctx.network_probe = lambda h: False
        with mock.patch.object(cli, "_run_dashboard"), contextlib.redirect_stdout(io.StringIO()):
            cli.cmd_daily(self.ctx)
        self.assertEqual(self.db.recent_daily_runs()[0]["outcome"], "skipped: offline")
        (self.dir / "data" / checks.LOCK_NAME).write_text(json.dumps({"pid": __import__("os").getppid(), "ts": time.time(),
                                                                        "pending": False}))
        with contextlib.redirect_stdout(io.StringIO()):
            cli.cmd_daily(self.ctx)
        self.assertEqual(self.db.recent_daily_runs()[0]["outcome"], "skipped: already running")

    def test_a_crash_is_recorded_and_still_raises(self):
        with mock.patch.object(cli, "_run_fetch", side_effect=RuntimeError("boom")), \
             contextlib.redirect_stdout(io.StringIO()):
            with self.assertRaises(RuntimeError):
                cli.cmd_daily(self.ctx)
        self.assertEqual(self.db.recent_daily_runs()[0]["outcome"], "failed: RuntimeError")

    def test_stamped_stdout_prefixes_every_line(self):
        buf = io.StringIO()
        w = cli._Stamped(buf)
        w.write("one\ntwo")
        w.write(" more\n")
        lines = buf.getvalue().splitlines()
        self.assertEqual(len(lines), 2)
        self.assertTrue(all(l.startswith("[") and "] " in l for l in lines))
        self.assertTrue(lines[1].endswith("two more"))

    def test_plist_example_has_three_slots_and_if_needed_and_no_wake_forcing(self):
        text = (Path(__file__).resolve().parent.parent / "scripts" / "com.local.job-applier.daily.plist.example.xml").read_text()
        self.assertIn("--if-needed", text)
        for hm in ((8, 30), (12, 30), (18, 30)):
            self.assertIn(f"<key>Hour</key><integer>{hm[0]}</integer><key>Minute</key><integer>{hm[1]}</integer>", text)
        self.assertNotIn("<string>caffeinate</string>", text)
        self.assertNotIn("pmset", text.split("-->", 1)[1])

    def test_web_started_checks_keep_caffeinate(self):
        with mock.patch.object(checks.shutil, "which", return_value="/usr/bin/caffeinate"):
            self.assertEqual(checks.build_command("daily", python="py")[:2], ["caffeinate", "-i"])


class FinishAlertTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        (self.tmp / "data").mkdir()
        self.settings = Settings(root=self.tmp, notify=NotifySettings(enabled=True, iphone="reminders", quiet_hours=""))
        self.report = SimpleNamespace(new_jobs=38, companies_failed=[("secretco", "boom")] * 5, deferred=["x"], stopped_ids=[],
                                      summary_id=7, stopped=False, outage_aborted=False)
        self.calls = []

    def runner(self, cmd, **kw):
        self.calls.append(cmd)
        return SimpleNamespace(returncode=0, stderr="")

    def test_sends_local_and_phone_once_with_no_company_names(self):
        res = notify.check_finished_alert(self.settings, None, self.report, runner=self.runner, now=NOW)
        self.assertTrue(res.ok)
        self.assertEqual(len(self.calls), 2)  # local notification + reminder
        text = " ".join(" ".join(c) for c in self.calls)
        self.assertIn("38 new roles, 6 sites not read", text)
        self.assertNotIn("secretco", text)
        self.assertNotIn("http", text)
        self.assertIsNone(notify.check_finished_alert(self.settings, None, self.report, runner=self.runner, now=NOW))
        self.assertEqual(len(self.calls), 2)  # once per run

    def test_silent_when_off_in_quiet_hours_or_stopped(self):
        self.settings.notify.enabled = False
        self.assertIsNone(notify.check_finished_alert(self.settings, None, self.report, runner=self.runner, now=NOW))
        self.settings.notify.enabled = True
        self.settings.notify.quiet_hours = "00:00-23:59"
        self.assertIsNone(notify.check_finished_alert(self.settings, None, self.report, runner=self.runner, now=NOW))
        self.settings.notify.quiet_hours = ""
        self.report.stopped = True
        self.assertIsNone(notify.check_finished_alert(self.settings, None, self.report, runner=self.runner, now=NOW))
        self.assertEqual(self.calls, [])

    def test_phone_only_when_iphone_is_on(self):
        self.settings.notify.iphone = "off"
        notify.check_finished_alert(self.settings, None, self.report, runner=self.runner, now=NOW)
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(self.calls[0][0], "osascript")


class EnrichControlTests(Base):
    def provisional(self, cid, n, source="workday"):
        job = Job(job_id=f"{cid}:{source}:{n}", company_id=cid, source=source, source_job_id=f"/job/{n}", title="Engineer",
                  location="", url=f"https://x.invalid/{cid}/{n}")
        self.db.upsert_seen_jobs([job], now="2026-12-20T00:00:00+00:00")
        self.db.set_stage(job.job_id, Stage.PROVISIONAL, filter_reason="location unconfirmed: no usable location on the posting")
        return job

    def run_enrich(self, fetcher, **kw):
        with mock.patch.object(I, "get_fetcher", lambda ats: fetcher), mock.patch.object(I, "_sleep", lambda s: None):
            return I.enrich_missing(self.db, object(), now=NOW, **kw)

    def fetcher(self, error=None):
        calls = []

        class F:
            ats_type = AtsType.WORKDAY

            def enrich(inner, job, company, http):
                calls.append(job.job_id)
                if error:
                    raise error
                return Job(**{**job.__dict__, "description_text": "long enough text " * 5})

        f = F()
        f.calls = calls
        return f

    def test_a_tenant_failing_on_the_network_is_skipped_and_no_attempt_is_recorded(self):
        self.add_workday("acme")
        self.add_workday("ok")
        jobs = [self.provisional("acme", i) for i in range(6)]
        f = self.fetcher(OSError("DNS lookup failed for acme.invalid"))
        rep = I.EnrichReport()
        self.run_enrich(f, report=rep)
        self.assertEqual(len(f.calls), 3)  # the breaker opened after three failures in a row
        self.assertEqual(rep.tenants_skipped, ["acme"])
        self.assertEqual(rep.reasons["dns"], 6)
        for j in jobs:
            self.assertIsNone(self.db.enrich_attempt_info(j.job_id))

    def test_budget_stops_cleanly_and_counts_the_rest(self):
        self.add_workday("acme")
        for i in range(5):
            self.provisional("acme", i)
        mono = Clock()
        f = self.fetcher()
        orig = f.enrich

        def tick(job, company, http):
            mono.t += 600
            return orig(job, company, http)

        f.enrich = tick
        rep = I.EnrichReport()
        got, missing = self.run_enrich(f, report=rep, budget_seconds=900, clock=mono)
        self.assertTrue(rep.out_of_time)
        self.assertEqual(got + missing, 5)
        self.assertEqual(rep.reasons["budget"], missing)

    def test_gave_up_roles_are_left_alone_but_stay_in_the_database(self):
        self.add_workday("acme")
        a, b = self.provisional("acme", 1), self.provisional("acme", 2)
        old = (NOW - timedelta(days=30)).isoformat()
        for _ in range(4):
            self.db.record_enrich_attempt(a.job_id, old)
        self.assertEqual(I.gave_up_ids(self.db, 4), {a.job_id})
        f = self.fetcher()
        rep = I.EnrichReport()
        self.run_enrich(f, report=rep, giveup_attempts=4)
        self.assertEqual(f.calls, [b.job_id])
        self.assertEqual(rep.gave_up, 1)
        self.assertEqual(self.db.get_job(a.job_id).stage, Stage.PROVISIONAL)
        self.assertEqual(I.gave_up_reason(4), "Couldn't confirm in 4 tries")

    def test_workday_reads_are_capped_per_pass(self):
        self.add_workday("acme")
        for i in range(5):
            self.provisional("acme", i)
        f = self.fetcher()
        rep = I.EnrichReport()
        self.run_enrich(f, report=rep, workday_limit=2)
        self.assertEqual(len(f.calls), 2)
        self.assertEqual(rep.reasons["over_cap"], 3)

    def test_dynamic_cap_math(self):
        self.assertEqual(I.dynamic_browser_cap(60, 100), 60)
        self.assertEqual(I.dynamic_browser_cap(60, 200), 110)
        self.assertEqual(I.dynamic_browser_cap(60, 1000), 180)
        self.assertEqual(I.dynamic_browser_cap(0, 1000), 0)

    def test_rank_key_orders_after_the_stage_rank(self):
        self.add_workday("acme")
        a, b = self.provisional("acme", 1), self.provisional("acme", 2)
        f = self.fetcher()
        self.run_enrich(f, rank_fn=lambda s: 1 if s.job.job_id == b.job_id else 0)
        self.assertEqual(f.calls, [b.job_id, a.job_id])

    def test_cmd_enrich_runs_within_the_budget_setting(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        settings = Settings(root=Path(tmp.name), ingest=IngestSettings(enrich_budget_minutes=7))
        ctx = SimpleNamespace(db=self.db, settings=settings, args=SimpleNamespace(budget_minutes=None), http=lambda: object(),
                              criteria=lambda: self.crit, network_probe=lambda h: True)
        with mock.patch.object(I, "enrich_missing", return_value=(0, 0)) as em, contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(cli.cmd_enrich(ctx), 0)
        self.assertEqual(em.call_args.kwargs["budget_seconds"], 420)
        ctx.args.budget_minutes = 2
        with mock.patch.object(I, "enrich_missing", return_value=(0, 0)) as em, contextlib.redirect_stdout(io.StringIO()):
            cli.cmd_enrich(ctx)
        self.assertEqual(em.call_args.kwargs["budget_seconds"], 120)


class LivenessRepairBudgetTests(Base):
    def test_liveness_stops_at_its_budget_in_real_time_too(self):
        from job_applier.pipeline.liveness import verify_live

        for cid in ("a", "b"):
            self.add(cid, ats_config={"token": "tok"})
            job = mkjob("Backend Engineer", cid=cid, sid="123")
            self.db.upsert_seen_jobs([job], now="2026-12-20T00:00:00+00:00")
            self.db.set_stage(job.job_id, Stage.PASSED_FILTER)
        wall = Clock()
        wall.t = 0

        class Http:
            def get(inner, url, **kw):
                wall.t += 4000  # the Mac slept during the first request
                return SimpleNamespace(status=200)

        rep = verify_live(self.db, Http(), max_seconds=3600, wall_clock=wall)
        self.assertTrue(rep.out_of_time)
        self.assertEqual(rep.closed, [])


class ConcurrentWriterTests(Base):
    def test_a_locked_database_is_retried_not_recorded_as_a_company_failure(self):
        import sqlite3

        self.add("a")
        real = I._apply_fetched
        n = {"calls": 0}

        def flaky(*a, **kw):
            n["calls"] += 1
            if n["calls"] < 3:
                raise sqlite3.OperationalError("database is locked")
            return real(*a, **kw)

        with mock.patch.object(I, "get_fetcher", lambda ats: FakeFetcher({"a": [[mkjob("Backend Engineer", cid="a")]]})), \
             mock.patch.object(I, "_apply_fetched", flaky), mock.patch.object(I, "_sleep", lambda s: None):
            rep = I.ingest_all(self.db, object(), self.crit, st(), now=NOW)
        self.assertEqual(rep.companies_failed, [])
        self.assertEqual(rep.companies_ok, 1)

    def test_cli_retry_helper_retries_only_lock_errors(self):
        import sqlite3

        tries = []

        def fn():
            tries.append(1)
            if len(tries) < 3:
                raise sqlite3.OperationalError("database is locked")
            return "done"

        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(cli.retry_locked(fn, sleep=lambda s: None), "done")
        with self.assertRaises(sqlite3.OperationalError):
            cli.retry_locked(lambda: (_ for _ in ()).throw(sqlite3.OperationalError("no such table")), sleep=lambda s: None)


class RescueHookTests(Base):
    def test_refilter_detail_leaves_rescued_roles_alone(self):
        self.add("a")
        job = mkjob("Quality Analyst", cid="a")
        self.db.upsert_seen_jobs([job], now="2026-12-20T00:00:00+00:00")
        self.db.set_stage(job.job_id, Stage.PASSED_FILTER, filter_reason="forced: rescued by you (was TITLE_NOT_INCLUDED)")
        self.db.add_rescue(job.job_id, code="TITLE_NOT_INCLUDED", title=job.title)
        res = I.refilter_detail(self.db, self.crit, now=NOW)
        self.assertEqual(self.db.get_job(job.job_id).stage, Stage.PASSED_FILTER)
        self.assertEqual(res.passed, 1)
        other = mkjob("Quality Analyst", cid="a", sid="2")
        self.db.upsert_seen_jobs([other], now="2026-12-20T00:00:00+00:00")
        self.db.set_stage(other.job_id, Stage.PASSED_FILTER)
        I.refilter_detail(self.db, self.crit, now=NOW)
        self.assertEqual(self.db.get_job(other.job_id).stage, Stage.FILTERED_OUT)  # not rescued: judged as usual


class RunningRowsDoNotLeakTests(Base):
    """A 'running' or 'abandoned' summary row must never stand in for a finished run."""

    def finished(self, hours_ago=30, scope="all", deferred=0):
        t = (datetime.now(timezone.utc) - timedelta(hours=hours_ago)).replace(microsecond=0).isoformat()
        rid = self.db.start_fetch_summary(started_at=t, scope=scope, active=3)
        self.db.finish_fetch_summary(rid, attempted=3, ok=2, failed=1, deferred=deferred,
                                     detail={"failed": [["a", "HTTP 500"]], "deferred": []})
        self.db.conn.execute("UPDATE fetch_run_summaries SET finished_at = ? WHERE id = ?", (t, rid))
        self.db.conn.commit()
        return rid

    def test_last_full_run_and_no_check_today_ignore_running_and_abandoned(self):
        from job_applier.web import board

        good = self.finished()
        running = self.db.start_fetch_summary(started_at=datetime.now(timezone.utc).isoformat(), scope="all")
        self.assertEqual(board.last_full_run(self.db)["attempted"], 3)
        self.assertTrue(board.no_check_today(self.db, datetime.now(timezone.utc) + timedelta(hours=2)))  # 'running' is not a check
        self.db.abandon_running_summaries()
        self.assertEqual(board.last_full_run(self.db)["attempted"], 3)
        self.assertTrue(board.no_check_today(self.db, datetime.now(timezone.utc) + timedelta(hours=2)))
        self.assertGreater(running, good)

    def test_dashboard_summary_ignores_running_and_flags_an_abandoned_run(self):
        from job_applier import dashboard

        self.add("a")
        good = self.finished()
        run = self.db.start_fetch_summary(started_at=datetime.now(timezone.utc).isoformat(), scope="all", active=3)
        self.assertEqual(dashboard._last_summary(self.db)["id"], good)  # a mid-run rebuild keeps the previous run
        self.assertFalse(dashboard._interrupted(self.db, dashboard._last_summary(self.db)))
        self.db.abandon_running_summaries()
        self.assertEqual(dashboard._last_summary(self.db)["id"], good)
        self.assertTrue(dashboard._interrupted(self.db, dashboard._last_summary(self.db)))
        d = dashboard.collect(self.db, now=datetime.now(timezone.utc))
        self.assertTrue(d["interrupted"])
        self.assertIn("stopped early and didn", dashboard.render({**d, "pace": None}))
        self.assertGreater(run, good)

    def test_mid_run_batch_is_the_previous_runs_not_the_current_partial_one(self):
        from job_applier import dashboard

        self.add("a")
        self.add("b")
        old = (datetime.now(timezone.utc) - timedelta(days=1)).replace(microsecond=0).isoformat()
        self.db.record_fetch_run("a", started_at=old, ok=True, job_count=1)
        self.db.start_fetch_summary(started_at=datetime.now(timezone.utc).replace(microsecond=0).isoformat(), scope="all")
        self.db.record_fetch_run("b", started_at=datetime.now(timezone.utc).replace(microsecond=0).isoformat(), ok=True, job_count=2)
        rows, _s, _f = dashboard._last_batch(self.db)
        self.assertEqual([r["company_id"] for r in rows], ["a"])

    def test_status_shows_an_abandoned_run_as_stopped_early_not_as_yesterday(self):
        for cid in ("a", "b", "c"):
            self.add(cid)
        self.finished(hours_ago=30)
        run = self.db.start_fetch_summary(started_at=datetime.now(timezone.utc).isoformat(), scope="all", active=3)
        self.db.record_company_results(run, [("a", "ok", "", "", 1.0, "")])  # phase 1 wrote what it had read
        self.db.abandon_running_summaries()
        s = checks.status(self.db)
        self.assertTrue(s["interrupted"])
        self.assertEqual(s["state"], "red")
        self.assertEqual(s["note"], checks.R_INTERRUPTED)
        self.assertEqual(sorted(i["id"] for i in s["not_checked"]), ["b", "c"])
        self.assertEqual(sorted(checks.unreached_ids(self.db)), ["b", "c"])

    def test_phase_one_writes_per_company_results_so_a_killed_run_leaves_them(self):
        self.add("fast")
        self.add_workday("slow")
        seen = []

        class Slow(FakeFetcher):
            ats_type = AtsType.WORKDAY

            def fetch(inner, company, http, *, search_terms):
                run = self.db.conn.execute("SELECT id FROM fetch_run_summaries WHERE scope='all'").fetchone()[0]
                seen.append([r["company_id"] for r in self.db.conn.execute(
                    "SELECT company_id FROM fetch_company_results WHERE run_id = ?", (run,))])
                return []

        class Fast(FakeFetcher):
            def fetch(inner, company, http, *, search_terms):
                return []

        fetchers = {AtsType.GREENHOUSE: Fast({}), AtsType.WORKDAY: Slow({})}
        with mock.patch.object(I, "get_fetcher", lambda ats: fetchers.get(ats)):
            I.ingest_all(self.db, object(), self.crit, st(), now=NOW, phased=True)
        self.assertEqual(seen, [["fast"]])


class IfNeededRetryTests(Base):
    def setUp(self):
        super().setUp()
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        (Path(self.tmp.name) / "data").mkdir()
        self.settings = Settings(root=Path(self.tmp.name), ingest=IngestSettings(wait_for_network_minutes=0))
        self.args = SimpleNamespace(score_limit=None, company=None, force=False, if_needed=True)
        self.ctx = SimpleNamespace(db=self.db, settings=self.settings, args=self.args, network_probe=lambda h: True)

    def cut_run(self):
        for cid in ("a", "b"):
            self.add(cid)
        now = datetime.now(timezone.utc).replace(microsecond=0).isoformat()
        rid = self.db.start_fetch_summary(started_at=now, scope="all", active=2)
        self.db.finish_fetch_summary(rid, attempted=1, ok=1, deferred=1, detail={"deferred": ["b"]})
        self.db.record_company_results(rid, [("a", "ok", "", "", 1.0, ""), ("b", "not_checked", "retry", checks.R_TIME, 0.0, "")])
        return rid

    def test_a_run_with_deferred_companies_is_not_complete_and_retries_only_those(self):
        self.cut_run()
        self.assertFalse(checks.ran_today(self.db))
        self.assertEqual(checks.resume_ids(self.db), ["b"])
        report = SimpleNamespace(summary_lines=lambda: [], canary_warnings=[], outage_aborted=False)
        seen = {}

        def fake_fetch(ctx):
            seen["ids"] = cli._fetch_ids(ctx)
            return report

        patches = [mock.patch.object(cli, n) for n in ("_run_liveness", "_run_daily_score", "_run_sync", "_run_digest",
                                                       "_run_dashboard", "_notify_iphone", "_notify_unchecked",
                                                       "_run_board_repair", "_notify_finished")]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        cli._run_liveness.return_value = SimpleNamespace(summary_lines=lambda: [])
        with mock.patch.object(cli, "_run_fetch", fake_fetch), contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(cli.cmd_daily(self.ctx), 0)
        self.assertEqual(seen["ids"], ["b"])  # only the unchecked one
        # once b has been read, the day counts as complete
        rid = self.db.start_fetch_summary(started_at=datetime.now(timezone.utc).isoformat(), scope="subset")
        self.db.record_company_results(rid, [("b", "ok", "", "", 1.0, "")])
        self.assertTrue(checks.ran_today(self.db))
        self.assertEqual(checks.resume_ids(self.db), [])

    def test_a_dead_run_is_closed_when_the_slot_starts_and_not_counted_as_ran_today(self):
        self.add("a")
        self.db.start_fetch_summary(started_at=datetime.now(timezone.utc).isoformat(), scope="all", active=1)
        self.assertTrue(cli._nothing_needed(self.ctx, checks) is False)
        row = self.db.conn.execute("SELECT state FROM fetch_run_summaries").fetchone()
        self.assertEqual(row["state"], "abandoned")
        self.assertFalse(checks.ran_today(self.db))
        self.assertEqual(checks.resume_ids(self.db), ["a"])

    def test_the_owner_stopping_a_run_is_not_resumed_automatically(self):
        self.add("a")
        rid = self.db.start_fetch_summary(started_at=datetime.now(timezone.utc).isoformat(), scope="all")
        self.db.finish_fetch_summary(rid, state="stopped", detail={"stopped": True})
        self.db.record_company_results(rid, [("a", "not_checked", "retry", checks.R_STOPPED, 0.0, "")])
        self.assertFalse(checks.ran_today(self.db))
        self.assertEqual(checks.resume_ids(self.db), [])


class LaunchdLabelTests(unittest.TestCase):
    def test_only_the_exact_daily_label_counts_as_launchd(self):
        with mock.patch.dict("os.environ", {"XPC_SERVICE_NAME": "com.local.job-applier.daily"}):
            self.assertTrue(cli._launched_by_launchd())
        for other in ("com.local.job-applier.web", "com.local.job-applier.daily.extra", "my-job-applier-thing", "0", ""):
            with mock.patch.dict("os.environ", {"XPC_SERVICE_NAME": other}):
                self.assertFalse(cli._launched_by_launchd(), other)


class RelocateRescueTests(Base):
    def test_a_rescued_role_is_not_moved_back_by_a_relocate_rejudge(self):
        from job_applier.pipeline import relocate

        crit = criteria(title_include=["engineer"], locations_include=["canada"])
        self.add("a")
        job = mkjob("Quality Analyst", cid="a", location="")
        self.db.upsert_seen_jobs([job], now="2026-12-20T00:00:00+00:00")
        self.db.set_stage(job.job_id, Stage.PASSED_FILTER, filter_reason="forced: rescued by you (was TITLE_NOT_INCLUDED)")
        self.db.add_rescue(job.job_id, code="TITLE_NOT_INCLUDED", title=job.title)
        relocate._apply(self.db, crit, self.db.get_job(job.job_id), "Toronto, Canada", NOW, relocate.RelocateReport())
        self.assertEqual(self.db.get_job(job.job_id).stage, Stage.PASSED_FILTER)
        # a rescued role in a place outside the list is still rejected on location
        other = mkjob("Quality Analyst", cid="a", sid="2", location="")
        self.db.upsert_seen_jobs([other], now="2026-12-20T00:00:00+00:00")
        self.db.set_stage(other.job_id, Stage.PASSED_FILTER)
        self.db.add_rescue(other.job_id, code="TITLE_NOT_INCLUDED", title=other.title)
        relocate._apply(self.db, crit, self.db.get_job(other.job_id), "Paris, France", NOW, relocate.RelocateReport())
        self.assertEqual(self.db.get_job(other.job_id).stage, Stage.FILTERED_OUT)


class EarlyCareerTitleTests(unittest.TestCase):
    def test_titles(self):
        from job_applier.pipeline.rank import early_career_title as e

        for t in ("Associate Software Engineer", "Software Engineer I", "Software Engineer 1", "Junior Developer",
                  "New Grad Engineer 2027", "Software Engineering Intern"):
            self.assertTrue(e(t), t)
        for t in ("Associate Director, Engineering", "Associate Vice President, Technology", "Senior Associate, Platform",
                  "Software Engineer II", "Software Engineer 2", "Software Engineer III", "Engineer", "Principal Associate Counsel"):
            self.assertFalse(e(t), t)


if __name__ == "__main__":
    unittest.main()
