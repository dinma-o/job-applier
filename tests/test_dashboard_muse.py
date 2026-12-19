"""Dashboard sections that mirror the Muse board: counted live roles, deadlines, provisional, coverage, link coverage,
and the rule that gone roles appear nowhere. Fake data only (Acme, Exampleton)."""

from __future__ import annotations

import re
import unittest
from datetime import datetime, timedelta, timezone

from job_applier import dashboard
from job_applier.db import Database
from job_applier.models import Company, Criteria, Job, Stage, Tier

NOW = datetime(2026, 12, 19, 15, 0, tzinfo=timezone.utc)
CRIT = Criteria(locations_include=["canada"])


def iso(dt: datetime) -> str:
    return dt.replace(microsecond=0).isoformat()


class Base(unittest.TestCase):
    def setUp(self):
        self.db = Database(":memory:")
        self.addCleanup(self.db.close)
        self.db.upsert_company(Company(company_id="acme", name="Acme", careers_url="https://careers.acme.example/"))
        self.n = 0

    def add(self, title="Software Engineer", *, cid="acme", location="Toronto, Canada", desc="We build things.",
            stage=Stage.PASSED_FILTER, tier=None, pct=None, url=None, posted="2026-10-05", closes="", is_open=True,
            employment_type="", apply_url=""):
        self.n += 1
        url = f"https://careers.acme.example/jobs/{self.n}" if url is None else url
        j = Job(Job.make_id(cid, "greenhouse", str(self.n)), cid, "greenhouse", str(self.n), title, location=location,
                url=url, apply_url=apply_url, posted_at=posted, description_text=desc, closes_at=closes,
                employment_type=employment_type)
        self.db.upsert_seen_jobs([j], now=iso(NOW - timedelta(minutes=10)))
        self.db.conn.execute("UPDATE jobs SET stage=?, tier=?, match_pct=?, is_open=? WHERE job_id=?",
                             (stage.value, tier.value if tier else None, pct, int(is_open), j.job_id))
        self.db.conn.commit()
        return j

    def fetch(self, cid="acme", ok=True, error="", at=None):
        self.db.record_fetch_run(cid, started_at=iso(at or NOW - timedelta(minutes=30)), ok=ok, job_count=3, error=error)
        self.db.conn.execute("UPDATE fetch_runs SET finished_at = started_at")
        self.db.conn.commit()

    def page(self):
        return dashboard.build_dashboard_html(self.db, now=NOW, criteria=CRIT)

    def html(self):
        return self.page()[0]

    def section(self, h, sid):
        return h.split(f'id="{sid}"')[1].split("</section>")[0]


