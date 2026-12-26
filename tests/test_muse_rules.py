"""Muse board rules: years parser, Canada-only location with a provisional state, fixed date window,
stable reject codes, stretch flags, upsert merge rules and re-filtering when content changes."""

from __future__ import annotations

import tomllib
import unittest
from datetime import datetime, timezone
from pathlib import Path

from job_applier.db import Database
from job_applier.models import Company, Criteria, Job, QueueStatus, Remote, Stage
from job_applier.pipeline.filter import (
    check_description, check_listing, evaluate, listing_stage, location_status, reason_code, required_years,
    rule_block, stretch_flags,
)
from job_applier.pipeline.ingest import _refilter_changed, refilter_detail
from job_applier.validation import from_dict

ROOT = Path(__file__).resolve().parents[1]
NOW = datetime(2026, 12, 1, tzinfo=timezone.utc)


def real(**kw) -> Criteria:
    data = tomllib.loads((ROOT / "config" / "criteria.toml").read_text())
    data.update(kw)
    return from_dict(Criteria, data, path="criteria")


def mk(title="Software Engineer", *, loc="Toronto, ON", desc="", posted="", sid=None, remote=Remote.UNKNOWN,
       etype="") -> Job:
    sid = sid or title.replace(" ", "-") + loc.replace(" ", "")
    return Job(Job.make_id("acme", "greenhouse", sid), "acme", "greenhouse", sid, title, location=loc, remote=remote,
               url=f"https://example.com/{sid}", posted_at=posted, description_text=desc, employment_type=etype)


class YearsTests(unittest.TestCase):
    def over(self, text, limit=3):
        from job_applier.pipeline.filter import exceeds_requirement
        return exceeds_requirement(required_years(text), limit)

    def test_structured_result(self):
        r = required_years("2-4 years of experience")
        self.assertEqual((r.minimum, r.top, r.plus, r.effective), (2, 4, False, 2))  # a range counts by its minimum
        r = required_years("3+ years of experience")
        self.assertEqual((r.minimum, r.top, r.plus), (3, 0, True))
        self.assertEqual(required_years("Minimum 3 years").display, "Minimum 3 years")
        self.assertEqual(required_years("New grads welcome").display, "years not stated")
        self.assertFalse(required_years("").stated)

    def test_rejected(self):
        for t in ("3+ years of experience", "4-5 years", "4-6 years of experience", "4+ years",
                  "5 years of experience", "5+ years", "five years of experience", "Five (5) years of experience",
                  "5 yrs of experience", "Experience: 5+ years", "Experience: 5 years",
                  "5+ years building distributed systems", "5+ years required, Kubernetes preferred",
                  "5+ years required; Kubernetes preferred", "Our team requires 5 years of experience",
                  "We require at least 5 years of experience"):
            with self.subTest(t=t):
                self.assertTrue(self.over(t))

    def test_accepted(self):
        for t in ("3 years of experience", "minimum 3 years", "Minimum 3 years of experience", "at least 3 years",
                  "2+ years of experience", "1-3 years of experience", "0-2 years", "2-4 years of experience", "2-5 years",
                  "3-5 years", "2 \u00e0 4 ans d'exp\u00e9rience", "three years of experience",
                  "No experience required", "", "New grad welcome", "5+ years preferred",
                  "Preferred: 5+ years of experience", "Our company has 20 years of experience in logistics",
                  "We have been building tools for 10 years", "The product is 5 years old",
                  "In the last 5 years we doubled"):
            with self.subTest(t=t):
                self.assertFalse(self.over(t))

    def test_tuple_wrapper_matches(self):
        from job_applier.pipeline.filter import required_years_info
        self.assertEqual(required_years_info("2-4 years of experience")[:2], (2, False))


