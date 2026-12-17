"""Per-employer application limits: counting, same-role rule, selection order, explicit refs, config."""

from __future__ import annotations

import contextlib
import dataclasses
import io
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

from job_applier import autoapply as aa
from job_applier import cli
from job_applier.config import AutoSettings, EmployerLimit, Settings, load_settings, parse_employer_limits
from job_applier.db import Database
from job_applier.models import Company, Job, QueueStatus

NOW = datetime(2026, 12, 17, 12, 0, tzinfo=timezone.utc)


def _iso(days_ago: float) -> str:
    return (NOW - timedelta(days=days_ago)).replace(microsecond=0).isoformat()


class Base(unittest.TestCase):
    def setUp(self):
        self.db = Database(":memory:")
        self.addCleanup(self.db.close)
        self.settings = Settings(root=Path(tempfile.mkdtemp()))
        self.settings.auto.employer_limits = {"cap": EmployerLimit(max=3, days=90, same_role_days=365)}
        for cid in ("cap", "free"):
            self.db.upsert_company(Company(company_id=cid, name=cid))
        self.n = 0

    def job(self, cid, title, pct=0.9, scored=True):
        self.n += 1
        j = Job(job_id=f"{cid}:x:{self.n}", company_id=cid, source="x", source_job_id=str(self.n), title=title,
                description_text="build things")
        self.db.upsert_seen_jobs([j])
        if scored:
            self.db.conn.execute("UPDATE jobs SET stage='scored', tier='fit', match_pct=? WHERE job_id=?",
                                 (pct, j.job_id))
            self.db.conn.commit()
        return j.job_id

    def queue(self, jid, status, days_ago=1):
        self.db.set_queue(jid, status)
        self.db.conn.execute("UPDATE apply_queue SET updated_at=? WHERE job_id=?", (_iso(days_ago), jid))
        self.db.conn.commit()

    def select(self, **kw):
        skipped = []
        out = aa.select_jobs(self.db, self.settings, min_match=0.5, limit=kw.pop("limit", 50),
                             skipped=skipped, now=NOW, **kw)
        return out, skipped


class Counting(Base):
    def test_window_edges(self):
        self.queue(self.job("cap", "A", scored=False), QueueStatus.SUBMITTED, days_ago=89.9)
        self.queue(self.job("cap", "B", scored=False), QueueStatus.SUBMITTED, days_ago=90.1)
        self.queue(self.job("cap", "C", scored=False), QueueStatus.FAILED, days_ago=1)
        sub, pend = self.db.employer_application_counts("cap", _iso(90))
        self.assertEqual((sub, pend), (1, 0))

    def test_pending_counts_and_reason(self):
        for t in ("A", "B"):
            self.queue(self.job("cap", t, scored=False), QueueStatus.SUBMITTED)
        self.queue(self.job("cap", "C", scored=False), QueueStatus.READY_TO_REVIEW)
        why = aa.LimitGuard(self.db, self.settings, NOW).check("cap", "New Role")
        self.assertEqual(why, "cap: 3 of 3 used in 90 days (1 pending review)")

    def test_two_pending_two_submitted_blocks_sixth_style(self):
        self.settings.auto.employer_limits["cap"] = EmployerLimit(5, 90)
        for i in range(3):
            self.queue(self.job("cap", f"S{i}", scored=False), QueueStatus.SUBMITTED)
        for i in range(2):
            self.queue(self.job("cap", f"P{i}", scored=False), QueueStatus.READY_TO_REVIEW)
        self.assertEqual(aa.LimitGuard(self.db, self.settings, NOW).check("cap", "X"),
                         "cap: 5 of 5 used in 90 days (2 pending review)")

    def test_no_limit_employer_unaffected(self):
        for i in range(10):
            self.queue(self.job("free", f"R{i}", scored=False), QueueStatus.SUBMITTED)
        out, skipped = self.select()
        self.assertEqual(skipped, [])
        self.assertEqual(aa.LimitGuard(self.db, self.settings, NOW).check("free", "Z"), "")

    def test_default_limit_applies(self):
        self.settings.auto.default_employer_limit = 1
        self.queue(self.job("free", "R", scored=False), QueueStatus.SUBMITTED)
        self.assertIn("1 of 1", aa.LimitGuard(self.db, self.settings, NOW).check("free", "Other"))


class SameRole(Base):
    def test_same_title_blocked_normalised(self):
        self.queue(self.job("cap", "Sr. ML Engineer (Remote)", scored=False), QueueStatus.SUBMITTED, days_ago=200)
        why = aa.LimitGuard(self.db, self.settings, NOW).check("cap", "sr ml engineer remote")
        self.assertIn("same role", why.replace("this role", "same role"))
        self.assertIn("365", why)

    def test_same_role_outside_window_ok(self):
        self.queue(self.job("cap", "ML Engineer", scored=False), QueueStatus.SUBMITTED, days_ago=366)
        self.assertEqual(aa.LimitGuard(self.db, self.settings, NOW).check("cap", "ML Engineer"), "")

    def test_same_role_pending_blocked(self):
        self.queue(self.job("cap", "ML Engineer", scored=False), QueueStatus.READY_TO_REVIEW)
        self.assertNotEqual(aa.LimitGuard(self.db, self.settings, NOW).check("cap", "ML engineer"), "")

    def test_duplicate_titles_in_one_selection(self):
        self.job("cap", "ML Engineer", 0.9)
        self.job("cap", "ML  Engineer!", 0.8)
        out, skipped = self.select()
        self.assertEqual(len(out), 1)
        self.assertEqual(len(skipped), 1)


