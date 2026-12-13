"""Tests for the local daily dashboard (no network, no browser, no real notification)."""

from __future__ import annotations

import contextlib
import io
import json
import os
import shutil
import stat
import subprocess
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from html.parser import HTMLParser
from pathlib import Path
from unittest import mock

from job_applier import cli, dashboard
from job_applier.db import Database
from job_applier.models import Company, Job, Stage, Tier

ROOT = Path(__file__).resolve().parents[1]
NOW = datetime(2026, 12, 13, 9, 0, tzinfo=timezone.utc)


def iso(dt: datetime) -> str:
    return dt.replace(microsecond=0).isoformat()


class Base(unittest.TestCase):
    def setUp(self):
        self.db = Database(":memory:")
        self.addCleanup(self.db.close)
        self.db.upsert_company(Company(company_id="acme", name="Acme"))
        self.n = 0

    def run_fetch(self, ok=True, at=None, company="acme", error=""):
        self.db.record_fetch_run(company, started_at=iso(at or NOW - timedelta(minutes=30)), ok=ok, job_count=3,
                                 error=error)
        self.db.conn.execute("UPDATE fetch_runs SET finished_at = started_at")
        self.db.conn.commit()

    def add_job(self, title="Engineer", tier=Tier.FIT, pct=0.8, url="https://example.com/j", stage=Stage.SCORED):
        self.n += 1
        j = Job(Job.make_id("acme", "greenhouse", str(self.n)), "acme", "greenhouse", str(self.n), title,
                location="Toronto", url=url, description_text="d")
        self.db.upsert_seen_jobs([j], now=iso(NOW - timedelta(minutes=10)))
        self.db.conn.execute("UPDATE jobs SET stage=?, tier=?, match_pct=? WHERE job_id=?",
                             (stage.value, tier.value, pct, j.job_id))
        self.db.conn.commit()
        return j

    def html(self):
        return dashboard.build_dashboard_html(self.db, now=NOW)[0]


class RenderTests(Base):
    def test_empty_database(self):
        h = self.html()
        self.assertIn("0 new matches", h)
        self.assertIn("Health", h)
        self.assertNotIn("Needs you now", h)
        self.assertNotIn("New matches", h)
        self.assertIn('class="red"', h)  # never ran: stale

    def test_escaping_and_unsafe_url(self):
        self.run_fetch()
        self.add_job(title='<script>alert("x")</script> \'q\'', url="javascript:alert(1)")
        h = self.html()
        self.assertNotIn("<script>", h)
        self.assertIn("&lt;script&gt;", h)
        self.assertNotIn("javascript:", h.split("<body>")[1])
        self.assertNotIn("<a href", h.split('id="matches"')[1].split("</section>")[0])

    def test_https_link_has_noopener(self):
        self.run_fetch()
        self.add_job()
        self.assertIn('href="https://example.com/j" rel="noopener noreferrer"', self.html())

    def test_ordering_fit_before_stretch(self):
        self.run_fetch()
        self.add_job("StretchHigh", Tier.STRETCH, 0.95)
        self.add_job("FitLow", Tier.FIT, 0.6)
        self.add_job("FitHigh", Tier.FIT, 0.9)
        h = self.html()
        self.assertLess(h.index("FitHigh"), h.index("FitLow"))
        self.assertLess(h.index("FitLow"), h.index("StretchHigh"))

    def test_cap_more(self):
        self.run_fetch()
        for i in range(dashboard.MATCH_CAP + 3):
            self.add_job(f"Job{i}", pct=0.5)
        h = self.html()
        self.assertIn("+3 more", h)
        self.assertEqual(h.count('class="badge'), dashboard.MATCH_CAP)

    def test_old_jobs_not_new(self):
        self.run_fetch()
        j = self.add_job("Ancient")
        self.db.conn.execute("UPDATE jobs SET first_seen=? WHERE job_id=?", (iso(NOW - timedelta(days=5)), j.job_id))
        self.assertNotIn("Ancient", self.html())

    def test_needs_you_reason_and_command(self):
        j = self.add_job("Stuck One", stage=Stage.SHORTLISTED)
        k = self.add_job("Failed One", stage=Stage.SHORTLISTED)
        self.db.set_queue(j.job_id, "needs_human", reason="captcha")
        self.db.set_queue(k.job_id, "failed", reason="no_form")
        h = self.html()
        self.assertIn("Needs you now", h)
        self.assertIn("CAPTCHA", h)
        self.assertIn("./run review", h)
        self.assertIn(dashboard._ref(j.job_id), h)
        self.assertIn("Failed", h)
        self.assertIn("1 application needs you", h)

    def test_stale_marker(self):
        self.run_fetch(at=NOW - timedelta(hours=50))
        self.assertIn('class="red"', self.html())
        self.run_fetch(at=NOW - timedelta(hours=1))
        self.assertNotIn('class="red"', self.html())

    def test_failed_companies_capped(self):
        for i in range(12):
            self.db.upsert_company(Company(company_id=f"c{i}", name=f"Co{i:02}"))
            self.run_fetch(ok=False, company=f"c{i}", error="boom")
        h = self.html()
        self.assertIn("+2 more", h)

    def test_parses_and_no_script_tag(self):
        self.run_fetch()
        self.add_job()

        class P(HTMLParser):
            tags: list[str] = []

            def handle_starttag(self, tag, attrs):
                self.tags.append(tag)

        p = P()
        p.feed(self.html())
        self.assertNotIn("script", p.tags)
        self.assertIn("section", p.tags)


