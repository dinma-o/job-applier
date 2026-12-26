"""Network-outage guard: an offline run must never look like a company problem. Fake data, no network, no sleeping."""

from __future__ import annotations

import contextlib
import io
import json
import os
import stat
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from job_applier import checks, cli, dashboard, netcheck
from job_applier.boards import overrides, repair
from job_applier.config import BoardsSettings, IngestSettings, Settings
from job_applier.db import Database
from job_applier.discovery import validate
from job_applier.fetchers.base import FetchError, FetchResult
from job_applier.models import AtsType, Company, LinkStatus
from job_applier.net import HttpError
from job_applier.pipeline import ingest as I
from tests.test_pipeline import FakeFetcher, criteria, mkjob

NOW = datetime(2026, 12, 22, 12, 0, tzinfo=timezone.utc)
DNS = "DNS lookup failed for boards.example: [Errno 8] nodename nor servname provided, or not known"


def st(**kw) -> IngestSettings:
    base = dict(close_after_missed_runs=1, canary_drop_ratio=0.0, workers=1, company_timeout_seconds=0, max_run_seconds=0)
    base.update(kw)
    return IngestSettings(**base)


class ClassifyTests(unittest.TestCase):
    def test_outage_messages(self):
        for text in (DNS, "browser could not open https://acme.example/: Page.goto: net::ERR_INTERNET_DISCONNECTED at x",
                     "net::ERR_NAME_NOT_RESOLVED", "OSError: [Errno 51] Network is unreachable",
                     "The Internet connection appears to be offline."):
            self.assertTrue(netcheck.is_outage_error(text), text)
        for text in ("HTTP 500 for https://x", "HTTP 404", "suspect-zero: returned 0 jobs", "", None,
                     "connection refused by host"):
            self.assertFalse(netcheck.is_outage_error(text), text)

    def test_connection_refused_is_only_a_bulk_signal(self):
        self.assertTrue(netcheck.is_connection_error("connect: Connection refused"))
        self.assertFalse(netcheck.is_connection_error("HTTP 503"))


class WaitTests(unittest.TestCase):
    def test_online_immediately_never_sleeps(self):
        slept = []
        self.assertTrue(netcheck.wait_for_network(20, probe=lambda h: True, sleep=slept.append, say=lambda m: None))
        self.assertEqual(slept, [])

    def test_one_good_host_is_enough_and_probe_errors_count_as_down(self):
        def probe(host):
            if host == netcheck.PROBE_HOSTS[0]:
                raise RuntimeError("boom")
            return host == netcheck.PROBE_HOSTS[2]
        self.assertTrue(netcheck.check_connectivity(probe))
        self.assertFalse(netcheck.check_connectivity(lambda h: False))

    def test_retries_every_minute_until_back(self):
        state = {"round": -1}
        slept = []

        def probe(host):
            if host == netcheck.PROBE_HOSTS[0]:
                state["round"] += 1
            return list(answers_list)[state["round"]] if state["round"] < len(answers_list) else True

        answers_list = [False, False, False, True]
        self.assertTrue(netcheck.wait_for_network(20, probe=probe, sleep=slept.append, say=lambda m: None))
        self.assertEqual(slept, [60.0, 60.0, 60.0])

    def test_gives_up_after_the_wait(self):
        slept = []
        self.assertFalse(netcheck.wait_for_network(20, probe=lambda h: False, sleep=slept.append, say=lambda m: None))
        self.assertEqual(len(slept), 20)
        slept.clear()
        self.assertFalse(netcheck.wait_for_network(0, probe=lambda h: False, sleep=slept.append, say=lambda m: None))
        self.assertEqual(slept, [])

    def test_run_status_roundtrip_is_private(self):
        with tempfile.TemporaryDirectory() as d:
            netcheck.write_run_status(d, "skipped", netcheck.SKIPPED_NOTE)
            self.assertEqual(netcheck.read_run_status(d)["state"], "skipped")
            self.assertEqual(stat.S_IMODE(os.stat(Path(d) / netcheck.STATUS_FILE).st_mode), 0o600)
            self.assertEqual(netcheck.read_run_status(Path(d) / "missing"), {})