class LocationTests(unittest.TestCase):
    def setUp(self):
        self.c = real()

    def status(self, loc, remote=Remote.UNKNOWN):
        return location_status(mk(loc=loc, remote=remote), self.c)

    def test_missing_and_placeholder_are_provisional(self):
        for loc in ("", "  ", "2 Locations", "Multiple Locations", "N/A"):
            with self.subTest(loc=loc):
                self.assertEqual(self.status(loc), "provisional")
                stage, reason = listing_stage(mk(loc=loc), self.c, now=NOW)
                self.assertEqual(stage, Stage.PROVISIONAL)
                self.assertEqual(reason_code(reason), "LOCATION_UNCONFIRMED")

    def test_canada_confirmed(self):
        for loc in ("Remote - Canada", "Canada (Remote)", "Toronto, ON", "Kingston", "Quebec City", "Sherbrooke",
                    "Windsor, ON", "Barrie", "Red Deer", "Lethbridge", "Saint John, NB", "Charlottetown",
                    "Yellowknife", "Whitehorse", "Kelowna", "London, ON", "Victoria, BC", "Cambridge, Ontario",
                    "Richmond, British Columbia"):
            with self.subTest(loc=loc):
                self.assertEqual(self.status(loc), "ok")

    def test_not_canada(self):
        for loc, remote in (("Remote", Remote.REMOTE), ("Remote - US", Remote.REMOTE), ("London", Remote.ONSITE),
                            ("London, UK", Remote.ONSITE), ("Victoria, Australia", Remote.ONSITE),
                            ("Cambridge, MA", Remote.ONSITE), ("Richmond, VA", Remote.ONSITE),
                            ("Berlin, Germany", Remote.ONSITE)):
            with self.subTest(loc=loc):
                self.assertEqual(self.status(loc, remote), "out")

    def test_listing_rejection_beats_provisional(self):
        stage, reason = listing_stage(mk("Senior Software Engineer", loc=""), self.c, now=NOW)
        self.assertEqual((stage, reason_code(reason)), (Stage.FILTERED_OUT, "TITLE_EXCLUDED"))
        stage, reason = listing_stage(mk(loc="", posted="2026-01-01"), self.c, now=NOW)
        self.assertEqual((stage, reason_code(reason)), (Stage.FILTERED_OUT, "TOO_OLD"))
        stage, reason = evaluate(mk(loc="", desc="5+ years of experience required"), self.c, now=NOW)
        self.assertEqual((stage, reason_code(reason)), (Stage.FILTERED_OUT, "YEARS_OVER_3"))


class DateTitleDescTests(unittest.TestCase):
    def setUp(self):
        self.c = real()

    def test_shipped_window(self):
        self.assertEqual(self.c.posted_on_or_after, "2026-09-01")
        self.assertEqual(self.c.max_age_days, 0)
        ok = lambda p: check_listing(mk(posted=p), self.c, now=NOW)  # noqa: E731
        self.assertFalse(ok("2026-08-31")[0])
        self.assertTrue(ok("2026-09-01")[0])
        self.assertTrue(ok("")[0])  # no date: kept ("date: n/a")
        self.assertTrue(ok("not a date")[0])

    def test_old_key_still_read(self):
        c = real(posted_on_or_after="", min_posted_date="2026-10-01")
        self.assertFalse(check_listing(mk(posted="2026-09-15"), c, now=NOW)[0])

    def test_titles(self):
        def ok(t):  # a weak title with no text yet is kept as "technical evidence pending" (A19)
            passed, reason = check_listing(mk(t), self.c, now=NOW)
            return passed or reason.startswith("technical evidence pending")
        for t in ("Software Engineer, Lead Tools", "Solutions Architect Engineer", "Hardware Engineer",
                  "Electrical Engineer, Embedded", "Field Engineer", "Customer Support Engineer",
                  "Support Engineer", "Systems Analyst", "Test Engineer", "Verification Engineer",
                  "Automation Developer", "Reliability Engineer", "Technical Analyst", "Product Designer Engineer"):
            with self.subTest(t=t):
                self.assertTrue(ok(t))
        for t in ("Senior Software Engineer", "Software Engineer II", "Software Engineer III", "Software Engineer IV",
                  "Staff Engineer", "Engineering Manager", "PhD Research Engineer", "Marketing Engineer"):
            with self.subTest(t=t):
                self.assertFalse(ok(t))

    def test_clearance_not_a_reject_but_flagged(self):
        job = mk(desc="Some work needs a security clearance and Controlled Goods registration.")
        self.assertTrue(check_description(job, self.c)[0])
        self.assertIn("clearance / Controlled Goods", stretch_flags(job))
        self.assertFalse(check_description(mk(desc="Requires TS/SCI"), self.c)[0])
        self.assertFalse(check_description(mk(desc="You must be a US citizen"), self.c)[0])

    def test_stretch_flags(self):
        self.assertEqual(stretch_flags(mk()), [])
        self.assertIn("term / contract", stretch_flags(mk(etype="Contract")))
        self.assertIn("term / contract", stretch_flags(mk(desc="This is a 12-month contract.")))
        self.assertIn("globally remote, not Canada-specific",
                      stretch_flags(mk(loc="Remote - Worldwide", remote=Remote.REMOTE)))
        self.assertNotIn("globally remote, not Canada-specific",
                         stretch_flags(mk(loc="Remote - Canada", remote=Remote.REMOTE)))


