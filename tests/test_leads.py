"""Lead importer: parsing, suggestions, safety. Made-up companies only; no network (fetch is injected)."""

from __future__ import annotations

import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from job_applier import cli
from job_applier.config import LeadsSettings, Settings
from job_applier.db import Database
from job_applier.leads import parse, sources, suggest
from job_applier.models import AtsType, Company
from job_applier.sheets.dedupe import name_key
from tests.test_pipeline import criteria

FIX = Path(__file__).resolve().parent / "fixtures" / "leads"
SRC = "https://raw.githubusercontent.com/ExampleOrg/example-list/dev/README.md"
NOW = datetime(2026, 12, 26, 12, 0, tzinfo=timezone.utc)
CRIT = dict(title_include=["software", "developer", "engineer"], title_exclude=["senior", "staff"],
            locations_include=["Canada", "Toronto", "Ottawa", "Montreal", "Vancouver", "Calgary", "Waterloo"])


def fx(name: str) -> str:
    return (FIX / name).read_text(encoding="utf-8")


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        (self.root / "data").mkdir()
        self.db = Database(self.root / "data" / "jobs.db")
        self.addCleanup(self.db.close)
        self.settings = Settings(root=self.root, leads=LeadsSettings(enabled=True, sources=[SRC]))
        self.crit = criteria(**CRIT)
        self.calls: list[str] = []

    def fetcher(self, text):
        def fetch(url):
            self.calls.append(url)
            return text
        return fetch

    def companies_dump(self):
        return [tuple(r) for r in self.db.conn.execute("SELECT * FROM companies ORDER BY company_id")]


class ParseTests(unittest.TestCase):
    def test_layout_company_role_location(self):
        rows = parse.parse_leads(fx("pipe_company_role_location.md"))
        self.assertEqual(rows[0]["company"], "Acme Widgets")
        self.assertEqual(rows[0]["role"], "New Grad Software Engineer")
        self.assertEqual(rows[0]["location"], "Toronto, ON")
        self.assertEqual(rows[0]["apply_url"], "https://boards.greenhouse.io/acmewidgets/jobs/1")  # not the Simplify link
        self.assertEqual(rows[1]["company"], "Acme Widgets")  # the arrow row continues the company above
        self.assertEqual(rows[1]["location"], "Montreal, QC")

    def test_closed_row_is_marked(self):
        rows = {r["company"]: r for r in parse.parse_leads(fx("pipe_company_role_location.md"))}
        self.assertTrue(rows["Closedco"]["closed"])
        self.assertFalse(rows["Boxco"]["closed"])

    def test_layout_company_location_role(self):
        rows = parse.parse_leads(fx("pipe_company_location_role.md"))
        self.assertEqual([r["company"] for r in rows], ["Pinecorp", "Pinecorp", "Oakltd"])
        self.assertEqual(rows[0]["role"], "Software Developer New Grad")
        self.assertEqual(rows[1]["location"], "Calgary, AB")
        self.assertEqual(rows[0]["apply_url"], "https://pinecorp.example/careers/dev")

    def test_layout_html_table(self):
        rows = parse.parse_leads(fx("html_table.md"))
        self.assertEqual([r["company"] for r in rows], ["Mapleware", "Mapleware", "Shutco"])
        self.assertEqual(rows[0]["location"], "Toronto, ON, Waterloo, ON")
        self.assertEqual(rows[0]["apply_url"], "https://jobs.ashbyhq.com/mapleware/abc")
        self.assertIn("Toronto, ON", rows[1]["location"])
        self.assertTrue(rows[2]["closed"])

    def test_badge_image_link_uses_outer_target(self):
        rows = parse.parse_leads(fx("badge_apply.md"))
        self.assertEqual([r["apply_url"] for r in rows],
                         ["https://jobs.lever.co/birchsoft/1?utm=x", "https://cedarlabs.example/careers/2"])
        self.assertEqual(rows[0]["company"], "Birchsoft")

    def test_legend_table_is_skipped(self):
        rows = parse.parse_leads(fx("legend_then_jobs.md"))
        self.assertEqual([r["company"] for r in rows], ["Willowworks", "Elmcorp"])
        self.assertTrue(rows[1]["closed"])

    def test_garbage_gives_no_rows(self):
        self.assertEqual(parse.parse_leads("nothing here\n| a | b |\n"), [])
        self.assertEqual(parse.parse_leads(""), [])

    def test_row_cap(self):
        body = "".join(f"| Co{i} | Software Engineer | Toronto, ON | [Apply](https://co{i}.example/j) |\n" for i in range(50))
        text = "| Company | Role | Location | Link |\n|---|---|---|---|\n" + body
        self.assertEqual(len(parse.parse_leads(text, max_rows=10)), 10)

    def test_malicious_rows(self):
        text = ("| Company | Role | Location | Link |\n|---|---|---|---|\n"
                f"| {'A' * 10000} | Software Engineer | Toronto, ON | [Apply](https://big.example/j) |\n"
                "| <script>alert(1)</script>Evilco<img src=x onerror=alert(2)> | Software Engineer | Toronto, ON | [Apply](javascript:alert(1)) |\n"
                "| Localco | Software Engineer | Toronto, ON | [Apply](http://127.0.0.1/admin) |\n")
        rows = parse.parse_leads(text)
        self.assertEqual([r["company"] for r in rows], ["alert(1)Evilco", "Localco"])  # the 10 kB name is rejected
        for r in rows:
            self.assertNotIn("<", r["company"] + r["role"] + r["location"])
        got = suggest.build_suggestions(rows, criteria(**CRIT), known_names=set(), known_boards=set(),
                                        dismissed=set(), source="x")
        self.assertEqual(got, [])  # javascript: and loopback links are never accepted


