"""The pipeline follows the owner's older checker: Canada only, more than 3 years excluded (exactly 3 kept),
senior titles never reach scoring, shortlist or the apply queue. Fake data only."""

from __future__ import annotations

import tempfile
import tomllib
import unittest
from datetime import datetime, timezone
from pathlib import Path

from job_applier.db import EMPTY_FETCH, Database
from job_applier.models import Company, Criteria, Job, QueueStatus, Remote, Stage
from job_applier.pipeline.filter import check_description, check_listing, exceeds, required_years_info, rule_block
from job_applier.pipeline.ingest import refilter, refilter_detail
from job_applier.tracker import shortlist
from job_applier.validation import from_dict

ROOT = Path(__file__).resolve().parents[1]
NOW = datetime(2026, 12, 1, tzinfo=timezone.utc)


def real_criteria(**kw) -> Criteria:
    data = tomllib.loads((ROOT / "config" / "criteria.toml").read_text())
    data.update(kw)
    return from_dict(Criteria, data, path="criteria")


def mkjob(title, *, sid=None, desc="", posted="", cid="acme") -> Job:
    sid = sid or title.replace(" ", "-")
    return Job(job_id=Job.make_id(cid, "greenhouse", sid), company_id=cid, source="greenhouse", source_job_id=sid,
               title=title, location="Toronto, ON", remote=Remote.UNKNOWN, posted_at=posted, description_text=desc,
               url=f"https://example.com/{sid}")


class TitleTests(unittest.TestCase):
    def setUp(self):
        self.c = real_criteria(max_age_days=0, min_posted_date="", posted_on_or_after="")

    def ok(self, title, desc=""):
        ok, reason = check_listing(mkjob(title, desc=desc), self.c, now=NOW)
        return ok or reason.startswith(("technical evidence pending", "level II pending"))  # no text yet: kept (A19, A60)

    def test_senior_words_excluded(self):
        for t in ["Senior Software Engineer", "Sr. Software Engineer", "Sr Software Engineer",
                  "Staff Software Engineer", "Principal Engineer", "Engineering Manager",
                  "Director of Engineering", "Head of Engineering Platform", "VP Engineering",
                  "Software Engineer III", "Software Engineer IV", "Software Engineer Level 3",
                  "Staff/Senior Staff Software Engineer"]:
            self.assertFalse(self.ok(t), t)

    def test_junior_words_never_exclude(self):
        for t in ["Software Engineer Intern", "New Grad Software Engineer", "Graduate Software Developer",
                  "Junior Software Engineer", "Entry Level Software Engineer", "Software Developer, Early Career"]:
            self.assertTrue(self.ok(t), t)

    def test_word_boundaries_keep_existing_behaviour(self):
        self.assertTrue(self.ok("Software Engineer, Leadership Program"))
        self.assertTrue(self.ok("Software Engineer, Leading Edge Team"))
        self.assertTrue(self.ok("Software Engineer, Lead Generation"))  # 'lead' is no longer a blanket exclude

    def test_level_ii_goes_to_the_years_rule(self):
        """A60: II / 2 is no longer a title exclude. Kept at 3 years or less (or no years), rejected above."""
        from job_applier.models import Stage
        from job_applier.pipeline.filter import evaluate
        for desc in ("You have 2 years of experience.", "At least 3 years of experience.", "Python and SQL."):
            self.assertEqual(evaluate(mkjob("Software Engineer II", desc=desc), self.c, now=NOW)[0], Stage.PASSED_FILTER, desc)
        self.assertEqual(evaluate(mkjob("Software Engineer II", desc="Requires 5 years of experience."), self.c, now=NOW)[0],
                         Stage.FILTERED_OUT)
        self.assertEqual(evaluate(mkjob("Software Engineer II"), self.c, now=NOW)[0], Stage.PROVISIONAL)

    def test_case_by_case_titles_are_no_longer_blanket_excluded(self):
        for t in ["Lead Software Engineer", "Software Architect", "Hardware Engineer", "Field Engineer"]:
            self.assertTrue(self.ok(t), t)


class YearsTests(unittest.TestCase):
    def excluded(self, text, limit=3):
        y, plus, _ = required_years_info(text)
        return exceeds(y, plus, limit)

    def test_plus_excludes_from_three(self):
        self.assertTrue(self.excluded("3+ years of experience"))
        self.assertFalse(self.excluded("2+ years of experience"))
        self.assertTrue(self.excluded("5+ years of experience"))

    def test_minimum_excludes_above_three_only(self):
        self.assertFalse(self.excluded("Minimum 3 years of experience"))
        self.assertFalse(self.excluded("requires 3 years"))
        self.assertTrue(self.excluded("at least 4 years of experience"))

    def test_range_uses_the_minimum(self):
        """Owner decision (A80): "2-5 years" is 2, so a new grad with a 3-year limit sees it; "4-6" is not."""
        self.assertFalse(self.excluded("2-4 years of experience"))
        self.assertFalse(self.excluded("2-6 years of experience"))
        self.assertFalse(self.excluded("2 \u00e0 4 ans d'exp\u00e9rience"))
        self.assertTrue(self.excluded("4-6 years of experience"))
        self.assertFalse(self.excluded("1-3 years of experience"))
        self.assertFalse(self.excluded("0 to 3 years of experience"))

    def test_word_numbers(self):
        self.assertFalse(self.excluded("minimum of three (3) years of experience"))
        self.assertTrue(self.excluded("at least five years of experience"))
        self.assertTrue(self.excluded("three or more years of experience"))
        self.assertTrue(self.excluded("five years of experience"))

    def test_largest_requirement_wins(self):  # deliberately stricter than the checker's first match
        self.assertEqual(required_years_info("Need 2 years of experience. Also 8 years of experience.")[0], 8)

    def test_optional_and_company_years_ignored(self):
        self.assertEqual(required_years_info("5+ years of experience preferred")[0], 0)
        self.assertEqual(required_years_info("5+ years of experience is an asset")[0], 0)
        self.assertEqual(required_years_info("We have 20 years of experience building tools.")[0], 0)
        self.assertEqual(required_years_info("Our team is 3 years old.")[0], 0)

    def test_applies_to_title_plus_description(self):
        c = real_criteria()
        job = mkjob("Software Engineer", desc="5+ years of experience required")
        self.assertFalse(check_description(job, c)[0])
        job = mkjob("Software Engineer (5+ years of experience)", desc="Join us.")
        self.assertFalse(check_description(job, c)[0])
        self.assertTrue(check_description(mkjob("Software Engineer", desc="3 years of experience"), c)[0])


