"""Manual-only companies: the static page, the dashboard link, coverage that ignores them, and the import/fetch guards.
Fake data only (Acme, Exampleton). No network, no model."""

from __future__ import annotations

import contextlib
import io
import json
import os
import stat
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from job_applier import cli, dashboard, manual_only
from job_applier.config import IngestSettings, Settings
from job_applier.db import Database
from job_applier.discovery import validate
from job_applier.models import AtsType, Company, LinkStatus, Stage
from job_applier.pipeline import ingest as I
from job_applier.pipeline.liveness import verify_live
from job_applier.sheets.sync import import_companies
from tests.test_pipeline import FakeFetcher, criteria, mkjob

NOW = datetime(2026, 12, 22, 12, 0, tzinfo=timezone.utc)
HEADER = "company,status,location_note,website_or_contact_page,email,note\n"


class Tmp(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self.addCleanup(self._td.cleanup)
        self.dir = Path(self._td.name)
        (self.dir / "data").mkdir()
        self.settings = Settings(root=self.dir)
        self.db = Database(":memory:")
        self.addCleanup(self.db.close)

    def write(self, rel, text):
        p = self.dir / rel
        p.write_text(text, encoding="utf-8")
        return p


class LoadingTests(Tmp):
    def test_missing_file_is_empty(self):
        self.assertEqual(manual_only.load_manual_only(self.dir / "nope.csv"), [])
        self.assertEqual(manual_only.load_removed(None), [])
        self.assertEqual(manual_only.manual_ids(self.settings), set())

    def test_rows_and_ids(self):
        self.write("data/manual_only.csv", HEADER + "Acme Widgets,hires by email,Exampleton,https://acme.example/contact,hr@acme.example,n\n,x,,,,\n")
        rows = manual_only.load_manual_only(self.dir / "data/manual_only.csv")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["email"], "hr@acme.example")
        self.assertEqual(manual_only.manual_ids(self.settings), {"acme-widgets"})

    def test_setting_default(self):
        self.assertEqual(Settings(root=self.dir).paths.manual_only, "data/manual_only.csv")


class PageTests(Tmp):
    def test_render_escapes_and_limits_links(self):
        rows = [{"company": "<b>Acme</b>", "location_note": "Exampleton & co", "website_or_contact_page": "javascript:alert(1)",
                 "email": "hr@acme.example javascript:alert(2) not-an-email", "note": "<script>x</script>"},
                {"company": "Beta", "location_note": "", "website_or_contact_page": "beta.example/contact", "email": "", "note": ""},
                {"company": "Gamma", "location_note": "", "website_or_contact_page": "https://gamma.example/jobs", "email": "", "note": ""}]
        html = dashboard.render_manual_only(rows, [{"company": "Zed <i>", "reason": "no careers link"}], now=NOW)
        self.assertNotIn("<b>Acme", html)
        self.assertNotIn("<script>x", html)
        self.assertIn("&lt;b&gt;Acme&lt;/b&gt;", html)
        self.assertIn('<a href="mailto:hr@acme.example">hr@acme.example</a>', html)
        self.assertNotIn('href="javascript', html)
        self.assertNotIn('href="mailto:javascript', html)
        self.assertIn('href="https://beta.example/contact"', html)
        self.assertIn('href="https://gamma.example/jobs"', html)
        self.assertIn("Removed from the list", html)
        self.assertIn("Zed &lt;i&gt;", html)
        for bad in ("<script", "src=", "@import", "url(", "<link", "<img", "<iframe"):
            self.assertNotIn(bad, html)
        # every href is http(s) or mailto
        import re
        for h in re.findall(r'href="([^"]*)"', html):
            self.assertTrue(h.startswith(("http://", "https://", "mailto:", "index.html")), h)

    def test_removed_table_only_when_given(self):
        html = dashboard.render_manual_only([{"company": "Acme"}], [], now=NOW)
        self.assertNotIn("Removed from the list", html)

    def test_generate_writes_page_0600_and_dashboard_links_to_it(self):
        self.write("data/manual_only.csv", HEADER + "Acme Widgets,hires by email,Exampleton,https://acme.example/contact,hr@acme.example,n\n"
                   "Beta Works,contact page,Exampleton,https://beta.example/contact,,\n")
        self.write("data/removed_companies.csv", "company,reason\nOld Co,no careers link\n")
        path, _ = dashboard.generate(self.db, self.settings, now=NOW)
        page = path.parent / "manual-only.html"
        self.assertTrue(page.is_file())
        self.assertEqual(stat.S_IMODE(os.stat(page).st_mode), 0o600)
        self.assertIn("Old Co", page.read_text())
        index = path.read_text()
        self.assertIn('href="manual-only.html"', index)
        self.assertIn("Manual-only companies (2): no job board, apply by email or contact page", index)

    def test_no_link_when_no_manual_companies(self):
        path, _ = dashboard.generate(self.db, self.settings, now=NOW)
        self.assertNotIn("manual-only.html", path.read_text())
        self.assertFalse((path.parent / "manual-only.html").exists())


