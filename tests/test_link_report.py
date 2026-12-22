"""Three-outcome link check (works / loads_no_jobs / dead / blocked) from stored data only. Fake data, no network."""

from __future__ import annotations

import contextlib
import csv
import io
import os
import socket
import stat
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from job_applier import cli
from job_applier.config import Settings
from job_applier.db import Database
from job_applier.discovery import validate as V
from job_applier.models import AtsType, Company, LinkStatus

DNS = "DNS lookup failed for boards.example: [Errno 8] nodename nor servname provided"


class Base(unittest.TestCase):
    def setUp(self):
        self.db = Database(":memory:")
        self.addCleanup(self.db.close)
        self.n = 0

    def add(self, cid, runs=(), status=LinkStatus.OK, url="https://acme.example/careers", **kw):
        self.db.upsert_company(Company(company_id=cid, name=cid.title(), careers_url=url, link_status=status, **kw))
        for ok, jobs, err in runs:
            self.n += 1
            self.db.record_fetch_run(cid, started_at=f"2026-12-{10 + self.n:02d}T10:00:00+00:00", ok=ok, job_count=jobs, error=err)

    def verdict(self, cid):
        return V.link_verdict(self.db, self.db.get_company(cid))


class VerdictTests(Base):
    def test_works_when_last_good_fetch_had_jobs(self):
        self.add("acme", [(True, 7, "")])
        v = self.verdict("acme")
        self.assertEqual((v["verdict"], v["jobs_last_fetch"]), ("works", "7"))
        self.assertTrue(v["last_ok_fetch"].startswith("2026-12-"))

    def test_works_even_if_the_latest_run_failed_but_it_is_noted(self):
        self.add("acme", [(True, 7, ""), (False, 0, "HTTP 500 for https://x")])
        v = self.verdict("acme")
        self.assertEqual(v["verdict"], "works")
        self.assertIn("latest fetch failed", v["notes"])

    def test_offline_runs_are_ignored_everywhere(self):
        self.add("acme", [(True, 7, ""), (False, 0, DNS), (False, 0, DNS)])
        v = self.verdict("acme")
        self.assertEqual(v["verdict"], "works")
        self.assertNotIn("latest fetch failed", v["notes"])
        self.assertIn("2 offline run(s) ignored", v["notes"])
        # a company seen ONLY while offline is not called dead
        self.add("beta", [(False, 0, DNS)], status=LinkStatus.UNCHECKED)
        self.assertEqual(self.verdict("beta")["verdict"], "unknown")

    def test_loads_no_jobs(self):
        self.add("acme", [(True, 0, "empty"), (True, 0, "empty")])
        self.assertEqual(self.verdict("acme")["verdict"], "loads_no_jobs")
        self.add("beta", [], status=LinkStatus.REDIRECTED)  # page loaded at validation, never fetched
        self.assertEqual(self.verdict("beta")["verdict"], "loads_no_jobs")
        self.add("gamma", [(True, 5, ""), (False, 0, "suspect-zero: returned 0 jobs (last good run: 5)")])
        self.assertEqual(self.verdict("gamma")["verdict"], "works")

    def test_dead(self):
        self.add("stale", [], status=LinkStatus.STALE)
        self.add("nourl", [], status=LinkStatus.UNCHECKED, url="")
        self.add("gone", [(False, 0, "greenhouse acme: HTTP 404 for https://boards-api.example/x")])
        self.add("cantopen", [(True, 0, "empty"), (False, 0, "browser could not open https://x: Page.goto: Timeout 30000ms exceeded.")])
        for cid in ("stale", "nourl", "gone", "cantopen"):
            self.assertEqual(self.verdict(cid)["verdict"], "dead", cid)

    def test_blocked(self):
        self.add("forbidden", [(False, 0, "HTTP 403 for https://careers.example")])
        self.add("limited", [(False, 0, "rate limited (HTTP 429)")])
        self.add("review", [], status=LinkStatus.NEEDS_REVIEW)
        for cid in ("forbidden", "limited", "review"):
            self.assertEqual(self.verdict(cid)["verdict"], "blocked", cid)

    def test_browser_launch_failure_is_not_a_dead_link(self):
        self.add("acme", [(True, 0, "empty"), (False, 0, "browser error: BrowserType.launch: Timeout 180000ms exceeded.\nCall log: x")])
        v = self.verdict("acme")
        self.assertEqual(v["verdict"], "loads_no_jobs")
        self.assertNotIn("\n", v["notes"])

    def test_unknown_when_nothing_is_stored(self):
        self.add("acme", [], status=LinkStatus.UNCHECKED)
        self.assertEqual(self.verdict("acme")["verdict"], "unknown")


class ReportTests(Base):
    def test_rows_cover_active_companies_only_and_skip_manual_only(self):
        self.add("acme", [(True, 3, "")])
        self.add("off", [(True, 3, "")], active=False)
        self.add("mailonly", [], status=LinkStatus.STALE)
        rows = V.build_link_report(self.db, skip_ids={"mailonly"})
        self.assertEqual([r["company"] for r in rows], ["Acme"])
        self.assertEqual(V.verdict_counts(rows), {"works": 1})
        self.assertEqual(list(rows[0]), ["company", "careers_url", "link_status", "verdict", "last_ok_fetch", "jobs_last_fetch", "notes"])

    def test_csv_columns_mode_and_formula_safety(self):
        self.db.upsert_company(Company(company_id="evil", name="=cmd()", careers_url="https://e.example"))
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "link_report.csv"
            V.write_link_report(V.build_link_report(self.db), path)
            self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), 0o600)
            with open(path, newline="") as f:
                rows = list(csv.reader(f))
        self.assertEqual(rows[0], ["company", "careers_url", "verdict", "last_ok_fetch", "jobs_last_fetch", "link_status", "notes"])
        self.assertFalse(rows[1][0].startswith("="))

    def test_cli_report_uses_no_network(self):
        self.add("acme", [(True, 3, "")])
        self.add("beta", [(True, 0, "empty")])
        with tempfile.TemporaryDirectory() as d:
            settings = Settings(root=Path(d))
            custom = Path(d) / "out" / "r.csv"
            ctx = SimpleNamespace(db=self.db, settings=settings, args=SimpleNamespace(csv=str(custom)))
            out = io.StringIO()
            with mock.patch.object(socket, "getaddrinfo", side_effect=AssertionError("network")), \
                 mock.patch.object(socket.socket, "connect", side_effect=AssertionError("network")), contextlib.redirect_stdout(out):
                self.assertEqual(cli.cmd_links(ctx), 0)
            self.assertTrue(custom.is_file())
            ctx.args = SimpleNamespace(csv=None)
            with contextlib.redirect_stdout(io.StringIO()):
                cli.cmd_links(ctx)
            self.assertTrue((Path(d) / "data" / "link_report.csv").is_file())
        text = out.getvalue()
        self.assertIn("works: 1", text)
        self.assertIn("loads_no_jobs: 1", text)

    def test_parser_has_links_report(self):
        args = cli.build_parser().parse_args(["links", "report", "--csv", "x.csv"])
        self.assertEqual((args.command, args.links_cmd, args.csv), ("links", "report", "x.csv"))


if __name__ == "__main__":
    unittest.main()
