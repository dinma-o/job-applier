"""Add a company: test first, flag duplicates, then save to the sheet and the database. Fakes only; no network, no browser."""

from __future__ import annotations

import time
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import mock

from job_applier import checks
from job_applier.models import AtsType, Company, Criteria, Job
from job_applier.web import pages_add

from .webtest_util import WebBase

CRIT = Criteria(title_include=["engineer"], title_exclude=["senior"])


class FakeFetcher:
    def __init__(self, titles):
        self.titles = titles
        self.seen = []

    def fetch(self, company, http, *, search_terms=None):
        self.seen.append(company)
        return [Job(Job.make_id(company.company_id, "x", str(i)), company.company_id, "x", str(i), t, location="Toronto, ON",
                    url=f"https://example.invalid/{i}", description_text="Python SQL Linux Docker git") for i, t in enumerate(self.titles)]


class Base(WebBase):
    criteria = CRIT

    def setUp(self):
        super().setUp()
        self.settings.paths.companies_source = "data/Companies.csv"
        self.sheet = self.data / "Companies.csv"
        self.settings.paths.manual_only = "data/manual_only.csv"
        self.settings.paths.removed_companies = "data/removed_companies.csv"
        p = mock.patch.object(checks, "resolves_public", return_value=True)  # no DNS in tests
        p.start()
        self.addCleanup(p.stop)

    def write_sheet(self, raw: bytes):
        self.sheet.write_bytes(raw)


class AppendRowTests(Base):
    def test_keeps_bom_crlf_and_every_old_byte_and_makes_one_backup(self):
        old = b"\xef\xbb\xbfCompany,Careers URL,Active,Notes\r\nAcme,https://acme.example,yes,\"a, b\"\r\n"
        self.write_sheet(old)
        ok = checks._append_sheet_row(self.sheet, {"name": "Northwind Labs", "careers_url": "https://jobs.example/northwind",
                                                   "source": "Added in the app", "active": "yes"})
        self.assertTrue(ok)
        new = self.sheet.read_bytes()
        self.assertTrue(new.startswith(old))  # nothing before the new row changed
        self.assertEqual(new[len(old):], b"Northwind Labs,https://jobs.example/northwind,yes,\r\n")
        baks = list(self.data.glob("Companies.csv.bak-before-add-*"))
        self.assertEqual(len(baks), 1)
        self.assertEqual(baks[0].read_bytes(), old)
        checks._append_sheet_row(self.sheet, {"name": "Two", "careers_url": "https://two.example"})
        self.assertEqual(len(list(self.data.glob("Companies.csv.bak-before-add-*"))), 1)  # the first copy is kept

    def test_file_without_final_newline_and_odd_values(self):
        self.write_sheet(b"Company,Careers URL,Notes\nAcme,https://acme.example,x")
        checks._append_sheet_row(self.sheet, {"name": '=HYPERLINK("x")', "careers_url": "https://a.example/?a=1,2"})
        text = self.sheet.read_text()
        self.assertIn("Acme,https://acme.example,x\n", text)
        self.assertIn("'=HYPERLINK", text)  # formula text is neutralised
        self.assertIn('"https://a.example/?a=1,2"', text)

    def test_not_a_csv_or_no_name_column(self):
        x = self.data / "Companies.xlsx"
        x.write_bytes(b"PK")
        self.assertFalse(checks._append_sheet_row(x, {"name": "A", "careers_url": "https://a.example"}))
        self.write_sheet(b"Foo,Bar\n1,2\n")
        self.assertFalse(checks._append_sheet_row(self.sheet, {"name": "A", "careers_url": "https://a.example"}))
        self.assertFalse(checks._append_sheet_row(self.data / "missing.csv", {"name": "A"}))

    def test_sheet_with_extra_columns_stays_aligned(self):
        self.write_sheet(b"Company,Careers URL,Priority,Industry,Source,Active\nAcme,https://acme.example,P1,Energy,List,yes\n")
        checks._append_sheet_row(self.sheet, {"name": "Northwind", "careers_url": "https://n.example", "source": "S", "active": "yes"})
        self.assertTrue(self.sheet.read_text().endswith("Northwind,https://n.example,,,S,yes\n"))