class SourceTests(unittest.TestCase):
    def test_allowlist(self):
        self.assertTrue(sources.source_allowed(SRC))
        self.assertTrue(sources.source_allowed("https://api.github.com/repos/o/r/contents/README.md"))
        for bad in ("http://raw.githubusercontent.com/o/r/dev/R.md", "https://example.com/r.md",
                    "https://raw.githubusercontent.com.evil.example/r.md", "https://u" + chr(64) + "raw.githubusercontent.com/r.md",
                    "https://raw.githubusercontent.com:8443/r.md", "file:///etc/passwd", ""):
            self.assertFalse(sources.source_allowed(bad), bad)

    def test_disallowed_host_is_not_fetched(self):
        calls = []
        self.assertIsNone(sources.fetch_source("https://example.com/x.md", fetch=lambda u: calls.append(u) or "x"))
        self.assertEqual(calls, [])

    def test_oversize_is_dropped(self):
        self.assertIsNone(sources.fetch_source(SRC, fetch=lambda u: "x" * (sources.MAX_BYTES + 1)))

    def test_failure_is_quiet(self):
        def boom(u):
            raise OSError("down")
        self.assertIsNone(sources.fetch_source(SRC, fetch=boom))

    def test_label(self):
        self.assertEqual(sources.source_label(SRC), "ExampleOrg/example-list")


