"""One row per company: name keys, board keys, import refusal, DB alias deactivation. Fake data only."""

from __future__ import annotations

import contextlib
import io
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from job_applier import cli
from job_applier.config import Settings
from job_applier.db import Database
from job_applier.models import Company
from job_applier.sheets import dedupe
from job_applier.sheets.dedupe import Entry, board_key, check_entries, name_key
from job_applier.textutil import slugify

HEADER = "Company,Careers URL,Also Known As,Active,Link Notes\n"


def E(row, name, url="", aliases=(), notes=""):
    return Entry(row=row, name=name, url=url, aliases=list(aliases), link_notes=notes)


def kinds(rep):
    return sorted(f.kind for f in rep.findings)


class NameKeyTests(unittest.TestCase):
    def test_variants_collapse(self):
        for n in ("Acme Widgets Canada Inc.", "ACME Widgets (Exampleton)", "The Acme Widgets Corporation", "Acme-Widgets Ltd"):
            self.assertEqual(name_key(n), "acme widgets", n)

    def test_similar_but_different(self):
        self.assertNotEqual(name_key("Acme Widgets"), name_key("Acme Widget Systems"))
        self.assertNotEqual(name_key("Teledyne DALSA"), name_key("Teledyne MEMS"))

    def test_canada_variant_is_duplicate(self):
        rep = check_entries([E(2, "Acme", "https://acme.example/jobs"), E(3, "Acme Canada", "https://acme.example/ca")])
        self.assertEqual(kinds(rep), ["duplicate"])
        self.assertIn("Also Known As", rep.findings[0].suggestion)

    def test_alias_collides_with_other_row(self):
        rep = check_entries([E(2, "Exampleton Telecom", aliases=["Acme Mobile Inc"]), E(3, "Acme Mobile")])
        self.assertEqual(kinds(rep), ["duplicate"])
        self.assertEqual([e.row for e in rep.findings[0].rows], [2, 3])

    def test_own_alias_is_fine_and_transitive_group(self):
        rep = check_entries([E(2, "Acme", aliases=["Acme Canada"]), E(3, "Beta", aliases=["Acme Ltd"]), E(4, "Gamma")])
        self.assertEqual(len(rep.duplicates), 1)
        self.assertEqual(len(rep.duplicates[0].rows), 2)
        self.assertEqual(check_entries([E(2, "Acme", aliases=["Acme Canada"])]).findings, [])


class BoardKeyTests(unittest.TestCase):
    def test_platform_keys_carry_tenant(self):
        self.assertEqual(board_key("https://job-boards.greenhouse.io/acme/jobs/1")[0], "greenhouse:acme")
        self.assertEqual(board_key("https://job-boards.greenhouse.io/embed/job_board?for=Acme")[0], "greenhouse:acme")
        self.assertEqual(board_key("https://jobs.lever.co/acme")[0], "lever:acme")
        self.assertEqual(board_key("https://acme.wd3.myworkdayjobs.com/en-US/Ext")[0], "workday:acme/ext")
        self.assertEqual(board_key("https://acme.wd3.myworkdayjobs.com/Ext")[0], "workday:acme/ext")
        self.assertEqual(board_key("https://jobs.dayforcehcm.com/en-CA/acme/CANDIDATEPORTAL")[0], "dayforce:acme")
        self.assertEqual(board_key("https://ats.rippling.com/en-CA/acme/jobs")[0], "rippling:acme")
        self.assertEqual(board_key("https://recruiting.ultipro.ca/ACM5000/JobBoard/x")[0], "ultipro:acm5000")
        self.assertEqual(board_key("https://acme.bamboohr.com/careers")[0], "bamboohr:acme")
        self.assertEqual(board_key("https://secure.collage.co/jobs/acme")[0], "collage:acme")
        self.assertEqual(board_key("https://acme.fa.us2.oraclecloud.com/hcmUI/CandidateExperience/en/sites/CX_1/jobs")[0],
                         "oraclecloud:acme.fa.us2.oraclecloud.com/cx_1")

    def test_company_owned_host(self):
        self.assertEqual(board_key("https://www.acme.example/careers"), ("acme.example", False))
        self.assertEqual(board_key("https://careers.acme.example/"), ("acme.example", False))

    def test_different_tenants_on_one_platform_do_not_collide(self):
        rep = check_entries([E(2, "Acme", "https://jobs.lever.co/acme"), E(3, "Beta", "https://jobs.lever.co/beta"),
                             E(4, "Gamma", "https://x.wd3.myworkdayjobs.com/A"), E(5, "Delta", "https://y.wd3.myworkdayjobs.com/A")])
        self.assertEqual(rep.findings, [])

    def test_same_board_blocks_and_parent_allows(self):
        rows = [E(2, "Acme", "https://jobs.lever.co/acme"), E(3, "Beta", "https://jobs.lever.co/acme")]
        rep = check_entries(rows)
        self.assertEqual(kinds(rep), ["same_board"])
        self.assertEqual(len(rep.duplicates), 1)  # owner rule: one row per company, a shared ATS board blocks import
        rows[1].link_notes = "Roles are on the parent board; filter to this company"
        self.assertEqual(check_entries(rows).findings, [])
        rows[1].link_notes = "parent board"
        self.assertEqual(check_entries(rows).findings, [])

    def test_shared_company_host_is_warning_not_duplicate(self):
        rep = check_entries([E(2, "Teledyne DALSA", "https://www.example-t.test/careers"),
                             E(3, "Teledyne MEMS", "https://www.example-t.test/careers")])
        self.assertEqual(kinds(rep), ["shared_link"])
        self.assertEqual(rep.duplicates, [])

    def test_allow_listed_host_not_flagged(self):
        rep = check_entries([E(2, "Agency A", "https://www.canada.ca/en/a/jobs.html"), E(3, "Agency B", "https://www.canada.ca/en/b/jobs.html")])
        self.assertEqual(rep.findings, [])

    def test_duplicate_group_not_also_reported_as_board(self):
        rep = check_entries([E(2, "Acme", "https://jobs.lever.co/acme"), E(3, "Acme Canada", "https://jobs.lever.co/acme")])
        self.assertEqual(kinds(rep), ["duplicate"])