class IngestOutageTests(unittest.TestCase):
    def setUp(self):
        self.db = Database(":memory:")
        self.addCleanup(self.db.close)

    def add(self, cid, **kw):
        self.db.upsert_company(Company(company_id=cid, name=cid.title(), ats_type=AtsType.GREENHOUSE, **kw))

    def run_ingest(self, fetcher, settings=None):
        with mock.patch.object(I, "get_fetcher", lambda ats: fetcher):
            return I.ingest_all(self.db, object(), criteria(), settings or st(), now=NOW)

    def test_dns_failures_are_not_failures_and_change_nothing(self):
        j = mkjob("Backend Engineer", cid="a")
        self.add("a", link_status=LinkStatus.OK)
        self.db.upsert_seen_jobs([j], now=NOW.isoformat())
        for cid in ("b", "c", "d"):
            self.add(cid, link_status=LinkStatus.OK)
        fetcher = FakeFetcher({c: [FetchError(DNS)] for c in "abcd"})
        rep = self.run_ingest(fetcher)
        self.assertEqual(rep.companies_failed, [])
        self.assertEqual(sorted(rep.outage_companies), list("abcd"))
        self.assertTrue(rep.outage_aborted)
        self.assertEqual(self.db.conn.execute("SELECT COUNT(*) FROM fetch_runs").fetchone()[0], 0)  # no failed/empty streak input
        self.assertEqual(self.db.get_job(j.job_id).is_open, True)
        self.assertEqual(self.db.conn.execute("SELECT missed_runs FROM jobs").fetchone()[0], 0)
        self.assertEqual(self.db.get_company("a").link_status, LinkStatus.OK)
        self.assertEqual(self.db.last_fetch_summary(scope="all"), None)  # nothing real happened: never a "last full check"
        aborted = self.db.last_fetch_summary()
        self.assertEqual((aborted["scope"], aborted["attempted"]), ("aborted", 0))
        rows = self.db.conn.execute("SELECT status, kind FROM fetch_company_results WHERE run_id = ?", (aborted["id"],)).fetchall()
        self.assertEqual(sorted(tuple(r) for r in rows), [("not_checked", "retry")] * 4)  # every company is named
        self.assertTrue(any("NETWORK OUTAGE" in x for x in rep.summary_lines()))

    def test_run_is_aborted_when_most_of_the_first_attempts_fail_on_the_network(self):
        for i in range(10):
            self.add(f"c{i:02d}")
        fetcher = FakeFetcher({f"c{i:02d}": [FetchError(DNS)] for i in range(10)})
        rep = self.run_ingest(fetcher, st(outage_sample=4, outage_ratio=0.5))
        self.assertEqual(len(fetcher.fetch_calls), 4)  # the other six were never tried
        self.assertTrue(rep.outage_aborted)
        self.assertEqual(len(rep.outage_skipped), 6)
        self.assertEqual(rep.companies_failed, [])

    def test_a_lone_dns_failure_among_good_fetches_is_a_dead_domain_not_an_outage(self):
        for i in range(10):
            self.add(f"c{i:02d}")
        scripts = {f"c{i:02d}": [[]] for i in range(10)}
        scripts["c03"] = [FetchError(DNS)]
        rep = self.run_ingest(FakeFetcher(scripts), st(outage_sample=10))
        self.assertFalse(rep.outage_aborted)
        self.assertEqual(rep.outage_companies, [])
        self.assertEqual(rep.companies_ok, 9)
        self.assertEqual([c for c, _ in rep.companies_failed], ["c03"])
        self.assertFalse(netcheck.is_outage_error(rep.companies_failed[0][1]))  # not mistaken for an outage later

    def test_browser_offline_error_is_dropped_even_when_alone(self):
        for i in range(5):
            self.add(f"c{i}")
        scripts = {f"c{i}": [[]] for i in range(5)}
        scripts["c1"] = [FetchError("browser could not open x: net::ERR_INTERNET_DISCONNECTED")]
        rep = self.run_ingest(FakeFetcher(scripts), st(outage_sample=5))
        self.assertEqual(rep.outage_companies, ["c1"])
        self.assertEqual(rep.companies_failed, [])

    def test_ordinary_failures_still_count(self):
        self.add("a"), self.add("b")
        rep = self.run_ingest(FakeFetcher({"a": [FetchError("HTTP 500")], "b": [[]]}))
        self.assertEqual([c for c, _ in rep.companies_failed], ["a"])
        self.assertFalse(rep.outage_aborted)

    def test_threaded_run_also_aborts_and_records_nothing(self):
        for i in range(12):
            self.add(f"c{i:02d}")
        fetcher = FakeFetcher({f"c{i:02d}": [FetchError(DNS)] for i in range(12)})
        rep = self.run_ingest(fetcher, st(workers=3, outage_sample=4))
        self.assertTrue(rep.outage_aborted)
        self.assertEqual(rep.companies_failed, [])
        self.assertEqual(self.db.conn.execute("SELECT COUNT(*) FROM fetch_runs").fetchone()[0], 0)

    def test_browser_offline_error_is_an_outage(self):
        self.add("a"), self.add("b"), self.add("c")
        err = FetchError("browser could not open https://acme.example/: Page.goto: net::ERR_INTERNET_DISCONNECTED at https://acme.example/")
        rep = self.run_ingest(FakeFetcher({c: [err] for c in "abc"}))
        self.assertEqual(rep.companies_failed, [])
        self.assertEqual(len(rep.outage_companies), 3)