class DateFloorTests(unittest.TestCase):
    def test_floor_and_rolling_age_both_apply(self):
        c = real_criteria(max_age_days=400, posted_on_or_after="2026-09-01")
        self.assertFalse(check_listing(mkjob("Software Engineer", posted="2026-08-31"), c, now=NOW)[0])
        self.assertTrue(check_listing(mkjob("Software Engineer", posted="2026-09-01"), c, now=NOW)[0])
        c = real_criteria(max_age_days=30, posted_on_or_after="2026-09-01")
        self.assertFalse(check_listing(mkjob("Software Engineer", posted="2026-10-15"), c, now=NOW)[0])

    def test_missing_or_bad_dates_are_kept(self):
        c = real_criteria(posted_on_or_after="2026-09-01")
        self.assertTrue(check_listing(mkjob("Software Engineer", posted=""), c, now=NOW)[0])
        self.assertTrue(check_listing(mkjob("Software Engineer", posted="soon"), c, now=NOW)[0])

    def test_shipped_config_has_the_floor(self):
        self.assertEqual(real_criteria().posted_on_or_after, "2026-09-01")
        self.assertEqual(real_criteria().max_age_days, 0)


class StageGateTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db = Database(Path(self.tmp.name) / "t.db")
        self.db.upsert_company(Company(company_id="acme", name="Acme"))
        self.c = real_criteria()

    def add(self, title, stage, desc="We build things."):
        job = mkjob(title, desc=desc)
        self.db.upsert_seen_jobs([job], now="2026-12-01T00:00:00+00:00")
        self.db.set_stage(job.job_id, stage)
        return job.job_id

    def test_shortlist_refuses_senior_unless_forced(self):
        jid = self.add("Senior Data Engineer", Stage.SCORED)
        with self.assertRaises(ValueError):
            shortlist(self.db, jid, criteria=self.c)
        self.assertEqual(self.db.get_job(jid).stage, Stage.SCORED)
        with self.assertLogs("job_applier.tracker", "WARNING"):
            shortlist(self.db, jid, criteria=self.c, force=True)
        self.assertEqual(self.db.get_job(jid).stage, Stage.SHORTLISTED)
        refilter(self.db, self.c, now=NOW)  # a forced job is left alone
        self.assertEqual(self.db.get_job(jid).stage, Stage.SHORTLISTED)

    def test_shortlist_allows_a_clean_job(self):
        jid = self.add("Software Engineer", Stage.SCORED)
        self.assertEqual(shortlist(self.db, jid, criteria=self.c).stage, Stage.SHORTLISTED)

    def test_refilter_moves_late_stage_senior_jobs_and_skips_queue(self):
        a = self.add("Staff Software Engineer", Stage.SHORTLISTED)
        b = self.add("Senior Software Engineer", Stage.SCORED)
        ok = self.add("Software Engineer", Stage.SCORED)
        self.db.set_queue(a, QueueStatus.READY_TO_REVIEW)
        dry = refilter_detail(self.db, self.c, now=NOW, dry_run=True)
        self.assertEqual({k: len(v) for k, v in dry.newly_excluded.items()}, {"shortlisted": 1, "scored": 1})
        self.assertEqual(self.db.get_job(a).stage, Stage.SHORTLISTED)  # dry run wrote nothing
        res = refilter_detail(self.db, self.c, now=NOW)
        self.assertEqual(res.queue_skipped, 1)
        for jid in (a, b):
            st = self.db.get_job(jid)
            self.assertEqual(st.stage, Stage.FILTERED_OUT)
            self.assertIn("title excluded", st.filter_reason)
        self.assertEqual(self.db.get_job(ok).stage, Stage.SCORED)
        q = self.db.get_queue(a)
        self.assertEqual((q["status"], q["detail"]), ("skipped", "excluded by title rule"))

    def test_rule_block_title_and_years(self):
        self.assertTrue(rule_block(mkjob("Senior Engineer"), self.c))
        self.assertTrue(rule_block(mkjob("Software Engineer", desc="4+ years of experience"), self.c))
        self.assertEqual(rule_block(mkjob("Software Engineer", desc="3 years of experience"), self.c), "")

    def test_empty_fetch_streak(self):
        for i in range(3):
            self.db.record_fetch_run("acme", started_at=f"2026-12-0{i + 1}", ok=True, job_count=0, error=EMPTY_FETCH)
        self.assertEqual(self.db.empty_fetch_streaks(), [("acme", 3)])
        self.db.record_fetch_run("acme", started_at="2026-12-09", ok=True, job_count=4)
        self.assertEqual(self.db.empty_fetch_streaks(), [])


if __name__ == "__main__":
    unittest.main()