class CodeTests(unittest.TestCase):
    def test_codes(self):
        cases = {
            "title excluded: 'senior'": "TITLE_EXCLUDED",
            "title has none of the include terms": "TITLE_NOT_INCLUDED",
            "location 'Paris' not in allowed list": "NON_CANADA",
            "posted 2026-08-01 before 2026-09-01": "TOO_OLD",
            "posted 90 days ago (max 60)": "TOO_OLD",
            "description excluded: 'ts/sci'": "DESC_EXCLUDED",
            "requires more than 3 years of experience ('5+ years')": "YEARS_OVER_3",
            "location unconfirmed: no usable location on the posting": "LOCATION_UNCONFIRMED",
            "": "",
        }
        for reason, code in cases.items():
            self.assertEqual(reason_code(reason), code, reason)

    def test_code_stored_with_reason(self):
        db = Database(":memory:")
        self.addCleanup(db.close)
        db.upsert_company(Company(company_id="acme", name="Acme"))
        j = mk()
        db.upsert_seen_jobs([j])
        db.set_stage(j.job_id, Stage.FILTERED_OUT, filter_reason="requires more than 3 years of experience ('5+')")
        self.assertEqual(db.get_job(j.job_id).filter_code, "YEARS_OVER_3")
        db.set_stage(j.job_id, Stage.PASSED_FILTER)
        self.assertEqual(db.get_job(j.job_id).filter_code, "")


class DbCase(unittest.TestCase):
    def setUp(self):
        self.db = Database(":memory:")
        self.addCleanup(self.db.close)
        self.db.upsert_company(Company(company_id="acme", name="Acme"))
        self.c = real()


class MergeTests(DbCase):
    def test_posted_at_never_moves_forward(self):
        j = mk(posted="2026-09-10", sid="a")
        self.db.upsert_seen_jobs([j])
        self.db.upsert_seen_jobs([mk(posted="2026-11-30", sid="a")])
        self.assertEqual(self.db.get_job(j.job_id).job.posted_at, "2026-09-10")
        self.db.upsert_seen_jobs([mk(posted="2026-09-02", sid="a")])  # an earlier date is kept
        self.assertEqual(self.db.get_job(j.job_id).job.posted_at, "2026-09-02")
        self.db.upsert_seen_jobs([mk(posted="", sid="a")])
        self.assertEqual(self.db.get_job(j.job_id).job.posted_at, "2026-09-02")

    def test_posted_at_filled_when_stored_empty(self):
        j = mk(posted="", sid="a")
        self.db.upsert_seen_jobs([j])
        self.db.upsert_seen_jobs([mk(posted="2026-10-01", sid="a")])
        self.assertEqual(self.db.get_job(j.job_id).job.posted_at, "2026-10-01")

    def test_empty_incoming_never_overwrites(self):
        j = mk(desc="Real text", sid="a")
        j.apply_url = "https://example.com/apply"
        self.db.upsert_seen_jobs([j])
        again = mk(desc="", loc="", sid="a")
        self.db.upsert_seen_jobs([again])
        got = self.db.get_job(j.job_id).job
        self.assertEqual((got.description_text, got.location, got.apply_url),
                         ("Real text", "Toronto, ON", "https://example.com/apply"))
        self.db.upsert_seen_jobs([mk(loc="2 Locations", sid="a")])  # a placeholder does not replace a real city
        self.assertEqual(self.db.get_job(j.job_id).job.location, "Toronto, ON")


