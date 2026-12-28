"""Skills taxonomy: matching (ambiguous words, boundaries), requirement extraction, profile skills, idempotent refresh.
Made-up data only."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from job_applier import skills
from job_applier.db import Database
from job_applier.models import Bullet, Company, Experience, Job, Profile

TAX = skills.load_taxonomy()


class MatchTests(unittest.TestCase):
    def test_boundaries(self):
        self.assertEqual(TAX.match("We use Java and JavaScript"), {"java", "javascript"})
        self.assertEqual(TAX.match("We use JavaScript only"), {"javascript"})
        self.assertEqual(TAX.match("Strong C++ skills"), {"cpp"})
        self.assertIn("csharp", TAX.match("C# and .NET"))
        self.assertIn("dotnet", TAX.match("C# and .NET"))
        self.assertEqual(TAX.match("PostgreSQL"), {"postgres"})  # not sql
        self.assertEqual(TAX.match("CI/CD pipelines"), {"cicd"})

    def test_ambiguous_tokens_need_capitals_and_context(self):
        self.assertIn("go", TAX.match("Experience with Go, Python or Rust (systems programming)"))
        self.assertIn("rust", TAX.match("Experience with Go, Python or Rust (systems programming)"))
        self.assertNotIn("go", TAX.match("Go to market with us and go beyond"))
        self.assertNotIn("go", TAX.match("We go to the office"))
        self.assertNotIn("go", TAX.match("Go-to-market programming language"))
        self.assertNotIn("r", TAX.match("Work in R&D with data"))
        self.assertIn("r", TAX.match("Statistics with R and Python"))
        self.assertNotIn("c", TAX.match("Vitamin C"))
        self.assertIn("c", TAX.match("Embedded firmware in C and C++"))
        self.assertNotIn("excel", TAX.match("You will excel at teamwork"))
        self.assertIn("excel", TAX.match("Proficient in Microsoft Excel"))
        self.assertNotIn("rust", TAX.match("Metal will rust"))

    def test_aliases_and_tricky_names(self):
        self.assertEqual(TAX.match("Postgres, k8s and JS"), {"postgres", "kubernetes", "javascript"})
        self.assertIn("nodejs", TAX.match("Built with Node.js and Express"))
        self.assertIn("dotnet", TAX.match("ASP.NET Core"))
        self.assertEqual(TAX.match("C, C++ and C#"), {"c", "cpp", "csharp"})
        self.assertNotIn("go", TAX.match("Go above and beyond; go further with us"))
        self.assertNotIn("go", TAX.match("A go-to-market role in programming"))
        self.assertNotIn("ai", TAX.match("Say AI to Alex"))  # no ML context nearby
        self.assertIn("ai", TAX.match("Applied AI and machine learning models"))
        self.assertNotIn("security", TAX.match("Job security and benefits"))  # the bare word is not a skill
        self.assertIn("security", TAX.match("Application security and threat modeling"))

    def test_go_needs_tech_context_and_ignores_phrases(self):
        for s in ("A go-to person for the team", "Go above and beyond", "Always on the go", "Go to market with Python", "Go live in May",
                  "We want a go-getter who can go far", "Go Team! Great benefits"):
            self.assertNotIn("go", TAX.match(s), s)
        for s in ("Experience with Python, C#, Go, Scala", "Services written in Go and Kubernetes", "Backend in Golang", "Java, Go or Rust"):
            self.assertIn("go", TAX.match(s), s)

    def test_trusted_items_skip_context(self):
        self.assertEqual(TAX.match("Go"), set())
        self.assertEqual(TAX.match("Go", trusted=True), {"go"})
        self.assertEqual(TAX.match("go", trusted=True), set())  # wrong capitalisation is never a match

    def test_family_and_dealbreakers(self):
        self.assertEqual(TAX.family("QA Engineer"), "QA / testing")
        self.assertEqual(TAX.family("Backend Developer"), "Software dev")
        self.assertEqual(TAX.family("Chef"), "Other")
        d = skills.dealbreakers_in("Bachelor's degree, 5+ years of experience, must be authorized to work in Canada")
        self.assertEqual(d, {"x:degree", "x:years", "x:authorization"})


class SectionTests(unittest.TestCase):
    TEXT = "About us\nWe like Rust.\nResponsibilities:\nBuild Kubernetes things\nBasic Qualifications:\nPython and SQL\nPreferred Qualifications\nDocker\n"

    def test_required_vs_preferred_vs_other(self):
        got = skills.description_skills(TAX, self.TEXT)
        self.assertEqual(got["python"], 1)
        self.assertEqual(got["sql"], 1)
        self.assertEqual(got["docker"], 0)
        self.assertEqual(got["kubernetes"], 0)

    def test_no_sections_means_unknown(self):
        self.assertEqual(skills.description_skills(TAX, "Python and Docker wanted."), {"python": None, "docker": None})


class RequirementTests(unittest.TestCase):
    def test_status_required_and_worst_wins(self):
        sj = json.dumps({"assessment": {"requirements": [
            {"requirement": "Docker and Kubernetes", "required": True, "status": "gap", "dealbreaker": False},
            {"requirement": "Containers experience", "required": False, "status": "met"},
            {"requirement": "Python", "required": False, "status": "partial"},
            {"requirement": "Teamwork", "required": True, "status": "met"}]}})
        got = skills.requirement_skills(TAX, sj)
        self.assertEqual(got["docker"], ("gap", 1))
        self.assertEqual(got["kubernetes"], ("gap", 1))
        self.assertEqual(got["python"], ("partial", 0))
        self.assertNotIn("teamwork", got)
        self.assertEqual(skills.requirement_skills(TAX, "not json"), {})


class RefreshTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db = Database(Path(self.tmp.name) / "jobs.db")
        self.addCleanup(self.db.close)
        self.db.upsert_company(Company(company_id="acme", name="Acme"))
        j = Job(Job.make_id("acme", "greenhouse", "1"), "acme", "greenhouse", "1", "Software Engineer",
                description_text="Requirements:\nPython, Docker and a Bachelor's degree.\n")
        self.db.upsert_seen_jobs([j])
        sj = json.dumps({"assessment": {"requirements": [{"requirement": "Docker", "required": True, "status": "gap"}]}})
        self.db.conn.execute("UPDATE jobs SET stage='scored', score_json=? WHERE job_id=?", (sj, j.job_id))
        self.db.conn.commit()
        self.job = j
        self.profile = Profile(name="Alex Rivera", skills={"languages": ["Python", "Go"], "tools": ["Git"]},
                               experiences=[Experience("e1", "work", "Dev", "Acme", bullets=[Bullet("b1", "x", tags=["SQL", "Git"])])])
        self.tex = "\\section{Skills} Python, Git \\texttt{C\\#}"

    def run_refresh(self):
        return skills.refresh(self.db, tax=TAX, profile=self.profile, resume_tex=self.tex)

    def rows(self, sql):
        return [tuple(r) for r in self.db.conn.execute(sql)]

    def test_job_skills_and_profile_skills(self):
        self.run_refresh()
        self.assertTrue(skills.has_data(self.db))
        js = set(self.rows("SELECT skill_id, source, status, required FROM job_skills"))
        self.assertIn(("python", "desc", None, 1), js)
        self.assertIn(("docker", "desc", None, 1), js)
        self.assertIn(("x:degree", "desc", None, 1), js)
        self.assertIn(("docker", "req", "gap", 1), js)
        self.assertEqual(self.rows("SELECT 1 FROM skills WHERE skill_id LIKE 'x:%'"), [])  # dealbreakers are never skills
        ps = {r[0]: (r[1], r[2]) for r in self.rows("SELECT skill_id, bucket, on_resume FROM profile_skills")}
        self.assertEqual(ps["python"], ("languages", 1))
        self.assertEqual(ps["go"], ("languages", 0))
        self.assertEqual(ps["git"], ("tools", 1))
        self.assertEqual(ps["sql"], ("tag", 0))

    def test_rerun_is_idempotent(self):
        self.run_refresh()
        before = [self.rows(f"SELECT * FROM {t} ORDER BY 1, 2") for t in ("job_skills", "profile_skills", "skill_aliases")]
        self.run_refresh()
        after = [self.rows(f"SELECT * FROM {t} ORDER BY 1, 2") for t in ("job_skills", "profile_skills", "skill_aliases")]
        self.assertEqual(before, after)
        self.assertEqual(self.rows("SELECT COUNT(*) FROM skills WHERE category = 'meta'"), [(1,)])

    def test_closed_jobs_are_left_out_and_no_profile_is_fine(self):
        self.db.conn.execute("UPDATE jobs SET is_open = 0")
        self.db.conn.commit()
        n = skills.refresh(self.db, tax=TAX, profile=None, resume_tex="")
        self.assertEqual((n["job_skill_rows"], n["profile_skills"]), (0, 0))


if __name__ == "__main__":
    unittest.main()


class GenericTests(unittest.TestCase):
    def test_domain_words_are_flagged_generic(self):
        for sid in ("backend", "product", "fintech", "spreadsheets-sql", "data-analysis", "ai"):
            self.assertIn(sid, TAX.generic)
        self.assertNotIn("python", TAX.generic)


class FreshnessTests(unittest.TestCase):
    def test_fingerprint_changes_only_when_jobs_change(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = Database(Path(tmp) / "jobs.db")
            self.addCleanup(db.close)
            db.upsert_company(Company(company_id="acme", name="Acme"))
            j = Job(Job.make_id("acme", "greenhouse", "1"), "acme", "greenhouse", "1", "Dev", description_text="Python")
            db.upsert_seen_jobs([j])
            db.conn.execute("UPDATE jobs SET stage='passed_filter'")
            db.conn.commit()
            self.assertTrue(skills.is_stale(db))
            self.assertTrue(skills.ensure_fresh(db))
            self.assertFalse(skills.ensure_fresh(db))  # nothing changed: no rebuild
            j2 = Job(Job.make_id("acme", "greenhouse", "2"), "acme", "greenhouse", "2", "Dev 2", description_text="Go and Python programming")
            db.upsert_seen_jobs([j2])
            db.conn.execute("UPDATE jobs SET stage='passed_filter'")
            db.conn.commit()
            self.assertTrue(skills.ensure_fresh(db))
            self.assertEqual(db.conn.execute("SELECT COUNT(DISTINCT job_id) FROM job_skills WHERE source='desc'").fetchone()[0], 2)