class RealOutageOnlyTests(unittest.TestCase):
    """A109: only a burst of hard connection failures that an independent probe confirms stops a run."""

    def setUp(self):
        self.db = Database(":memory:")
        self.addCleanup(self.db.close)

    def add_many(self, n):
        for i in range(n):
            self.db.upsert_company(Company(company_id=f"c{i:02d}", name=f"C{i}", ats_type=AtsType.GREENHOUSE))

    def run_ingest(self, scripts, settings, probe, sleep=None):
        with mock.patch.object(I, "get_fetcher", lambda ats: FakeFetcher(scripts)):
            return I.ingest_all(self.db, object(), criteria(), settings, now=NOW, net_probe=probe,
                                net_sleep=sleep or (lambda s: None))

    def test_partial_reads_and_ordinary_failures_never_abort(self):
        self.add_many(60)
        scripts = {f"c{i:02d}": [[]] for i in range(60)}
        for i in range(26):
            scripts[f"c{i:02d}"] = [FetchResult([], partial=True)]
        for i, err in zip(range(26, 31), ["HTTP 404 for https://x", "HTTP 404 for https://y", "timed out after 300s",
                                          "timed out after 150s", "timed out after 300s"]):
            scripts[f"c{i:02d}"] = [FetchError(err)]
        rep = self.run_ingest(scripts, st(outage_sample=10, wait_for_network_minutes=20), lambda h: False)  # even a dead probe
        self.assertFalse(rep.outage_aborted)
        self.assertEqual(rep.outage_skipped + rep.outage_companies, [])
        self.assertEqual(len(rep.companies_failed), 5)
        self.assertEqual(len(rep.partial_companies), 26)
        self.assertEqual(rep.attempted, 60)

    def test_connection_resets_and_timeouts_do_not_count_as_an_outage(self):
        self.add_many(20)
        scripts = {f"c{i:02d}": [FetchError("net::ERR_CONNECTION_TIMED_OUT at https://x")] for i in range(20)}
        rep = self.run_ingest(scripts, st(outage_sample=4), lambda h: False)
        self.assertFalse(rep.outage_aborted)
        self.assertEqual(len(rep.companies_failed), 20)

    def test_a_burst_of_refusals_is_not_an_outage_when_the_probe_says_the_internet_is_up(self):
        self.add_many(12)
        scripts = {f"c{i:02d}": [FetchError("connect: Connection refused")] for i in range(12)}
        rep = self.run_ingest(scripts, st(outage_sample=4), lambda h: True)
        self.assertFalse(rep.outage_aborted)
        self.assertEqual(len(rep.companies_failed), 12)

    def test_dns_wide_failure_confirmed_by_the_probe_aborts_and_records_nothing(self):
        self.add_many(12)
        scripts = {f"c{i:02d}": [FetchError(DNS)] for i in range(12)}
        rep = self.run_ingest(scripts, st(outage_sample=4), lambda h: False)
        self.assertTrue(rep.outage_aborted)
        self.assertEqual(rep.companies_failed, [])
        self.assertEqual(len(rep.outage_companies) + len(rep.outage_skipped), 12)
        self.assertEqual(self.db.conn.execute("SELECT COUNT(*) FROM fetch_runs").fetchone()[0], 0)

    def test_dns_burst_with_a_working_probe_is_dead_domains_not_an_outage(self):
        self.add_many(8)
        scripts = {f"c{i:02d}": [FetchError(DNS)] for i in range(8)}
        rep = self.run_ingest(scripts, st(outage_sample=4), lambda h: True)
        self.assertFalse(rep.outage_aborted)
        self.assertEqual(len(rep.companies_failed), 8)

    def test_resumes_the_same_run_when_the_network_returns(self):
        self.add_many(10)
        scripts = {f"c{i:02d}": [[]] for i in range(10)}
        for i in range(4):
            scripts[f"c{i:02d}"] = [FetchError(DNS), []]
        net = {"up": False}
        slept = []

        def sleep(sec):
            slept.append(sec)
            net["up"] = True

        rep = self.run_ingest(scripts, st(outage_sample=4, wait_for_network_minutes=20), lambda h: net["up"], sleep)
        self.assertEqual(slept, [45.0])  # probed every 45 s
        self.assertFalse(rep.outage_aborted)
        self.assertEqual(rep.outage_resumed, 1)
        self.assertEqual(rep.companies_ok, 10)
        self.assertEqual((rep.companies_failed, rep.outage_skipped, rep.outage_companies), ([], [], []))
        row = self.db.last_fetch_summary()
        self.assertEqual((row["state"], row["scope"]), ("done", "all"))
        rows = self.db.conn.execute("SELECT status FROM fetch_company_results WHERE run_id = ?", (row["id"],)).fetchall()
        self.assertEqual(len(rows), 10)
        self.assertNotIn("not_checked", {r["status"] for r in rows})

    def test_gives_up_after_the_cap_and_lists_the_rest_as_not_checked(self):
        self.add_many(10)
        scripts = {f"c{i:02d}": [FetchError(DNS)] for i in range(10)}
        slept = []
        rep = self.run_ingest(scripts, st(outage_sample=4, wait_for_network_minutes=20), lambda h: False, slept.append)
        self.assertEqual(len(slept), 26)  # 20 min at one probe per 45 s
        self.assertTrue(rep.outage_aborted and rep.outage_gave_up)
        self.assertEqual(rep.companies_failed, [])
        row = self.db.last_fetch_summary()
        self.assertEqual(row["state"], "stopped")
        stt = checks.status(self.db)
        self.assertTrue(stt["stopped"] and stt["outage"])
        self.assertEqual(len(stt["not_checked"]), 10)
        self.assertEqual(sorted(checks.unreached_ids(self.db)), sorted(f"c{i:02d}" for i in range(10)))
        self.assertEqual(self.db.conn.execute("SELECT COUNT(*) FROM fetch_runs").fetchone()[0], 0)