class CountedRolesTests(Base):
    def test_role_shows_company_title_link_location_date_years_tier_flags(self):
        self.fetch()
        self.add("Backend Engineer", desc="2-3 years of experience with Python. Security clearance required.",
                 stage=Stage.SCORED, tier=Tier.FIT, pct=0.82, posted="2026-09-14T08:00:00Z")
        sec = self.section(self.html(), "counted")
        self.assertIn("Acme", sec)
        self.assertIn('href="https://careers.acme.example/jobs/1"', sec)
        self.assertIn("Backend Engineer", sec)
        self.assertIn("Toronto, Canada", sec)
        self.assertIn("2026-09-14", sec)
        self.assertRegex(sec, r"2-3 years")
        self.assertIn("FIT", sec)
        self.assertIn("82%", sec)
        self.assertIn("clearance", sec)

    def test_missing_date_and_years_are_labelled_not_guessed(self):
        self.fetch()
        self.add("Data Engineer", posted="")
        sec = self.section(self.html(), "counted")
        self.assertIn("date: n/a", sec)
        self.assertIn("years not stated", sec)
        self.assertIn("not scored", sec)

    def test_no_cap_every_role_listed(self):
        self.fetch()
        for i in range(120):
            self.add(f"Engineer Number {i}")
        h = self.html()
        self.assertEqual(h.count("<tr><td>Acme</td>"), 120)
        self.assertIn("120 counted live roles", h)
        self.assertIn("All counted live roles (120)", h)

    def test_tier_then_score_order(self):
        self.fetch()
        self.add("Plain Role")
        self.add("Stretch High", stage=Stage.SCORED, tier=Tier.STRETCH, pct=0.95)
        self.add("Fit Low", stage=Stage.SCORED, tier=Tier.FIT, pct=0.60)
        self.add("Fit High", stage=Stage.SCORED, tier=Tier.FIT, pct=0.90)
        sec = self.section(self.html(), "counted")
        order = [sec.index(x) for x in ("Fit High", "Fit Low", "Stretch High", "Plain Role")]
        self.assertEqual(order, sorted(order))

    def test_filter_box_and_sortable_columns_without_external_resources(self):
        self.fetch()
        self.add()
        h = self.html()
        self.assertIn('id="rolefilter"', h)
        self.assertEqual(h.count("<script>"), 1)
        self.assertNotRegex(h, r"<script[^>]*src=")
        self.assertNotRegex(h, r"https?://[^\"' ]*\.(js|css)")
        self.assertNotIn("<link", h)

    def test_not_counted_when_location_unconfirmed_foreign_or_no_description_or_other_stage(self):
        self.fetch()
        self.add("Counted One")
        self.add("Foreign One", location="Berlin, Germany")
        self.add("No Location", location="")
        self.add("Placeholder", location="2 Locations")
        self.add("No Text", desc="")
        self.add("Rejected", stage=Stage.FILTERED_OUT)
        self.add("Provisional Stage", stage=Stage.PROVISIONAL, location="")
        h = self.html()
        counted = self.section(h, "counted")
        self.assertIn("Counted One", counted)
        for t in ("Foreign One", "No Location", "Placeholder", "No Text", "Rejected", "Provisional Stage"):
            self.assertNotIn(t, counted)
        self.assertIn("1 counted live role,", h)
        d = dashboard.collect(self.db, now=NOW, criteria=CRIT)
        self.assertEqual(d["counted"], 1)
        self.assertEqual(d["no_description"], 1)

    def test_unconfirmed_section_lists_provisional_and_is_not_counted(self):
        self.fetch()
        self.add("Mystery Role", location="", stage=Stage.PROVISIONAL)
        self.add("Two Places", location="2 Locations")
        h = self.html()
        sec = self.section(h, "unconfirmed")
        self.assertIn("Mystery Role", sec)
        self.assertIn("location n/a", sec)
        self.assertIn("Two Places", sec)
        self.assertIn("Location unconfirmed — not counted (2)", h)
        self.assertIn("0 counted live roles", h)
        self.assertEqual(dashboard.collect(self.db, now=NOW, criteria=CRIT)["counted"], 0)