class SuggestTests(Base):
    def fetch(self, name="pipe_company_role_location.md", **kw):
        return suggest.fetch_leads(self.db, self.settings, self.crit, fetch=self.fetcher(fx(name)), now=NOW, **kw)

    def add_known(self):
        self.db.upsert_company(Company(company_id="knownco", name="Knownco", careers_url="https://jobs.lever.co/knownco"))
        (self.root / "data" / "removed_companies.csv").write_text("company,reason\nRemovedco,no\n")
        (self.root / "data" / "manual_only.csv").write_text(
            "company,status,location_note,website_or_contact_page,email,note\nManualco,manual only,,,,\n")

    def test_disabled_by_default_and_no_network(self):
        self.assertFalse(LeadsSettings().enabled)
        self.assertEqual(LeadsSettings().sources, [])
        self.assertFalse(LeadsSettings().weekly)
        s = Settings(root=self.root)
        r = suggest.fetch_leads(self.db, s, self.crit, fetch=self.fetcher("x"))
        self.assertFalse(r["enabled"])
        self.assertEqual(self.calls, [])
        self.assertEqual(self.db.lead_suggestions(), [])

    def test_canada_filter_title_filter_and_closed(self):
        self.add_known()
        self.fetch()
        names = {s["name"]: s for s in self.db.lead_suggestions()}
        self.assertEqual(set(names), {"Acme Widgets"})  # Boxco is Seattle, Closedco closed, Salesco senior
        a = names["Acme Widgets"]
        self.assertEqual(a["role_count"], 2)
        self.assertEqual(a["ats"], "greenhouse")
        self.assertIn("2 Canada roles", a["reason"])
        self.assertEqual(a["source"], "ExampleOrg/example-list")
        self.assertEqual(len(a["sample"]), 2)
        self.assertEqual(self.calls, [SRC])  # exactly one request per source

    def test_dedupe_against_known_removed_manual(self):
        self.add_known()
        self.fetch()
        keys = {s["name_key"] for s in self.db.lead_suggestions()}
        for n in ("Knownco", "Removedco", "Manualco"):
            self.assertNotIn(name_key(n), keys)

    def test_known_board_is_dropped_even_under_another_name(self):
        self.db.upsert_company(Company(company_id="acme", name="Acme Holdings", careers_url="https://boards.greenhouse.io/acmewidgets"))
        self.add_known()
        self.fetch()
        self.assertEqual(self.db.lead_suggestions(), [])

    def _one(self, name, url):
        rows = [{"company": name, "role": "Software Engineer", "location": "Toronto, ON", "apply_url": url, "closed": False}]
        names, boards = suggest.known_keys(self.db, self.settings)
        return suggest.build_suggestions(rows, self.crit, known_names=names, known_boards=boards,
                                         dismissed=set(), source="x")

    def test_parenthetical_name_matches(self):
        self.db.upsert_company(Company(company_id="zq", name="Zorbex (Quillfast Holdings)"))
        self.assertEqual(self._one("Quillfast", "https://quillfast.example/j"), [])
        self.assertEqual(self._one("Zorbex", "https://zorbex.example/j"), [])
        self.assertEqual(len(self._one("Other Co", "https://other.example/j")), 1)

    def test_acronym_aliases_match(self):
        self.db.upsert_company(Company(company_id="rbc", name="RBC (Royal Bank of Canada)"))
        self.db.upsert_company(Company(company_id="bmo", name="BMO Financial Group"))
        self.db.upsert_company(Company(company_id="nb", name="National Bank of Canada"))
        for lead in ("Royal Bank of Canada", "RBC", "Bank of Montreal", "BMO", "Banque Nationale", "NBC"):
            self.assertEqual(self._one(lead, "https://x.example/j"), [], lead)
        self.assertEqual(len(self._one("TD", "https://x.example/j")), 1)  # not tracked, so still suggested

    def test_board_slug_matches_company_domain_and_ats_config(self):
        self.db.upsert_company(Company(company_id="fy", name="Fenwick Yard", careers_url="https://careers.fenwickyard.example/ca"))
        self.db.upsert_company(Company(company_id="gl", name="Glimmer Works", ats_type=AtsType.WORKDAY,
                                       ats_config={"host": "glim.wd3.myworkdayjobs.com", "tenant": "glim", "site": "GlimCareers"}))
        self.db.upsert_company(Company(company_id="hk", name="Hawk Kite", ats_type=AtsType.GREENHOUSE, ats_config={"token": "hawkkite"}))
        self.assertEqual(self._one("Fenwick Yard Software", "https://boards.greenhouse.io/fenwickyard/jobs/1"), [])
        self.assertEqual(self._one("Glim Inc Parent", "https://glim.wd3.myworkdayjobs.com/en-US/GlimCareers/job/1"), [])
        self.assertEqual(self._one("HK Labs", "https://jobs.lever.co/hawkkite/1"), [])
        self.assertEqual(len(self._one("Newco", "https://jobs.lever.co/newco/1")), 1)

    def test_other_layouts_end_to_end(self):
        self.fetch("pipe_company_location_role.md")
        self.assertEqual([s["name"] for s in self.db.lead_suggestions()], ["Pinecorp"])  # Oakltd is London UK
        self.fetch("html_table.md")
        self.assertEqual([(s["name"], s["ats"]) for s in self.db.lead_suggestions()], [("Mapleware", "ashby")])

    def test_dismiss_persists_across_fetches(self):
        self.add_known()
        self.fetch()
        self.db.dismiss_lead(name_key("Acme Widgets"))
        self.assertEqual(self.db.lead_suggestions(), [])
        self.fetch()
        self.fetch()
        self.assertEqual(self.db.lead_suggestions(), [])
        self.assertIn(name_key("Acme Widgets"), self.db.dismissed_leads())

    def test_empty_source_keeps_old_suggestions(self):
        self.fetch()
        self.fetch("pipe_company_location_role.md")  # replaced
        r = suggest.fetch_leads(self.db, self.settings, self.crit, fetch=self.fetcher("moved to a new format"), now=NOW)
        self.assertEqual(r["suggested"], 0)
        self.assertEqual([s["name"] for s in self.db.lead_suggestions()], ["Pinecorp"])

    def test_never_writes_companies_or_sheet(self):
        self.add_known()
        sheet = self.root / "Companies.csv"
        sheet.write_text("Company,Careers\nKeepme,https://keep.example\n")
        before_sheet, before_db = sheet.read_text(), self.companies_dump()
        self.fetch()
        self.fetch("html_table.md")
        self.assertEqual(sheet.read_text(), before_sheet)
        self.assertEqual(self.companies_dump(), before_db)
        self.assertEqual(len(before_db), 1)

    def test_cli_dismiss_name(self):
        self.add_known()
        self.fetch()
        ctx = type("C", (), {})()
        ctx.db, ctx.settings = self.db, self.settings
        ctx.args = type("A", (), {"leads_cmd": "dismiss", "name": "ACME widgets"})()
        self.assertEqual(cli.cmd_leads(ctx), 0)
        self.assertEqual(self.db.lead_suggestions(), [])


class WeeklyTests(Base):
    def run_weekly(self, now, settings=None):
        return suggest.weekly_run(self.db, settings or self.settings, lambda: self.crit,
                                  fetch=self.fetcher(fx("pipe_company_role_location.md")), now=now)

    def test_weekly_off_means_no_request(self):
        self.settings.leads.weekly = False
        self.assertEqual(self.run_weekly(NOW), "")
        self.assertEqual(self.calls, [])

    def test_weekly_runs_once_a_week(self):
        self.settings.leads.weekly = True
        self.assertIn("suggestions", self.run_weekly(NOW))
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(self.run_weekly(NOW + timedelta(days=3)), "")
        self.assertEqual(len(self.calls), 1)
        self.assertIn("suggestions", self.run_weekly(NOW + timedelta(days=8)))
        self.assertEqual(len(self.calls), 2)

    def test_weekly_never_raises(self):
        self.settings.leads.weekly = True

        def bad():
            raise RuntimeError("broken criteria")
        self.assertEqual(suggest.weekly_run(self.db, self.settings, bad, now=NOW), "")


if __name__ == "__main__":
    unittest.main()