class LegacyRowsTests(unittest.TestCase):
    """Rows recorded by the 12-21 offline run (before this guard) must not count as failures or streaks."""

    def setUp(self):
        self.db = Database(":memory:")
        self.addCleanup(self.db.close)
        self.db.upsert_company(Company(company_id="acme", name="Acme"))

    def rec(self, ok, n=0, error=""):
        self.db.record_fetch_run("acme", started_at=NOW.isoformat(), ok=ok, job_count=n, error=error)

    def test_streaks_ignore_outage_rows(self):
        self.rec(True, 0, "empty"), self.rec(True, 0, "empty"), self.rec(False, 0, DNS), self.rec(True, 0, "empty")
        self.assertEqual(self.db.empty_fetch_streak("acme"), 3)  # the offline row neither extends nor breaks it

    def test_failures_and_outcomes_and_schedule_ignore_outage_rows(self):
        self.rec(True, 5)
        self.rec(False, 0, DNS)
        self.assertEqual(self.db.recent_fetch_failures("2000-01-01"), [])
        self.assertEqual(self.db.recent_fetch_outcomes("acme", 3), [(True, 5)])
        self.assertEqual(self.db.recent_outage_failures("2000-01-01"), 1)
        self.rec(False, 0, "HTTP 500")
        self.assertEqual(len(self.db.recent_fetch_failures("2000-01-01")), 1)