class Selection(Base):
    def test_top_n_by_match_for_capped_employer(self):
        for i, pct in enumerate((0.55, 0.95, 0.60, 0.85, 0.70)):
            self.job("cap", f"Role {i}", pct)
        self.job("free", "Free role", 0.5)
        out, skipped = self.select()
        cap = [s.match_pct for s in out if s.job.company_id == "cap"]
        self.assertEqual(cap, [0.95, 0.85, 0.70])
        self.assertTrue(any(s.job.company_id == "free" for s in out))
        self.assertEqual(skipped, ["cap: 3 of 3 used in 90 days"])

    def test_remaining_slots_respected(self):
        self.queue(self.job("cap", "Done", scored=False), QueueStatus.SUBMITTED)
        for i in range(4):
            self.job("cap", f"Role {i}", 0.9 - i / 100)
        out, _ = self.select()
        self.assertEqual(len(out), 2)

    def test_run_limit_does_not_waste_slots(self):
        for i in range(3):
            self.job("cap", f"Role {i}", 0.9)
        out, _ = self.select(limit=1)
        self.assertEqual(len(out), 1)

    def test_ignore_limits(self):
        for i in range(5):
            self.job("cap", f"Role {i}", 0.9)
        out, skipped = self.select(ignore_limits=True)
        self.assertEqual((len(out), skipped), (5, []))


class ExplicitRefs(Base):
    def ctx(self, **args):
        a = SimpleNamespace(refs=[], ignore_limits=False, min_match=None, limit=None, unattended=False)
        for k, v in args.items():
            setattr(a, k, v)
        return SimpleNamespace(db=self.db, settings=self.settings, args=a, criteria=lambda: None,
                               require_job=lambda ref: self.db.get_job(ref))

    def test_explicit_skipped_then_overridden(self):
        for i in range(3):
            self.queue(self.job("cap", f"S{i}", scored=False), QueueStatus.SUBMITTED)
        jid = self.job("cap", "Brand New")
        with contextlib.redirect_stdout(io.StringIO()) as out:
            got = cli._select_for_apply(self.ctx(refs=[jid]))
        self.assertEqual(got, [])
        self.assertIn("employer limit", out.getvalue())
        self.assertIn("3 of 3", out.getvalue())
        with contextlib.redirect_stdout(io.StringIO()):
            got = cli._select_for_apply(self.ctx(refs=[jid], ignore_limits=True))
        self.assertEqual([s.job.job_id for s in got], [jid])

    def test_filter_explicit_counts_within_batch(self):
        ids = [self.job("cap", f"R{i}") for i in range(5)]
        kept, skips = aa.filter_explicit(self.db, self.settings, [self.db.get_job(i) for i in ids], now=NOW)
        self.assertEqual((len(kept), len(skips)), (3, 2))


class LimitsReport(Base):
    def test_report_ages_out(self):
        self.queue(self.job("cap", "A", scored=False), QueueStatus.SUBMITTED, days_ago=30)
        self.queue(self.job("cap", "B", scored=False), QueueStatus.SUBMITTED, days_ago=10)
        self.queue(self.job("cap", "C", scored=False), QueueStatus.READY_TO_REVIEW, days_ago=1)
        (row,) = aa.limits_report(self.db, self.settings, NOW)
        self.assertEqual((row["submitted"], row["pending"], row["max"], row["days"]), (2, 1, 3, 90))
        self.assertEqual(row["oldest_ages_out"], (NOW + timedelta(days=60)).date().isoformat())


class ConfigParsing(unittest.TestCase):
    def test_good_entry(self):
        got = parse_employer_limits({"Cohere": {"max": 5, "days": 90, "same_role_days": 365}})
        self.assertEqual(got, {"cohere": EmployerLimit(5, 90, 365)})

    def test_bad_values(self):
        got = parse_employer_limits({
            "a": {"max": "x"}, "b": {"max": -2}, "c": {"max": True}, "d": 7, "e": {"max": 2, "days": "bad"},
            "f": {"max": "4", "days": 0, "same_role_days": -1}, "": {"max": 3}}, default_days=60)
        self.assertEqual(got, {"e": EmployerLimit(2, 60, 0), "f": EmployerLimit(4, 60, 0)})
        self.assertEqual(parse_employer_limits("nope"), {})

    def test_limit_for(self):
        a = AutoSettings(default_employer_limit=2, default_employer_window_days=30,
                         employer_limits={"x": EmployerLimit(5)})
        self.assertEqual(a.limit_for("x").max, 5)
        self.assertEqual(a.limit_for("other"), EmployerLimit(2, 30))
        self.assertIsNone(AutoSettings().limit_for("other"))

    def test_load_settings_bad_values(self):
        root = Path(tempfile.mkdtemp())
        (root / "config").mkdir()
        (root / "config" / "settings.toml").write_text(
            '[auto]\ndefault_employer_limit = "lots"\ndefault_employer_window_days = -4\n'
            '[auto.employer_limits]\nz = { max = 2 }\nbad = { max = "q" }\n')
        a = load_settings(root).auto
        self.assertEqual((a.default_employer_limit, a.default_employer_window_days), (0, 90))
        self.assertEqual(a.employer_limits, {"z": EmployerLimit(2, 90, 0)})

    def test_shipped_config_has_cohere(self):
        a = load_settings().auto
        self.assertEqual(a.employer_limits["cohere"], EmployerLimit(5, 90, 365))


if __name__ == "__main__":
    unittest.main()