class GoneRolesAppearNowhere(Base):
    def test_closed_role_is_absent_everywhere_including_counts(self):
        self.fetch()
        self.add("Live Role", stage=Stage.SCORED, tier=Tier.FIT, pct=0.9, closes="2026-12-21")
        gone = self.add("Vanished Role Zed", stage=Stage.SCORED, tier=Tier.FIT, pct=0.99, closes="2026-12-20",
                        is_open=False)
        self.db.conn.execute("UPDATE jobs SET closed_at=? WHERE job_id=?", (iso(NOW - timedelta(minutes=5)), gone.job_id))
        self.db.set_queue(gone.job_id, "needs_human", reason="login")
        self.db.conn.commit()
        h = self.html()
        self.assertNotIn("Vanished Role Zed", h)
        self.assertIn("1 counted live role,", h)
        self.assertIn("All counted live roles (1)", h)
        self.assertNotIn("Needs you now", h)
        low = h.lower()
        for word in ("closed", "filled", "expired", "no longer accepting"):
            self.assertNotIn(word, low)
        self.assertEqual(dashboard.collect(self.db, now=NOW, criteria=CRIT)["need_you"], 0)

    def test_words_never_leak_from_logs(self):
        self.fetch(ok=False, error="connection closed by peer")
        self.fetch(cid="acme", ok=False, error="offer expired and the posting was filled")
        low = self.html().lower()
        for word in ("closed", "filled", "expired"):
            self.assertNotIn(word, low)

    def test_queue_rows_hidden_for_skipped_filtered_out_and_closed(self):
        self.fetch()
        keep = self.add("Keep Me", stage=Stage.SHORTLISTED)
        skipped = self.add("Skipped Row", stage=Stage.SHORTLISTED)
        filt = self.add("Filtered Row", stage=Stage.SHORTLISTED)
        gone = self.add("Gone Row", stage=Stage.SHORTLISTED, is_open=False)
        failed_closed = self.add("Failed Closed Row", stage=Stage.SHORTLISTED)
        self.db.set_queue(keep.job_id, "needs_human", reason="captcha")
        self.db.set_queue(skipped.job_id, "skipped", reason="")
        self.db.set_queue(filt.job_id, "needs_human", reason="login")
        self.db.set_queue(gone.job_id, "needs_human", reason="login")
        self.db.set_queue(failed_closed.job_id, "failed", reason="closed")
        self.db.set_stage(filt.job_id, Stage.FILTERED_OUT, filter_reason="requires more than 3 years")
        h = self.html()
        needs = self.section(h, "needs")
        self.assertIn("Keep Me", needs)
        for t in ("Skipped Row", "Filtered Row", "Gone Row", "Failed Closed Row"):
            self.assertNotIn(t, needs)
            self.assertNotIn(t, self.section(h, "apps") if 'id="apps"' in h else "")
        self.assertNotIn("Failed:", h)
        self.assertIn("1 application needs you", h)
        self.assertNotIn("Queue: skipped", h)

    def test_deadline_never_shown_for_a_gone_role(self):
        self.fetch()
        self.add("Gone Deadline Role", closes="2026-12-21", is_open=False)
        sec = self.section(self.html(), "deadlines")
        self.assertNotIn("Gone Deadline Role", sec)


class DeadlineTests(Base):
    def test_next_seven_days_only_and_fallback_text(self):
        self.fetch()
        self.add("Soon Role", closes="2026-12-24")
        self.add("Today Role", closes="2026-12-19")
        self.add("Far Role", closes="2027-02-01")
        self.add("Past Role", closes="2026-12-01")
        self.add("Open Ended Role")
        h = self.html()
        sec = self.section(h, "deadlines")
        self.assertIn("Soon Role", sec)
        self.assertIn("Today Role", sec)
        for t in ("Far Role", "Past Role", "Open Ended Role"):
            self.assertNotIn(t, sec)
        self.assertLess(sec.index("Today Role"), sec.index("Soon Role"))
        counted = self.section(h, "counted")
        self.assertIn("no deadline shown", counted)
        self.assertIn("2027-02-01", counted)

    def test_no_deadline_anywhere(self):
        self.fetch()
        self.add()
        self.assertIn("No deadline shown", self.section(self.html(), "deadlines"))


class LinkCoverageTests(Base):
    def test_counts_sum_to_counted_total_and_name_roles_without_link(self):
        self.fetch()
        self.add("Direct One")
        self.add("Direct Two")
        self.add("General One", url="https://careers.acme.example")  # the careers page itself
        self.add("Aggregated One", url="https://www.indeed.com/viewjob?jk=abc")  # aggregator: falls back to careers
        self.db.upsert_company(Company(company_id="nolink", name="Nolink Co"))
        self.add("Linkless One", cid="nolink", url="")
        d = dashboard.collect(self.db, now=NOW, criteria=CRIT)
        lc = d["counted_link_counts"]
        self.assertEqual((lc["direct"], lc["general"], lc["none"]), (2, 2, 1))
        self.assertEqual(sum(lc.values()), d["counted"])
        h = self.html()
        self.assertIn("2 of 5 counted live roles have a direct company posting link, 2 have a general careers page "
                      "link instead, 1 have no link", h)
        self.assertIn("Nolink Co: Linkless One", self.section(h, "coverage"))
        self.assertNotIn("indeed.com", h)

    def test_shared_list_url_is_a_general_link(self):
        self.fetch()
        self.add("Role A", url="https://careers.acme.example/openings?team=eng")
        self.add("Role B", url="https://careers.acme.example/openings?team=eng")
        lc = dashboard.collect(self.db, now=NOW, criteria=CRIT)["counted_link_counts"]
        self.assertEqual((lc["direct"], lc["general"]), (0, 2))