class NotificationTests(unittest.TestCase):
    def test_summary(self):
        self.assertEqual(dashboard.notification_summary(0, 0, 0), "Nothing new today")
        self.assertEqual(dashboard.notification_summary(1, 1, 1), "1 new match, 1 needs you, 1 fetch problem")
        self.assertEqual(dashboard.notification_summary(5, 3, 2), "5 new matches, 3 need you, 2 fetch problems")
        self.assertEqual(dashboard.notification_summary(0, 2, 0), "2 need you")


class WriteTests(unittest.TestCase):
    def test_atomic_and_mode(self):
        with tempfile.TemporaryDirectory() as t:
            p = Path(t) / "dashboard" / "index.html"
            dashboard.write_dashboard("one", p)
            dashboard.write_dashboard("two", p)
            self.assertEqual(p.read_text(), "two")
            self.assertEqual(stat.S_IMODE(p.stat().st_mode), 0o600)
            self.assertEqual([x.name for x in p.parent.iterdir()], ["index.html"])  # no temp leftovers

    def test_failed_write_keeps_old_file(self):
        with tempfile.TemporaryDirectory() as t:
            p = Path(t) / "index.html"
            dashboard.write_dashboard("old", p)
            with mock.patch("job_applier.dashboard.os.replace", side_effect=OSError("x")):
                with self.assertRaises(OSError):
                    dashboard.write_dashboard("new", p)
            self.assertEqual(p.read_text(), "old")
            self.assertEqual([x.name for x in Path(t).iterdir()], ["index.html"])


class CliTests(unittest.TestCase):
    def test_dashboard_no_open(self):
        with tempfile.TemporaryDirectory() as t:
            home = Path(t)
            shutil.copytree(ROOT / "config", home / "config")
            with mock.patch.dict(os.environ, {"JOB_APPLIER_HOME": str(home)}), \
                    mock.patch("job_applier.cli.subprocess.run") as run, \
                    contextlib.redirect_stdout(io.StringIO()):
                code = cli.main(["dashboard", "--no-open"])
                run.assert_not_called()
            self.assertEqual(code, 0)
            page = home / "data" / "dashboard" / "index.html"
            self.assertTrue(page.is_file())
            self.assertEqual(stat.S_IMODE(page.stat().st_mode), 0o600)

    def test_dashboard_opens(self):
        with tempfile.TemporaryDirectory() as t:
            home = Path(t)
            shutil.copytree(ROOT / "config", home / "config")
            with mock.patch.dict(os.environ, {"JOB_APPLIER_HOME": str(home)}), \
                    mock.patch("job_applier.cli.subprocess.run") as run, \
                    contextlib.redirect_stdout(io.StringIO()):
                cli.main(["dashboard"])
            self.assertEqual(run.call_args.args[0][0], "open")


if __name__ == "__main__":
    unittest.main()