class AddCompanyTests(Base):
    def test_name_rules(self):
        self.assertEqual(checks.clean_name("  Northwind   Labs "), "Northwind Labs")
        for bad in ("", "x", "a" * 81, "Bad\x00Name", None):
            self.assertIsNone(checks.clean_name(bad), bad)
        self.assertEqual(checks.clean_name("Line\nBreak"), "Line Break")  # one line
        for bad in ():
            self.assertIsNone(checks.clean_name(bad), bad)

    def test_saves_to_sheet_and_database_and_detects_the_board(self):
        self.write_sheet(b"Company,Careers URL,Active\nAcme,https://acme.example,yes\n")
        ok, msg, cid, sheet = checks.add_company(self.db, self.settings, "Northwind Labs", "https://boards.greenhouse.io/northwind")
        self.assertEqual((ok, cid, sheet), (True, "northwind-labs", True))
        c = self.db.get_company("northwind-labs")
        self.assertEqual((c.name, c.ats_type, c.ats_config, c.active, c.last_checked), ("Northwind Labs", AtsType.GREENHOUSE, {"token": "northwind"}, True, ""))
        self.assertIn("Northwind Labs,https://boards.greenhouse.io/northwind", self.sheet.read_text())

    def test_xlsx_source_saves_in_the_database_only(self):
        self.settings.paths.companies_source = "data/Companies.xlsx"
        (self.data / "Companies.xlsx").write_bytes(b"PK")
        ok, _, cid, sheet = checks.add_company(self.db, self.settings, "Northwind", "https://n.example/careers")
        self.assertEqual((ok, sheet), (True, False))
        self.assertIsNotNone(self.db.get_company(cid))

    def test_refuses_bad_and_private_links(self):
        for url in ("javascript:alert(1)", "http://127.0.0.1/x", "http://localhost/jobs", "http://169.254.169.254/", "file:///etc/passwd",
                    "http://10.0.0.5/", "https://user:pw@a.example/", ""):
            ok, msg, _, _ = checks.add_company(self.db, self.settings, "Northwind", url)
            self.assertFalse(ok, url)
        self.assertIsNone(self.db.get_company("northwind"))

    def test_private_address_guard_is_the_dns_check(self):
        with mock.patch.object(checks, "resolves_public", return_value=False):
            ok, msg, _, _ = checks.add_company(self.db, self.settings, "Northwind", "https://sneaky.example/jobs")
            self.assertFalse(ok)
            pv = checks.preview_company(self.db, self.settings, CRIT, "Northwind", "https://sneaky.example/jobs",
                                        fetcher_for=lambda a: self.fail("must not fetch"))
            self.assertFalse(pv["ok"])

    def test_duplicates_in_every_list(self):
        self.write_sheet(b"Company,Careers URL\n")
        self.db.upsert_company(Company(company_id="acme", name="Acme Inc", careers_url="https://boards.greenhouse.io/acme"))
        self.db.upsert_company(Company(company_id="oldco", name="OldCo", active=False))
        (self.data / "manual_only.csv").write_text("company,status,location_note,website_or_contact_page,email,note\nEmailOnly,m,,https://e.example,,\n")
        (self.data / "removed_companies.csv").write_text("company,reason\nGoneCo,no jobs\n")
        cases = [("Acme", "https://acme.example", "tracked"), ("Totally New", "https://boards.greenhouse.io/acme", "tracked"),
                 ("OldCo", "https://oldco.example", "stopped"), ("EmailOnly", "https://x.example", "manual"),
                 ("GoneCo", "https://x.example", "removed")]
        for name, url, kind in cases:
            dup = checks.find_duplicate(self.db, self.settings, name, url)
            self.assertEqual(dup and dup["kind"], kind, name)
            ok, msg, _, _ = checks.add_company(self.db, self.settings, name, url)
            self.assertFalse(ok, name)
        self.assertEqual(self.sheet.read_text(), "Company,Careers URL\n")  # nothing written
        self.assertIsNone(checks.find_duplicate(self.db, self.settings, "Brand New", "https://brandnew.example"))


