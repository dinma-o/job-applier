"""Board ranking: free, deterministic, hides hidden roles, plain-English why (no model, no network)."""

from __future__ import annotations

import unittest
from datetime import datetime, timezone

from job_applier.db import Database
from job_applier.models import Company, Job, JobState, Stage
from job_applier.pipeline.rank import early_career_title, rank_job, rank_roles

NOW = datetime(2026, 12, 20, tzinfo=timezone.utc)


def job(title="Software Engineer", desc="", posted="2026-12-19", closes=""):
    return Job(Job.make_id("acme", "x", title), "acme", "x", title, title, location="Toronto, ON", posted_at=posted,
               description_text=desc, closes_at=closes, url="https://example.invalid/" + title.replace(" ", "-"))


def row(j, years=0, flags=(), company="Acme"):
    st = JobState(job=j, first_seen="2026-12-19T00:00:00+00:00", stage=Stage.PASSED_FILTER)
    return {"job_id": j.job_id, "company": company, "company_id": "acme", "title": j.title, "years_n": years,
            "flags": list(flags), "state": st}


class RankTests(unittest.TestCase):
    def test_new_grad_zero_years_with_skills_beats_three_year_generic(self):
        a = rank_job(job("New Grad Software Engineer"), years=0, scorer=lambda j: 12, now=NOW)
        b = rank_job(job("Software Engineer"), years=3, scorer=lambda j: 0, now=NOW)
        self.assertGreater(a.score, b.score)
        self.assertEqual(a.band, "High")

    def test_recency_breaks_ties(self):
        new = rank_job(job(posted="2026-12-19"), years=2, now=NOW)
        old = rank_job(job(posted="2026-11-25"), years=2, now=NOW)
        self.assertGreater(new.score, old.score)

    def test_clearance_flag_lowers_rank(self):
        plain = rank_job(job(), years=0, now=NOW)
        flagged = rank_job(job(), years=0, flags=["clearance / Controlled Goods"], now=NOW)
        self.assertEqual(plain.score - flagged.score, 5)
        self.assertIn("lowers", flagged.why)

    def test_internship_flag_is_not_a_penalty(self):
        self.assertEqual(rank_job(job(), years=0, flags=["Internship"], now=NOW).score, rank_job(job(), years=0, now=NOW).score)

    def test_priority_and_closing_soon(self):
        base = rank_job(job(), years=2, now=NOW).score
        self.assertEqual(rank_job(job(), years=2, priority="P1", now=NOW).score, base + 10)
        self.assertEqual(rank_job(job(), years=2, priority="b", now=NOW).score, base + 5)
        r = rank_job(job(closes="2026-12-24"), years=2, now=NOW)
        self.assertTrue(r.closing_soon)
        self.assertEqual(r.score, base + 5)
        self.assertFalse(rank_job(job(closes="2026-12-30"), years=2, now=NOW).closing_soon)

    def test_level_i_counts_level_ii_does_not(self):
        self.assertTrue(early_career_title("Software Engineer I"))
        self.assertFalse(early_career_title("Software Engineer II"))
        self.assertTrue(early_career_title("Junior Developer"))
        self.assertFalse(early_career_title("Backend Developer"))

    def test_why_is_two_fixed_phrases_and_never_echoes_the_title(self):
        r = rank_job(job("<script>New Grad</script> Engineer"), years=0, scorer=lambda j: 12, now=NOW)
        self.assertNotIn("<", r.why)
        self.assertNotIn("script", r.why.lower())
        self.assertLessEqual(len(r.why.split(", ")), 2)

    def test_deterministic_and_independent_of_input_order(self):
        rows = [row(job(t), years=y) for t, y in (("Alpha Engineer", 3), ("New Grad Beta Engineer", 0), ("Gamma Engineer", 0))]
        a = [r["job_id"] for r in rank_roles(list(rows), now=NOW)]
        b = [r["job_id"] for r in rank_roles(list(reversed(rows)), now=NOW)]
        self.assertEqual(a, b)
        self.assertEqual(a[0], rows[1]["job_id"])

    def test_hidden_roles_are_excluded(self):
        db = Database(":memory:")
        self.addCleanup(db.close)
        rows = [row(job("One Engineer")), row(job("Two Engineer"))]
        db.hide_job(rows[0]["job_id"])
        out = rank_roles(rows, hidden=db.hidden_ids(), now=NOW)
        self.assertEqual([r["job_id"] for r in out], [rows[1]["job_id"]])
        for r in out:
            self.assertIn(r["rank_band"], ("High", "Medium", "Low"))
            self.assertTrue(r["why_rank"])

    def test_score_stays_in_range(self):
        r = rank_job(job("New Grad Engineer", closes="2026-12-22", posted="2026-12-20"), years=0, priority="A",
                     scorer=lambda j: 99, now=NOW)
        self.assertEqual(r.score, 100)


if __name__ == "__main__":
    unittest.main()