class CoverageTests(Tmp):
    def test_inactive_and_manual_only_are_not_failures_or_missing_links(self):
        self.db.upsert_company(Company(company_id="acme", name="Acme", careers_url="https://acme.example/careers", ats_type=AtsType.GREENHOUSE))
        self.db.upsert_company(Company(company_id="gone", name="Gone Inc", careers_url="", active=False, link_status=LinkStatus.STALE))
        self.db.upsert_company(Company(company_id="mailonly", name="Mail Only", careers_url="", link_status=LinkStatus.STALE))
        self.db.upsert_company(Company(company_id="broken", name="Broken Co", careers_url="https://broken.example", link_status=LinkStatus.STALE))
        t = NOW.isoformat()
        for cid in ("acme", "gone", "mailonly", "broken"):
            self.db.record_fetch_run(cid, started_at=t, ok=cid == "acme", job_count=1 if cid == "acme" else 0,
                                     error="" if cid == "acme" else "HTTP 500")
        d = dashboard.collect(self.db, now=NOW, manual_ids={"mailonly"}, manual_rows=[{"company": "Mail Only"}])
        self.assertEqual(d["fetch_failed_names"], ["Broken Co"])
        self.assertEqual(d["no_link_companies"], ["Broken Co"])
        self.assertEqual(d["manual_only_n"], 1)

    def test_summary_lists_skip_excluded_companies(self):
        self.db.upsert_company(Company(company_id="acme", name="Acme"))
        self.db.upsert_company(Company(company_id="gone", name="Gone Inc", active=False))
        self.db.record_fetch_summary(started_at=NOW.isoformat(), scope="all", active=1, attempted=2, ok=0, empty=0, failed=2,
                                     skipped_no_source=0, deferred=0,
                                     detail={"failed": [["gone", "HTTP 500"], ["acme", "HTTP 500"]], "no_source": [["gone", "no URL"]]})
        d = dashboard.collect(self.db, now=NOW)
        self.assertEqual([n for n, _ in d["summary"]["failed"]], ["Acme"])
        self.assertEqual(d["summary"]["no_source"], [])