class PreviewTests(Base):
    def test_counts_openings_and_those_that_pass(self):
        f = FakeFetcher(["Software Engineer", "Senior Engineer", "Warehouse Clerk", "Backend Engineer", "Data Engineer"])
        out = checks.preview_company(self.db, self.settings, CRIT, "Northwind", "https://jobs.example/northwind", fetcher_for=lambda a: f, http=object())
        self.assertTrue(out["ok"])
        self.assertEqual((out["found"], out["passing"]), (5, 3))
        self.assertEqual(out["message"], "Found 5 openings, 3 pass your rules.")
        self.assertEqual(len(out["samples"]), 3)
        self.assertEqual(f.seen[0].ats_type, AtsType.UNKNOWN)
        self.assertEqual(f.seen[0].careers_url, "https://jobs.example/northwind")

    def test_uses_the_detected_board(self):
        f = FakeFetcher(["Software Engineer"])
        out = checks.preview_company(self.db, self.settings, CRIT, "Northwind", "https://jobs.lever.co/northwind", fetcher_for=lambda a: f, http=object())
        self.assertEqual((out["ats"], out["message"]), ("lever", "Found 1 opening, 1 pass your rules."))
        self.assertEqual(f.seen[0].ats_config, {"token": "northwind"})

    def test_never_writes(self):
        self.write_sheet(b"Company,Careers URL\n")
        checks.preview_company(self.db, self.settings, CRIT, "Northwind", "https://jobs.example/n", fetcher_for=lambda a: FakeFetcher(["Software Engineer"]), http=object())
        self.assertEqual(self.sheet.read_text(), "Company,Careers URL\n")
        self.assertIsNone(self.db.get_company("northwind"))

    def test_fetch_failure_is_a_plain_sentence(self):
        class Boom:
            def fetch(self, *a, **k):
                raise RuntimeError("HTTP 500 for https://x")
        out = checks.preview_company(self.db, self.settings, CRIT, "Northwind", "https://jobs.example/n", fetcher_for=lambda a: Boom(), http=object())
        self.assertFalse(out["ok"])
        self.assertNotIn("500", out["message"])

    def test_duplicate_is_flagged_without_fetching(self):
        self.db.upsert_company(Company(company_id="acme", name="Acme"))
        out = checks.preview_company(self.db, self.settings, CRIT, "Acme", "https://acme.example", fetcher_for=lambda a: self.fail("fetched"))
        self.assertEqual(out["duplicate"]["kind"], "tracked")
        self.assertIn("already tracked", out["message"])