class Tmp(unittest.TestCase):
    def setUp(self):
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.dir = Path(td.name)
        (self.dir / "data").mkdir()
        self.settings = Settings(root=self.dir)
        self.db = Database(":memory:")
        self.addCleanup(self.db.close)

    def sheet(self, body):
        p = self.dir / "data" / "Companies.csv"
        p.write_text(HEADER + body, encoding="utf-8")
        return p

    def run_cmd(self, fn, **kw):
        ctx = SimpleNamespace(settings=self.settings, db=self.db, args=SimpleNamespace(**kw))
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc = fn(ctx)
        return rc, out.getvalue()


class ImportTests(Tmp):
    DUP = "Acme,https://acme.example/jobs,,yes,\nAcme Canada,https://acme.example/ca,,yes,\nBeta,https://beta.example,,yes,\n"

    def test_refuses_duplicates(self):
        p = self.sheet(self.DUP)
        rc, out = self.run_cmd(cli.cmd_import, file=str(p), allow_duplicates=False)
        self.assertEqual(rc, 2)
        self.assertIn("row 2", out)
        self.assertIn("row 3", out)
        self.assertIn("Also Known As", out)
        self.assertEqual(self.db.list_companies(active_only=False), [])

    def test_allow_duplicates_imports_with_warning(self):
        p = self.sheet(self.DUP)
        rc, out = self.run_cmd(cli.cmd_import, file=str(p), allow_duplicates=True)
        self.assertEqual(rc, 0)
        self.assertIn("WARNING", out)
        self.assertEqual(len(self.db.list_companies(active_only=False)), 3)

    def test_warnings_do_not_block(self):
        p = self.sheet("A One,https://same.example/a,,yes,\nB Two,https://same.example/b,,yes,\n")
        rc, out = self.run_cmd(cli.cmd_import, file=str(p), allow_duplicates=False)
        self.assertEqual(rc, 0)
        self.assertIn("shared link", out)
        self.assertEqual(len(self.db.list_companies(active_only=False)), 2)

    def test_old_db_row_deactivated_when_sheet_alias_carries_it(self):
        self.db.upsert_company(Company(company_id=slugify("Acme Canada"), name="Acme Canada", careers_url="https://acme.example/ca", active=True))
        self.db.upsert_company(Company(company_id="other-co", name="Other Co", careers_url="https://o.example", active=True))
        p = self.sheet("Acme,https://acme.example/jobs,Acme Canada,yes,\nOther Co,https://o.example,,yes,\n")
        rc, out = self.run_cmd(cli.cmd_import, file=str(p), allow_duplicates=False)
        self.assertEqual(rc, 0)
        self.assertIn("Deactivated", out)
        self.assertFalse(self.db.get_company("acme-canada").active)
        self.assertTrue(self.db.get_company("acme").active)
        self.assertTrue(self.db.get_company("other-co").active)
        self.assertEqual(dedupe.db_name_collisions(self.db), [])

    def test_removed_company_without_alias_stays_active(self):
        self.db.upsert_company(Company(company_id="gone", name="Gone Corp", careers_url="https://g.example", active=True))
        p = self.sheet("Acme,https://acme.example/jobs,,yes,\n")
        self.run_cmd(cli.cmd_import, file=str(p), allow_duplicates=False)
        self.assertTrue(self.db.get_company("gone").active)


class CheckCommandTests(Tmp):
    def test_writes_report_csv_and_exit_code(self):
        p = self.sheet("Acme,https://acme.example/jobs,,yes,\nAcme Inc,https://acme.example/x,,yes,\nB,https://s.example/a,,yes,\nC,https://s.example/b,,yes,\n")
        rc, out = self.run_cmd(cli.cmd_companies, csv=str(p))
        self.assertEqual(rc, 2)
        text = (self.dir / "data" / "company_check.csv").read_text()
        self.assertTrue(text.startswith("group_id,kind,company,careers_url,key,suggestion"))
        self.assertIn("duplicate", text)
        self.assertIn("shared_link", text)
        self.assertEqual(dedupe.summary_counts(self.dir / "data" / "company_check.csv"), (1, 1))

    def test_clean_sheet(self):
        p = self.sheet("Acme,https://acme.example/jobs,,yes,\nBeta,https://beta.example,,yes,\n")
        rc, out = self.run_cmd(cli.cmd_companies, csv=str(p))
        self.assertEqual(rc, 0)
        self.assertIn("0 duplicate group", out)

    def test_dashboard_line(self):
        from job_applier import dashboard

        self.assertIsNone(dashboard._company_check(None))
        self.sheet("Acme,https://x.example/a,,yes,\nAcme Ltd,https://y.example,,yes,\n")
        self.run_cmd(cli.cmd_companies, csv=str(self.dir / "data" / "Companies.csv"))
        self.assertEqual(dashboard._company_check(self.dir), (1, 0))


if __name__ == "__main__":
    unittest.main()
