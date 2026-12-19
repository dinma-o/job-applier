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
        self.assertIn("Coverage", h)
        self.assertNotIn("Health", h)
        self.assertNotIn("Needs you now", h)
        self.assertNotIn("New matches", h)
        self.assertIn('class="red"', h)  # never ran: stale

    def test_escaping_and_unsafe_url(self):
        self.run_fetch()
        self.add_job(title='<script>alert("x")</script> \'q\'', url="javascript:alert(1)")
        h = self.html()
        self.assertNotIn("<script>alert", h)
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
        matches = h[h.index('id="matches"'):h.index('id="worth"')]
        self.assertEqual(matches.count('class="badge'), dashboard.MATCH_CAP)

    def test_old_jobs_not_new(self):
        self.run_fetch()
        j = self.add_job("Ancient")
        self.db.conn.execute("UPDATE jobs SET first_seen=? WHERE job_id=?", (iso(NOW - timedelta(days=5)), j.job_id))
        h = self.html()
        self.assertNotIn('id="matches"', h)  # not a new match (it is still offered under Worth a look)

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

    def test_failed_counts_only_latest_run_per_company(self):
        self.db.upsert_company(Company(company_id="b", name="Beta"))
        self.run_fetch(ok=False, at=NOW - timedelta(minutes=50), error="boom")
        self.run_fetch(ok=True, at=NOW - timedelta(minutes=20))  # acme recovered
        self.run_fetch(ok=False, company="b", at=NOW - timedelta(minutes=20), error="boom")
        d = dashboard.collect(self.db, now=NOW)
        self.assertEqual(d["fetch_failed_names"], ["Beta"])
        self.assertEqual(d["fetch_problems"], 1)
        self.assertEqual(d["fetch_ok"], 1)

    def test_closed_roles_have_no_count_line(self):
        self.run_fetch()
        old, new = self.add_job(), self.add_job()
        self.db.conn.execute("UPDATE jobs SET is_open=0, closed_at=? WHERE job_id=?",
                             (iso(NOW - timedelta(minutes=5)), new.job_id))
        self.db.conn.commit()
        h = self.html()
        self.assertNotIn("Closed since", h)
        self.assertIn("1 counted live role,", h)

    def test_mark_missing_sets_and_clears_closed_at(self):
        j = self.add_job()
        self.db.mark_missing("acme", set(), close_after=1)
        self.assertIsNotNone(self.db.conn.execute("SELECT closed_at FROM jobs").fetchone()[0])
        self.db.upsert_seen_jobs([j])
        self.assertIsNone(self.db.conn.execute("SELECT closed_at FROM jobs").fetchone()[0])

    def test_migration_adds_closed_at_to_old_db(self):
        with tempfile.TemporaryDirectory() as t:
            import sqlite3
            p = Path(t) / "old.db"
            c = sqlite3.connect(p)
            from job_applier.db import SCHEMA
            old = "\n".join(ln for ln in SCHEMA.splitlines() if "closed_at" not in ln)
            c.executescript(old)
            c.execute("INSERT INTO companies (company_id, name) VALUES ('a', 'A')")
            c.execute("INSERT INTO jobs (job_id, company_id, source, source_job_id, title, first_seen, last_seen, is_open)"
                      " VALUES ('x', 'a', 's', '1', 't', 'f', 'l', 0)")
            c.commit()
            c.close()
            db = Database(p)
            self.addCleanup(db.close)
            self.assertIsNone(db.conn.execute("SELECT closed_at FROM jobs").fetchone()[0])

    def test_worth_a_look_top5_excludes_queued_and_applied(self):
        self.run_fetch()
        jobs = [self.add_job(title=f"Role{i}", pct=0.5 + i / 100) for i in range(8)]
        self.db.set_queue(jobs[7].job_id, "needs_human", reason="login")
        from job_applier.models import Application
        self.db.upsert_application(Application(application_id="a1", job_id=jobs[6].job_id, company="Acme", role="x"))
        d = dashboard.collect(self.db, now=NOW)
        self.assertEqual([w["title"] for w in d["worth"]], ["Role5", "Role4", "Role3", "Role2", "Role1"])
        h = self.html()
        self.assertIn("Worth a look", h)
        self.assertIn("FIT", h)

    def test_worth_a_look_escapes_and_hides_when_empty(self):
        self.assertNotIn("Worth a look", self.html())
        self.add_job(title="<script>x</script>", url="javascript:alert(1)")
        h = self.html()
        self.assertNotIn("<script>x", h)
        self.assertNotIn("javascript:", h)

    def test_rate_limited_shown_only_when_present(self):
        self.run_fetch()
        self.assertNotIn("Rate limited", self.html())
        self.run_fetch(ok=False, error="HTTP 429 (rate limited; left for the next run)")
        self.assertIn("Rate limited", self.html())

    def test_parses_and_only_one_inline_script(self):
        self.run_fetch()
        self.add_job()

        class P(HTMLParser):
            tags: list[str] = []
            attrs_seen: list[tuple] = []

            def handle_starttag(self, tag, attrs):
                self.tags.append(tag)
                self.attrs_seen += [(tag, k) for k, _ in attrs]

        p = P()
        p.feed(self.html())
        self.assertLessEqual(p.tags.count("script"), 1)  # the inline filter/sort script
        self.assertNotIn(("script", "src"), p.attrs_seen)  # nothing external
        self.assertNotIn("link", p.tags)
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
