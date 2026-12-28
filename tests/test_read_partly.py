"""'Read partly' companies (a fetch that returned only part of the list) and the 'Open careers page' link on every
company row of the Not checked list. No network."""

from __future__ import annotations

import re
import unittest

from job_applier import checks
from job_applier.fetchers.base import FetchResult
from job_applier.models import Company, LinkStatus
from job_applier.web import views

from .test_checks import WebChecksBase
from .test_fetch_coverage import RunBase
from .test_pipeline import FakeFetcher, mkjob

LINK = re.compile(r'<a class="ocp" href="([^"]*)" target="_blank" rel="noopener noreferrer">Open careers page</a>')


class PartialIsPersistedTests(RunBase):
    def test_partial_fetch_is_stored_with_count_and_reason(self):
        for cid in ("cutco", "fullco"):
            self.add(cid)
        jobs = [mkjob("Backend Engineer", cid="cutco"), mkjob("Data Engineer", cid="cutco")]
        fetcher = FakeFetcher({"cutco": [FetchResult(jobs, partial=True, note="page cap 20 reached")],
                               "fullco": [FetchResult([mkjob("Backend Engineer", cid="fullco")])]})
        rep = self.run_ingest(fetcher)
        q = "SELECT status, message, partial, jobs, detail FROM fetch_company_results WHERE run_id = ? AND company_id = ?"
        cut = tuple(self.db.conn.execute(q, (rep.summary_id, "cutco")).fetchone())
        self.assertEqual(cut, ("ok", "page limit", 1, 2, "page cap 20 reached"))
        full = tuple(self.db.conn.execute(q, (rep.summary_id, "fullco")).fetchone())
        self.assertEqual((full[0], full[2]), ("ok", 0))
        st = checks.status(self.db)
        self.assertEqual([p["id"] for p in st["partial"]], ["cutco"])
        self.assertEqual(st["partial"][0]["jobs"], 2)

    def test_old_six_column_rows_still_record(self):
        self.add("oldco")
        sid = self.db.record_fetch_summary(started_at="2026-12-25T10:00:00+00:00", scope="all", active=1, attempted=1, ok=1,
                                           empty=0, failed=0, skipped_no_source=0, deferred=0, detail={})
        self.db.record_company_results(sid, [("oldco", "ok", "", "", 0, "")])
        r = self.db.conn.execute("SELECT partial, jobs FROM fetch_company_results").fetchone()
        self.assertEqual((r[0], r[1]), (0, 0))

    def test_reasons_in_plain_words(self):
        self.assertEqual(checks.partial_reason("HTTP 429 after retries"), "rate limited")
        self.assertEqual(checks.partial_reason("page cap (20) hit"), "page limit")
        self.assertEqual(checks.partial_reason("page 3 failed: boom"), "a page failed to load")
        self.assertEqual(checks.partial_reason("canada facet"), "the site gave only part of the list")


class ReadPartlyPageTests(WebChecksBase):
    def seed(self, rows):
        sid = self.db.record_fetch_summary(started_at="2026-12-25T10:00:00+00:00", scope="all", active=5, attempted=4, ok=0,
                                           empty=0, failed=0, skipped_no_source=0, deferred=0, detail={})
        self.db.record_company_results(sid, rows)

    def test_partial_listed_with_count_reason_link_and_retry(self):
        self.db.upsert_company(Company(company_id="partlyco", name="Partlyco", careers_url="https://careers.partlyco.example/jobs"))
        self.seed([("partlyco", "ok", "", "rate limited", 0, "429", 1, 42), ("okco", "ok", "", "", 0, "")])
        _, html = self.get("/needs")
        self.assertIn("Read partly · 1", html)
        self.assertIn("42 jobs read, list cut short · rate limited", html)
        sect = html[html.index('id="partly"'):]
        self.assertIn('data-retry="partlyco"', sect)
        self.assertIn('href="https://careers.partlyco.example/jobs"', sect)
        _, other = self.get("/applications")
        self.assertIn("1 read partly", other)

    def test_full_fetch_is_not_listed(self):
        self.seed([("okco", "ok", "", "", 0, "", 0, 30), ("kinaxis", "ok", "", "", 0, "")])
        _, html = self.get("/needs")
        self.assertNotIn("Read partly", html)
        self.assertNotIn("read partly", html)

    def test_bot_blocked_is_never_listed(self):
        self.db.upsert_company(Company(company_id="walled", name="Walledco", careers_url="https://walled.example/jobs",
                                       link_status=LinkStatus.BOT_BLOCKED))
        self.seed([("walled", "ok", "", "rate limited", 0, "429", 1, 10)])
        _, html = self.get("/needs")
        self.assertNotIn("Walledco", html)
        self.assertEqual(checks.status(self.db)["partial_n"], 0)

    def test_every_row_with_a_url_has_the_safe_link_and_a_row_without_has_none(self):
        self.db.upsert_company(Company(company_id="nourl", name="Nourlco", careers_url=""))
        self.db.upsert_company(Company(company_id="badurl", name="Badurlco", careers_url="javascript:alert(1)"))
        self.db.upsert_company(Company(company_id="partlyco", name="Partlyco", careers_url="https://careers.partlyco.example/jobs"))
        self.seed([("kinaxis", "failed", "need_link", checks.R_GONE, 0, ""), ("honeywell", "failed", "retry", checks.R_SLOW, 0, ""),
                   ("emera", "not_checked", "retry", checks.R_STOPPED, 0, ""), ("nourl", "failed", "retry", checks.R_SLOW, 0, ""),
                   ("badurl", "failed", "retry", checks.R_SLOW, 0, ""), ("partlyco", "ok", "", "page limit", 0, "", 1, 5)])
        _, html = self.get("/needs")
        links = LINK.findall(html)
        # Kinaxis, Honeywell, Emera and Partlyco (all in the base fixture or seeded with https URLs)
        self.assertEqual(sorted(links), sorted(["https://old.example/x"] * 3 + ["https://careers.partlyco.example/jobs"]))
        self.assertNotIn("javascript:", html)
        for name in ("Nourlco", "Badurlco"):
            i = html.index(name)
            row = html[i:html.index("</div>", i)]
            self.assertNotIn("Open careers page", row)
        self.assertIn('target="_blank"', html)
        self.assertIn("Retry all", html)
        self.assertIn("Fix link", html)

    def test_link_helper_only_accepts_http(self):
        self.assertEqual(views._careers_link({"url": ""}), "")
        self.assertEqual(views._careers_link({"url": "ftp://x.example"}), "")
        self.assertIn("noopener noreferrer", views._careers_link({"url": "https://a.example/b?c=1&d=2"}))


if __name__ == "__main__":
    unittest.main()