class AddRoutesTests(Base):
    def setUp(self):
        super().setUp()
        self.token, self.csrf = self.pair()
        self.write_sheet(b"Company,Careers URL,Active\nAcme,https://acme.example,yes\n")
        self.app.previewer = lambda db, settings, crit, name, url: {"ok": True, "found": 4, "passing": 2, "samples": ["Software Engineer"],
                                                                     "message": "Found 4 openings, 2 pass your rules."}

    def preview(self, name="Northwind", url="https://jobs.example/northwind"):
        st, j = self.api("/api/companies/preview", {"name": name, "url": url}, self.token, self.csrf)
        if st != 200 or "id" not in j:
            return st, j
        for _ in range(100):
            s, _, body = self.request("GET", f"/api/companies/preview-status?id={j['id']}", cookie=self.token)
            import json
            res = json.loads(body)
            if res.get("state") == "done":
                return 200, {**res, "id": j["id"]}
            time.sleep(0.05)
        self.fail("test never finished")

    def test_page_renders_and_prefills_escaped(self):
        st, _, body = self.request("GET", '/companies/add?name=%22%3E%3Cscript%3E&url=https%3A%2F%2Fa.example', cookie=self.token)
        html = body.decode()
        self.assertEqual(st, 200)
        self.assertNotIn("<script>", html.replace('<script src', ""))
        self.assertIn("&quot;&gt;&lt;script&gt;", html)
        self.assertIn("/static/add.js", html)
        self.assertEqual(self.request("GET", "/companies/add")[0], 303)

    def test_auth_csrf_and_origin(self):
        body = {"name": "Northwind", "url": "https://jobs.example/n"}
        self.assertEqual(self.api("/api/companies/preview", body, None, None)[0], 401)
        self.assertEqual(self.api("/api/companies/preview", body, self.token, None)[0], 403)
        self.assertEqual(self.api("/api/companies/add", {**body, "test": "x"}, self.token, None)[0], 403)
        st, _, _ = self.request("POST", "/api/companies/preview", json_body=body, cookie=self.token, csrf=self.csrf,
                                headers={"Origin": "https://evil.example"})
        self.assertEqual(st, 403)

    def test_test_then_save(self):
        st, res = self.preview()
        self.assertEqual((st, res["ok"], res["found"], res["passing"]), (200, True, 4, 2))
        with mock.patch.object(checks, "start_check", return_value=(True, "")) as sc:
            st, j = self.api("/api/companies/add", {"name": "Northwind", "url": "https://jobs.example/northwind", "test": res["id"]}, self.token, self.csrf)
        self.assertEqual((st, j["ok"], j["sheet"], j["started"]), (200, True, True, True))
        sc.assert_called_once_with(self.settings, "retry", ["northwind"])  # read first in the next check
        self.assertIsNotNone(self.db.get_company("northwind"))
        self.assertIn("Northwind,https://jobs.example/northwind", self.sheet.read_text())
        self.assertIn(" company_add ", (self.data / "web_audit.log").read_text())

    def test_save_needs_a_successful_test_of_the_same_name_and_link(self):
        for test in ("", "nope"):
            st, j = self.api("/api/companies/add", {"name": "Northwind", "url": "https://jobs.example/northwind", "test": test}, self.token, self.csrf)
            self.assertEqual(st, 409)
            self.assertIn("Check the link first", j["message"])
        st, res = self.preview()
        for name, url in (("Other Name", "https://jobs.example/northwind"), ("Northwind", "https://jobs.example/different")):
            st, j = self.api("/api/companies/add", {"name": name, "url": url, "test": res["id"]}, self.token, self.csrf)
            self.assertEqual(st, 409)
        self.assertIsNone(self.db.get_company("northwind"))
        self.assertEqual(self.sheet.read_text(), "Company,Careers URL,Active\nAcme,https://acme.example,yes\n")

    def test_failed_test_cannot_be_saved(self):
        self.app.previewer = lambda *a: {"ok": False, "message": "The app could not read that page. Check the link and try again."}
        st, res = self.preview()
        self.assertFalse(res["ok"])
        st, j = self.api("/api/companies/add", {"name": "Northwind", "url": "https://jobs.example/northwind", "test": res["id"]}, self.token, self.csrf)
        self.assertEqual(st, 409)

    def test_duplicate_answers_at_once_and_bad_input_is_plain(self):
        st, j = self.api("/api/companies/preview", {"name": "Acme", "url": "https://acme.example"}, self.token, self.csrf)
        self.db.upsert_company(Company(company_id="acme", name="Acme"))
        st, j = self.api("/api/companies/preview", {"name": "Acme", "url": "https://acme.example"}, self.token, self.csrf)
        self.assertEqual((st, j["duplicate"]), (200, "tracked"))
        st, j = self.api("/api/companies/preview", {"name": "x", "url": "https://a.example"}, self.token, self.csrf)
        self.assertEqual(st, 400)
        self.assertIn("company name", j["message"])
        for url in ("javascript:alert(1)", "http://127.0.0.1:8765/", "http://192.168.1.1/"):
            st, j = self.api("/api/companies/preview", {"name": "Northwind", "url": url}, self.token, self.csrf)
            self.assertEqual(st, 400, url)
            self.assertIn("web address", j["message"])

    def test_private_dns_answer_is_refused_at_the_door(self):
        with mock.patch.object(checks, "resolves_public", return_value=False):
            st, j = self.api("/api/companies/preview", {"name": "Northwind", "url": "https://rebind.example/"}, self.token, self.csrf)
        self.assertEqual(st, 400)

    def test_name_is_length_limited(self):
        st, j = self.api("/api/companies/preview", {"name": "N" * 200, "url": "https://a.example"}, self.token, self.csrf)
        self.assertEqual(st, 400)

    def test_page_text_has_input_limit(self):
        html = pages_add.add_page("Z" * 500, "", csrf="c")
        self.assertIn('maxlength="80"', html)
        self.assertNotIn("Z" * 81, html)


if __name__ == "__main__":
    unittest.main()


class SheetDuplicateTests(Base):
    def test_a_company_only_on_the_sheet_is_a_duplicate(self):
        self.write_sheet(b"Company,Careers URL,Active\nNorthwind Labs,https://n.example,yes\n")
        dup = checks.find_duplicate(self.db, self.settings, "Northwind Labs Inc", "https://other.example")
        self.assertEqual(dup["kind"], "tracked")
        ok, msg, _, _ = checks.add_company(self.db, self.settings, "Northwind Labs", "https://other.example")
        self.assertFalse(ok)
        self.assertEqual(self.sheet.read_text().count("Northwind"), 1)
