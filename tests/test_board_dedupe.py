"""Board hygiene: inactive companies, duplicate collapse (A20), title noise, link kind."""

from __future__ import annotations

import unittest
from datetime import datetime, timezone

from job_applier import dashboard
from job_applier.db import Database
from job_applier.models import Company, Job, Stage, Tier
from job_applier.textutil import clean_title

NOW = datetime(2026, 12, 13, 9, 0, tzinfo=timezone.utc)
WD = {"host": "ex.wd3.myworkdayjobs.com", "tenant": "ex", "site": "Main"}


class CleanTitleTests(unittest.TestCase):
    def test_noise_removed(self):
        for raw, want in [
            ("Software Engineer Hybrid Posted 5 days ago", "Software Engineer Hybrid"),
            ("Developer - Posted today", "Developer"),
            ("Analyst Apply now", "Analyst"),
            ("Analyst - Job ID 12345", "Analyst"),
            ("Analyst New", "Analyst"),
            ("Analyst Posted 30+ days ago Apply Now", "Analyst"),
            ("Software Engineer", "Software Engineer"),
            ("New Grad Software Engineer", "New Grad Software Engineer"),
        ]:
            self.assertEqual(clean_title(raw), want)

    def test_never_empty(self):
        self.assertEqual(clean_title("New"), "New")


class BoardTests(unittest.TestCase):
    def setUp(self):
        self.db = Database(":memory:")
        self.addCleanup(self.db.close)
        self.n = 0

    def co(self, cid, name, active=True, url="", cfg=None):
        self.db.upsert_company(Company(company_id=cid, name=name, active=active, careers_url=url, resolved_url=url,
                                       ats_config=cfg or {}))

    def job(self, cid, title, url, loc="Toronto, ON", first="2026-12-01T00:00:00+00:00"):
        self.n += 1
        j = Job(Job.make_id(cid, "x", str(self.n)), cid, "x", str(self.n), title, location=loc, url=url,
                apply_url=url, description_text="d")
        self.db.upsert_seen_jobs([j], now=first)
        self.db.conn.execute("UPDATE jobs SET stage=?, tier=?, match_pct=0.8 WHERE job_id=?",
                             (Stage.SCORED.value, Tier.FIT.value, j.job_id))
        self.db.conn.commit()
        return j

    def roles(self):
        return dashboard.counted_roles(self.db, now=NOW)["roles"]

    def test_inactive_company_excluded(self):
        self.co("acme", "Acme")
        self.co("old", "Exampleton Old", active=False)
        self.job("acme", "Software Developer", "https://acme.example/jobs/1")
        self.job("old", "Software Developer", "https://old.example/jobs/9")
        self.assertEqual([r["company"] for r in self.roles()], ["Acme"])

    def test_same_url_collapses_across_companies_prefers_hosting_board(self):
        self.co("acme", "Acme", url="https://ex.wd3.myworkdayjobs.com/Main", cfg=WD)
        self.co("acme-b", "Acme Brand", url="https://acme.example/careers", cfg={})
        u = "https://ex.wd3.myworkdayjobs.com/Main/job/Toronto/Dev_R1"
        self.job("acme-b", "Developer", u + "?utm_source=x#top", first="2026-11-01T00:00:00+00:00")
        self.job("acme", "Developer", u + "/", first="2026-12-01T00:00:00+00:00")
        r = self.roles()
        self.assertEqual(len(r), 1)
        self.assertEqual(r[0]["company"], "Acme")  # hosts the URL beats the earlier first_seen
        self.assertEqual(r[0]["also"], ["Acme Brand"])
        self.assertEqual(r[0]["link"], "direct")

    def test_title_and_location_within_one_board(self):
        self.co("acme", "Acme", cfg=WD)
        self.co("acme2", "Acme Two", cfg=WD)
        self.job("acme", "Dev", "https://ex.wd3.myworkdayjobs.com/Main/job/T/Dev_R1", first="2026-12-02T00:00:00+00:00")
        self.job("acme2", "Dev", "https://ex.wd3.myworkdayjobs.com/Main/job/T/Dev_R2", loc="toronto,  on",
                 first="2026-12-01T00:00:00+00:00")
        r = self.roles()
        self.assertEqual(len(r), 1)
        self.assertEqual(r[0]["company"], "Acme Two")  # earliest first_seen (neither hosts differently)
        self.assertEqual(r[0]["also"], ["Acme"])

    def test_empty_location_or_other_board_not_merged(self):
        self.co("a", "Acme")
        self.co("b", "Exampleton")
        self.job("a", "Dev", "https://a.example/j/1", loc="")
        self.job("a", "Dev", "https://a.example/j/2", loc="")
        self.job("a", "Dev", "https://a.example/j/3", loc="Ottawa")
        self.job("b", "Dev", "https://b.example/j/3", loc="Ottawa")
        self.assertEqual(len(self.roles()), 4)

    def test_list_page_url_never_merges_different_titles(self):
        self.co("a", "Acme", url="https://a.example/search")
        self.job("a", "Dev One", "https://a.example/search#x")
        self.job("a", "Dev Two", "https://a.example/search#y", loc="Ottawa")
        r = self.roles()
        self.assertEqual(len(r), 2)
        self.assertTrue(all(x["link"] == "general" for x in r))

    def test_id_query_param_keeps_postings_apart(self):
        self.co("a", "Acme")
        self.job("a", "Dev", "https://a.example/o?gh_jid=1", loc="")
        self.job("a", "Dev", "https://a.example/o?gh_jid=2", loc="")
        self.assertEqual(len(self.roles()), 2)

    def test_noisy_titles_cleaned_and_same_posting_collapsed_direct(self):
        self.co("am", "Acme", url="https://am.example/careers")
        u = "https://am.example/careers/job/555"
        self.job("am", "Graduate Engineer Hybrid Posted 5 days ago", u)
        self.job("am", "Graduate Engineer Hybrid Posted 6 days ago", u)
        r = self.roles()
        self.assertEqual(len(r), 1)
        self.assertEqual(r[0]["title"], "Graduate Engineer Hybrid")
        self.assertEqual(r[0]["link"], "direct")
        self.assertEqual(r[0]["dupes"], 1)


if __name__ == "__main__":
    unittest.main()