class CoverageTests(Base):
    def test_health_replaced_by_coverage_with_summary_details(self):
        self.db.upsert_company(Company(company_id="beta", name="Beta"))
        self.db.upsert_company(Company(company_id="gamma", name="Gamma"))
        self.db.upsert_company(Company(company_id="delta", name="Delta"))
        self.fetch()
        self.fetch(cid="beta", ok=False, error="HTTP 500 for https://beta.example/jobs")
        self.db.record_fetch_summary(
            started_at=iso(NOW - timedelta(minutes=40)), scope="all", active=4, attempted=2, ok=1, empty=0, failed=1,
            skipped_no_source=1, deferred=1,
            detail={"failed": [["beta", "HTTP 500 for https://beta.example/jobs"]], "empty": [],
                    "no_source": [["gamma", "no careers URL"]], "deferred": ["delta"], "partial": ["acme"],
                    "canary": ["acme returned 2 jobs (last run: 10) - large drop, check the board"]})
        h = self.html()
        cov = self.section(h, "coverage")
        self.assertNotIn(">Health<", h)
        self.assertIn("1 of 2 attempted", cov)
        self.assertIn("Beta: HTTP 500", cov)
        self.assertIn("Gamma: no careers URL", cov)
        self.assertIn("ran out of time", cov)
        self.assertIn("Delta", cov)
        self.assertIn("Canary warnings", cov)
        self.assertIn("large drop", cov)
        self.assertIn("Jobs lacking a description", cov)
        self.assertIn("Companies with no working careers link", cov)

    def test_one_company_repair_run_does_not_replace_the_full_summary(self):
        self.fetch()
        base = dict(started_at=iso(NOW - timedelta(minutes=40)), active=9, attempted=9, ok=9, empty=0, failed=0,
                    skipped_no_source=0, deferred=0, detail={})
        self.db.record_fetch_summary(scope="all", **base)
        self.db.record_fetch_summary(scope="subset", **{**base, "active": 1, "attempted": 1, "ok": 1})
        self.assertIn("9 of 9 attempted", self.section(self.html(), "coverage"))

    def test_failed_company_list_is_not_dropped(self):
        for i in range(12):
            self.db.upsert_company(Company(company_id=f"c{i}", name=f"Co{i:02}"))
            self.fetch(cid=f"c{i}", ok=False, error="boom")
        cov = self.section(self.html(), "coverage")
        self.assertIn("+2 more", cov)
        self.assertIn("Co11", cov)  # inside the collapsible full list


class SafetyTests(Base):
    def test_escaping_in_new_sections_and_http_only_links(self):
        self.fetch()
        self.add('<img src=x onerror=alert(1)> Role', url="javascript:alert(1)", location="<b>Toronto, Canada</b>")
        self.add("Provisional <i>x</i>", location="", stage=Stage.PROVISIONAL, url="data:text/html,hi")
        h = self.html()
        self.assertNotIn("<img", h)
        self.assertNotIn("<b>Toronto", h)
        self.assertNotIn("<i>x", h)
        self.assertNotIn("javascript:", h.split("<body>")[1])
        self.assertNotIn("data:text", h)
        self.assertEqual(re.findall(r'href="([^"]*)"', h), ["https://careers.acme.example/"])  # only the careers page

    def test_every_link_is_http_https_with_noopener(self):
        self.fetch()
        self.add()
        self.add("Another", stage=Stage.PROVISIONAL, location="")
        for m in re.finditer(r"<a ([^>]*)>", self.html()):
            self.assertRegex(m.group(1), r'^href="https?://[^"]+" rel="noopener noreferrer"$')


if __name__ == "__main__":
    unittest.main()