class BoardRepairOutageTests(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self.addCleanup(self._td.cleanup)
        self.dir = Path(self._td.name)
        self.db = Database(self.dir / "jobs.db")
        self.addCleanup(self.db.close)
        self.settings = Settings(root=self.dir, boards=BoardsSettings(enabled=True))
        self.store = overrides.OverrideStore(self.dir / overrides.FILE_NAME)

    def company(self, cid, runs, status="confirmed", jobs_age_days=None, override=False):
        self.db.upsert_company(Company(company_id=cid, name=cid.title(), careers_url=f"https://{cid}.example/careers"))
        for ok, n, err, when in runs:
            self.db.record_fetch_run(cid, started_at=when.isoformat(), ok=ok, job_count=n, error=err)
        if jobs_age_days is not None:
            j = mkjob(cid=cid)
            self.db.upsert_seen_jobs([j], now=(NOW - timedelta(days=jobs_age_days)).isoformat())
        if override:
            self.store.set_override(cid, {"ats_type": "greenhouse", "ats_config": {"token": cid}, "found_at": NOW.isoformat()})
        self.store.set_status(cid, {"status": status, "last_job_count": 0})
        self.store.save()

    def test_refresh_leaves_status_alone_when_latest_failure_is_an_outage(self):
        self.company("acme", [(True, 4, "", NOW - timedelta(days=1)), (False, 0, DNS, NOW)], status="confirmed")
        self.company("beta", [(True, 4, "", NOW - timedelta(days=1)), (False, 0, "HTTP 500", NOW)], status="confirmed")
        cands = repair.refresh_statuses(self.db, self.store, self.settings, NOW)
        self.assertEqual(self.store.get_status("acme")["status"], "confirmed")
        self.assertEqual([c.company.company_id for c in cands], ["beta"])  # a real failure is still a candidate
        self.assertEqual(self.store.get_status("beta")["status"], "unresolved")

    def test_repair_skips_manual_only(self):
        (self.dir / "data").mkdir()
        (self.dir / "data" / "manual_only.csv").write_text("company,status\nAcme,x\n")
        self.company("acme", [(False, 0, "HTTP 500", NOW)])
        self.assertEqual(repair.refresh_statuses(self.db, self.store, self.settings, NOW), [])

    def test_guard_counts_dns_errors_and_repair_records_nothing_for_them(self):
        class Http:
            def get(self, url, **kw):
                raise HttpError(DNS)

        self.company("acme", [(False, 0, "HTTP 500", NOW)], status="unresolved")
        rep = repair.run(self.db, self.settings, http=Http(), search=None, store=self.store, now=lambda: NOW)
        self.assertEqual(rep.failed, [])
        self.assertEqual(rep.outage_hits, 1)
        self.assertNotIn("acme", self.store.data["attempts"])

    def test_reset_outage_restores_previous_states(self):
        old = NOW - timedelta(days=30)
        self.company("recent", [(True, 3, "", NOW - timedelta(days=2)), (False, 0, DNS, NOW)], status="unresolved", jobs_age_days=2)
        self.company("override", [(False, 0, DNS, NOW)], status="unresolved", override=True)
        self.company("oldgood", [(True, 3, "", old), (False, 0, DNS, NOW)], status="unresolved", jobs_age_days=30)
        self.company("never", [(False, 0, "browser could not open x: net::ERR_INTERNET_DISCONNECTED", NOW)], status="unresolved")
        self.company("real", [(False, 0, "HTTP 500", NOW)], status="unresolved")
        self.company("fine", [(True, 3, "", NOW)], status="confirmed")
        self.store.record_attempt("recent", ok=False, reason="slug guesses failed", at=NOW.isoformat())
        before = json.dumps(self.store.data, sort_keys=True)
        dry = repair.reset_outage(self.db, self.store, now=NOW, dry_run=True)
        self.assertEqual(json.dumps(self.store.data, sort_keys=True), before)  # a dry run writes nothing
        self.assertEqual((dry.reverted, dry.left_alone), (4, 1))
        res = repair.reset_outage(self.db, self.store, now=NOW)
        self.assertEqual((res.checked, res.reverted, res.left_alone), (5, 4, 1))
        self.assertEqual((res.to_confirmed, res.to_repaired, res.cleared), (2, 1, 1))
        s = lambda c: self.store.get_status(c).get("status")  # noqa: E731
        self.assertEqual([s("recent"), s("override"), s("oldgood"), s("never"), s("real"), s("fine")],
                         ["confirmed", "repaired", "confirmed", None, "unresolved", "confirmed"])
        self.assertNotIn("recent", self.store.data["attempts"])  # the offline-time attempt is forgotten
        self.assertEqual(overrides.OverrideStore(self.dir / overrides.FILE_NAME).get_status("recent")["status"], "confirmed")

    def test_cli_reset_outage_backs_up_first(self):
        self.company("acme", [(True, 3, "", NOW - timedelta(days=1)), (False, 0, DNS, NOW)], status="unresolved", jobs_age_days=1)
        ctx = SimpleNamespace(db=self.db, settings=self.settings, criteria=lambda: None,
                              args=SimpleNamespace(boards_cmd="reset-outage", dry_run=False))
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(cli.cmd_boards(ctx), 0)
        baks = list(self.dir.glob("board_overrides.json.bak-outage-*"))
        self.assertEqual(len(baks), 1)
        self.assertEqual(json.loads(baks[0].read_text())["status"]["acme"]["status"], "unresolved")  # the backup is the old state
        self.assertEqual(overrides.OverrideStore(self.dir / overrides.FILE_NAME).get_status("acme")["status"], "confirmed")
        self.assertEqual(stat.S_IMODE(os.stat(baks[0]).st_mode), 0o600)
        self.assertIn("1 reverted", out.getvalue())


class ValidateOfflineTests(unittest.TestCase):
    def test_dns_failure_leaves_link_status_and_last_checked_alone(self):
        db = Database(":memory:")
        self.addCleanup(db.close)
        c = Company(company_id="acme", name="Acme", careers_url="https://acme.example/jobs", link_status=LinkStatus.OK, last_checked="2026-12-01")
        db.upsert_company(c)

        class Http:
            def get(self, url, **kw):
                raise HttpError(DNS)

        self.assertIs(validate.validate_company(c, Http(), None, is_offline=lambda: True), c)
        rep = validate.validate_all(db, Http(), None, is_offline=lambda: True)
        self.assertEqual((rep.checked, rep.offline), (0, 1))
        self.assertEqual(db.get_company("acme").link_status, LinkStatus.OK)
        self.assertEqual(db.get_company("acme").last_checked, "2026-12-01")

    def test_validate_stops_after_five_offline_in_a_row(self):
        db = Database(":memory:")
        self.addCleanup(db.close)
        for i in range(9):
            db.upsert_company(Company(company_id=f"c{i}", name=f"C{i}", careers_url="https://x.example"))

        class Http:
            n = 0

            def get(self, url, **kw):
                Http.n += 1
                raise HttpError(DNS)

        rep = validate.validate_all(db, Http(), None, is_offline=lambda: True)
        self.assertEqual(rep.offline, 5)
        self.assertEqual(Http.n, 5)


    def test_a_dead_domain_is_still_stale_when_the_network_is_up(self):
        c = Company(company_id="acme", name="Acme", careers_url="https://acme.example/jobs", link_status=LinkStatus.OK)

        class Http:
            def get(self, url, **kw):
                raise HttpError(DNS)

        out = validate.validate_company(c, Http(), SimpleNamespace(search=lambda q, limit=5: []), is_offline=lambda: False)
        self.assertEqual(out.link_status, LinkStatus.STALE)


class DailyCommandTests(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self.addCleanup(self._td.cleanup)
        self.dir = Path(self._td.name)
        (self.dir / "data").mkdir()
        self.db = Database(self.dir / "data" / "jobs.db")
        self.addCleanup(self.db.close)
        self.settings = Settings(root=self.dir, ingest=IngestSettings(wait_for_network_minutes=2))
        self.slept = []
        self.ctx = SimpleNamespace(db=self.db, settings=self.settings, args=SimpleNamespace(score_limit=None, company=None, force=False),
                                   network_probe=lambda h: False, sleep=self.slept.append)

    def test_daily_offline_skips_everything_and_says_so(self):
        out = io.StringIO()
        with mock.patch.object(cli, "_run_fetch", side_effect=AssertionError("must not fetch")), \
             mock.patch.object(cli, "_run_dashboard") as dash, mock.patch.object(cli, "_notify_iphone") as notify, \
             mock.patch.object(cli, "_run_board_repair", side_effect=AssertionError), contextlib.redirect_stdout(out):
            self.assertEqual(cli.cmd_daily(self.ctx), 0)
        self.assertEqual(len(self.slept), 2)  # waited: a check every 60 s for the 2 minutes
        self.assertIn("Last run skipped: no internet connection", out.getvalue())
        dash.assert_called_once()
        self.assertFalse(dash.call_args.kwargs.get("notify"))  # no notification spam
        notify.assert_not_called()
        self.assertEqual(netcheck.read_run_status(self.dir / "data")["state"], "skipped")

    def test_daily_proceeds_when_the_network_returns(self):
        self.ctx.network_probe = lambda h: True
        report = SimpleNamespace(summary_lines=lambda: [], canary_warnings=[], outage_aborted=False)
        with mock.patch.object(cli, "_run_fetch", return_value=report) as fetch, \
             mock.patch.object(cli, "_run_board_repair"), mock.patch.object(cli, "_run_liveness", return_value=SimpleNamespace(summary_lines=lambda: [])), \
             mock.patch.object(cli, "_run_score", return_value=SimpleNamespace(stopped_reason="")), mock.patch.object(cli, "_print_score_report"), \
             mock.patch.object(cli, "_run_sync"), mock.patch.object(cli, "_run_digest"), mock.patch.object(cli, "_run_dashboard"), \
             mock.patch.object(cli, "_notify_iphone"), contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(cli.cmd_daily(self.ctx), 0)
        fetch.assert_called_once()
        self.assertEqual(netcheck.read_run_status(self.dir / "data")["state"], "ok")

    def test_daily_aborted_by_outage_skips_repair_and_liveness(self):
        self.ctx.network_probe = lambda h: True
        report = SimpleNamespace(summary_lines=lambda: [], canary_warnings=[], outage_aborted=True)
        with mock.patch.object(cli, "_run_fetch", return_value=report), \
             mock.patch.object(cli, "_run_board_repair", side_effect=AssertionError("no repair")), \
             mock.patch.object(cli, "_run_liveness", side_effect=AssertionError("no liveness")), \
             mock.patch.object(cli, "_run_dashboard") as dash, mock.patch.object(cli, "_notify_iphone") as notify, \
             contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(cli.cmd_daily(self.ctx), 0)
        self.assertFalse(dash.call_args.kwargs.get("notify"))
        notify.assert_not_called()
        self.assertEqual(netcheck.read_run_status(self.dir / "data")["state"], "aborted")

    def test_fetch_command_offline_returns_1_without_fetching(self):
        with mock.patch.object(cli, "_run_fetch", side_effect=AssertionError), contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(cli.cmd_fetch(self.ctx), 1)

    def test_dashboard_shows_the_note_until_a_later_fetch(self):
        netcheck.write_run_status(self.dir / "data", "skipped", netcheck.SKIPPED_NOTE, at=NOW.isoformat())
        html, d = dashboard.build_dashboard_html(self.db, now=NOW)
        self.assertIn("Last run skipped: no internet connection", html)
        self.db.upsert_company(Company(company_id="acme", name="Acme"))
        later = (NOW + timedelta(hours=1)).isoformat()
        self.db.record_fetch_run("acme", started_at=later, ok=True, job_count=1)
        html, d = dashboard.build_dashboard_html(self.db, now=NOW + timedelta(hours=2))
        self.assertNotIn("Last run skipped", html)

    def test_dashboard_coverage_does_not_count_legacy_outage_failures(self):
        for cid in ("a", "b", "c"):
            self.db.upsert_company(Company(company_id=cid, name=cid.upper()))
        self.db.record_fetch_summary(started_at=NOW.isoformat(), scope="all", active=3, attempted=3, ok=0, empty=0, failed=3,
                                     skipped_no_source=0, deferred=0,
                                     detail={"failed": [["a", DNS], ["b", "browser could not open x: net::ERR_INTERNET_DISCONNECTED"], ["c", "HTTP 500"]]})
        d = dashboard.collect(self.db, now=NOW)
        self.assertEqual([n for n, _ in d["summary"]["failed"]], ["C"])
        self.assertEqual(d["summary"]["outage"], 2)
        self.assertEqual(d["summary"]["attempted"], 1)
        html = dashboard.render({**d, "pace": None})
        self.assertIn("Not checked: no internet connection", html)


if __name__ == "__main__":
    unittest.main()