class ImportGuardTests(Tmp):
    def csv(self, body):
        return self.write("sheet.csv", "Company,Careers URL,Active\n" + body)

    def test_inactive_company_not_reactivated_by_blank_or_missing_url(self):
        self.db.upsert_company(Company(company_id="acme", name="Acme", careers_url="https://acme.example/jobs", active=False))
        self.db.upsert_company(Company(company_id="beta", name="Beta", careers_url="", active=False))
        rep = import_companies(self.db, self.csv("Acme,https://acme.example/jobs,\nBeta,,yes\n"))
        self.assertFalse(self.db.get_company("acme").active)  # blank Active is not an explicit yes
        self.assertFalse(self.db.get_company("beta").active)  # yes, but no careers URL
        self.assertEqual(sorted(rep.kept_inactive), ["Acme", "Beta"])

    def test_explicit_yes_with_url_reactivates(self):
        self.db.upsert_company(Company(company_id="acme", name="Acme", careers_url="", active=False))
        rep = import_companies(self.db, self.csv("Acme,https://acme.example/jobs,yes\n"))
        self.assertTrue(self.db.get_company("acme").active)
        self.assertEqual(rep.kept_inactive, [])

    def test_explicit_no_stays_inactive_and_sheet_without_active_column_keeps_it(self):
        self.db.upsert_company(Company(company_id="acme", name="Acme", careers_url="https://acme.example/jobs", active=False))
        import_companies(self.db, self.csv("Acme,https://acme.example/jobs,no\n"))
        self.assertFalse(self.db.get_company("acme").active)
        p = self.write("s2.csv", "Company,Careers URL\nAcme,https://acme.example/jobs\n")
        import_companies(self.db, p)
        self.assertFalse(self.db.get_company("acme").active)

    def test_active_company_behaviour_is_unchanged(self):
        self.db.upsert_company(Company(company_id="acme", name="Acme", careers_url="https://acme.example/jobs"))
        import_companies(self.db, self.csv("Acme,https://acme.example/jobs,\nNewco,https://newco.example,\n"))
        self.assertTrue(self.db.get_company("acme").active)
        self.assertTrue(self.db.get_company("newco").active)
        import_companies(self.db, self.csv("Acme,https://acme.example/jobs,no\n"))
        self.assertFalse(self.db.get_company("acme").active)  # an explicit no still turns a company off

    def test_manual_only_company_is_kept_inactive_even_when_new_or_active(self):
        self.db.upsert_company(Company(company_id="acme-widgets", name="Acme Widgets", careers_url="https://acme.example"))
        rep = import_companies(self.db, self.csv("Acme Widgets,https://acme.example,yes\nBeta Works,https://beta.example,yes\nOther,https://o.example,\n"),
                               manual_ids={"acme-widgets", "beta-works"})
        self.assertFalse(self.db.get_company("acme-widgets").active)
        self.assertFalse(self.db.get_company("beta-works").active)
        self.assertTrue(self.db.get_company("other").active)
        self.assertEqual(sorted(rep.manual_only), ["Acme Widgets", "Beta Works"])

    def test_cmd_import_prints_one_line_note(self):
        self.write("data/manual_only.csv", HEADER + "Acme Widgets,x,,,,\n")
        sheet = self.csv("Acme Widgets,https://acme.example,yes\n")
        ctx = SimpleNamespace(db=self.db, settings=self.settings, args=SimpleNamespace(file=str(sheet)))
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(cli.cmd_import(ctx), 0)
        self.assertIn("Kept inactive (manual-only", out.getvalue())
        self.assertFalse(self.db.get_company("acme-widgets").active)


class StepGuardTests(Tmp):
    def test_fetch_skips_manual_only_ids_and_inactive(self):
        for cid in ("acme", "mailonly"):
            self.db.upsert_company(Company(company_id=cid, name=cid.title(), ats_type=AtsType.GREENHOUSE))
        self.db.upsert_company(Company(company_id="off", name="Off", ats_type=AtsType.GREENHOUSE, active=False))
        fetcher = FakeFetcher({"acme": [[mkjob(cid="acme")]], "mailonly": [[]], "off": [[]]})
        st = IngestSettings(workers=1, company_timeout_seconds=0, max_run_seconds=0)
        with mock.patch.object(I, "get_fetcher", lambda ats: fetcher):
            rep = I.ingest_all(self.db, object(), criteria(), st, now=NOW, skip_ids={"mailonly"})
        self.assertEqual(fetcher.fetch_calls, ["acme"])
        self.assertEqual(rep.excluded, 1)

    def test_link_validation_skips_manual_only(self):
        self.db.upsert_company(Company(company_id="mailonly", name="Mail Only", careers_url="https://m.example"))

        class Boom:
            def get(self, *a, **k):
                raise AssertionError("no request expected")

        rep = validate.validate_all(self.db, Boom(), None, skip_ids={"mailonly"})
        self.assertEqual((rep.checked, rep.skipped), (0, 1))

    def test_liveness_skips_manual_only_and_inactive(self):
        for cid, active in (("mailonly", True), ("off", False)):
            self.db.upsert_company(Company(company_id=cid, name=cid, ats_type=AtsType.GREENHOUSE, active=active,
                                           ats_config={"token": "x"}))
            j = mkjob(cid=cid)
            self.db.upsert_seen_jobs([j], now=NOW.isoformat())
            self.db.set_stage(j.job_id, Stage.PASSED_FILTER)

        class Boom:
            def get(self, *a, **k):
                raise AssertionError("no request expected")

        rep = verify_live(self.db, Boom(), skip_ids={"mailonly"})
        self.assertEqual(rep.checked, 0)
        self.assertEqual(rep.skipped_inactive, 1)

    def test_skip_ids_combines_manual_and_inactive(self):
        self.write("data/manual_only.csv", HEADER + "Mail Only,x,,,,\n")
        self.db.upsert_company(Company(company_id="off", name="Off", active=False))
        self.db.upsert_company(Company(company_id="acme", name="Acme"))
        self.assertEqual(manual_only.skip_ids(self.db, self.settings), {"mail-only", "off"})


if __name__ == "__main__":
    unittest.main()