class RefilterChangedTests(DbCase):
    def settle(self, job):
        self.db.upsert_seen_jobs([job])
        stage, reason = evaluate(job, self.c, now=NOW)
        self.db.set_stage(job.job_id, stage, filter_reason=reason)
        return stage

    def test_unchanged_reseen_does_not_flag(self):
        j = mk(desc="Hello", sid="a")
        self.settle(j)
        self.db.upsert_seen_jobs([mk(desc="Hello", sid="a")])
        self.assertEqual(self.db.jobs_needing_refilter(), [])

    def test_description_edited_to_five_years_leaves_counted_list(self):
        j = mk(desc="2 years of experience", sid="a")
        self.assertEqual(self.settle(j), Stage.PASSED_FILTER)
        self.db.upsert_seen_jobs([mk(desc="5+ years of experience required", sid="a")])
        self.assertEqual(len(self.db.jobs_needing_refilter()), 1)
        self.assertEqual(_refilter_changed(self.db, self.c, NOW), 1)
        st = self.db.get_job(j.job_id)
        self.assertEqual((st.stage, st.filter_code), (Stage.FILTERED_OUT, "YEARS_OVER_3"))
        self.assertEqual(self.db.jobs_needing_refilter(), [])

    def test_location_moved_out_of_canada(self):
        j = mk(desc="Hello", sid="a")
        self.settle(j)
        self.db.upsert_seen_jobs([mk(desc="Hello", loc="Berlin, Germany", sid="a")])
        _refilter_changed(self.db, self.c, NOW)
        st = self.db.get_job(j.job_id)
        self.assertEqual((st.stage, st.filter_code), (Stage.FILTERED_OUT, "NON_CANADA"))

    def test_provisional_gets_a_location(self):
        j = mk(loc="", sid="a")
        self.assertEqual(self.settle(j), Stage.PROVISIONAL)
        self.db.upsert_seen_jobs([mk(loc="Ottawa, ON", sid="a")])
        _refilter_changed(self.db, self.c, NOW)
        self.assertEqual(self.db.get_job(j.job_id).stage, Stage.PASSED_FILTER)

    def test_scored_job_edited_to_senior_is_excluded_and_queue_skipped(self):
        j = mk(desc="2 years", sid="a")
        self.settle(j)
        self.db.set_stage(j.job_id, Stage.SHORTLISTED)
        self.db.set_queue(j.job_id, QueueStatus.READY_TO_REVIEW)
        self.db.upsert_seen_jobs([mk(desc="8+ years of experience", sid="a")])
        _refilter_changed(self.db, self.c, NOW)
        self.assertEqual(self.db.get_job(j.job_id).stage, Stage.FILTERED_OUT)
        self.assertEqual(self.db.get_queue(j.job_id)["status"], QueueStatus.SKIPPED)

    def test_refilter_detail_counts_and_codes(self):
        self.settle(mk(sid="a", desc="fine"))
        self.settle(mk(sid="b", loc=""))
        self.settle(mk("Senior Software Engineer", sid="c"))
        res = refilter_detail(self.db, self.c, now=NOW, dry_run=True)
        self.assertEqual((res.passed, res.provisional, res.filtered), (1, 1, 1))
        self.assertEqual(res.codes, {"TITLE_EXCLUDED": 1})

    def test_rule_block_still_gates(self):
        self.assertTrue(rule_block(mk("Software Engineer III"), self.c))
        self.assertTrue(rule_block(mk(desc="5 years of experience"), self.c))
        self.assertEqual(rule_block(mk(desc="3 years of experience"), self.c), "")


class MigrationTests(unittest.TestCase):
    def test_old_database_gets_columns_and_codes(self):
        import sqlite3
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "old.db"
            db = Database(path)
            db.upsert_company(Company(company_id="acme", name="Acme"))
            j = mk()
            db.upsert_seen_jobs([j])
            db.conn.execute("UPDATE jobs SET filter_reason = ?, stage = 'filtered_out'", ("title excluded: 'lead'",))
            db.conn.commit()
            db.conn.execute("ALTER TABLE jobs DROP COLUMN filter_code")
            db.conn.execute("ALTER TABLE jobs DROP COLUMN needs_refilter")
            db.conn.commit()
            db.close()
            db = Database(path)
            self.assertEqual(db.get_job(j.job_id).filter_code, "TITLE_EXCLUDED")
            db.close()
            self.assertTrue(sqlite3.connect(path))


if __name__ == "__main__":
    unittest.main()
