"""Pipeline tests: rule filter (pure) and ingest/refilter against an in-memory DB.

No network: a scripted ``FakeFetcher`` replaces the real adapters via
``unittest.mock.patch`` on ``pipeline.ingest.get_fetcher``.
"""

from __future__ import annotations

import unittest
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

from job_applier.config import IngestSettings
from job_applier.db import Database
from job_applier.fetchers.base import FetchError
from job_applier.models import AtsType, Company, Criteria, Job, Remote, Stage
from job_applier.net import HttpError
from job_applier.pipeline.filter import check_description, check_listing
from job_applier.pipeline.ingest import IngestReport, ingest_all, refilter
from job_applier.validation import from_dict

ROOT = Path(__file__).resolve().parents[1]

NOW = datetime(2026, 11, 30, 12, 0, tzinfo=timezone.utc)


def mkjob(title="Software Engineer", *, cid="acme", sid=None, location="Toronto, Canada", remote=Remote.UNKNOWN,
          posted_at="", description="") -> Job:
    sid = sid or title.replace(" ", "-")
    return Job(
        job_id=Job.make_id(cid, "greenhouse", sid), company_id=cid, source="greenhouse", source_job_id=sid,
        title=title, location=location, remote=remote, posted_at=posted_at, description_text=description,
        url=f"https://example.com/{sid}",
    )


def criteria(**kw) -> Criteria:
    base = dict(title_include=[], title_exclude=[], locations_include=[], description_exclude=[], max_age_days=0)
    base.update(kw)
    return Criteria(**base)


class CheckListingTests(unittest.TestCase):
    def check(self, job: Job, crit: Criteria) -> tuple[bool, str]:
        return check_listing(job, crit, now=NOW)

    def test_title_include(self):
        crit = criteria(title_include=["software engineer", "backend"])
        self.assertEqual(self.check(mkjob("Backend Developer"), crit), (True, ""))
        self.assertEqual(self.check(mkjob("Software Engineer, Payments"), crit), (True, ""))
        self.assertEqual(self.check(mkjob("Account Executive"), crit), (False, "title has none of the include terms"))

    def test_empty_include_passes_everything(self):
        self.assertEqual(self.check(mkjob("Anything At All"), criteria()), (True, ""))

    def test_title_exclude_reasons(self):
        crit = criteria(title_exclude=["senior", "head of"])
        self.assertEqual(self.check(mkjob("Senior Engineer"), crit), (False, "title excluded: 'senior'"))
        self.assertEqual(self.check(mkjob("Head of Platform"), crit), (False, "title excluded: 'head of'"))
        self.assertEqual(self.check(mkjob("Engineer"), crit), (True, ""))

    def test_word_boundaries(self):
        cases = [
            # (exclude term, title, excluded?)
            ("sr", "Sr. Software Engineer", True),
            ("sr", "Sr Engineer", True),
            ("sr", "Engineer (Sr)", True),
            ("sr", "Israel Engineer", False),
            ("sr", "Usrbin Engineer", False),
            ("lead", "Lead Engineer", True),
            ("lead", "Tech Lead, Backend", True),
            ("lead", "Leading Edge Engineer", False),
            ("lead", "Misleading Engineer", False),
            ("lead", "Engineer-Lead", True),
            ("vp", "VP Engineering", True),
            ("vp", "Developer, UVPN", False),
            ("co-op", "Software Co-op (Fall)", True),
            ("c++", "C++ Developer", True),
            ("SENIOR", "senior engineer", True),
            ("senior", "Seniority Matters", False),
            ("senior", "Engineer2", False),
        ]
        for term, title, excluded in cases:
            with self.subTest(term=term, title=title):
                ok, reason = self.check(mkjob(title), criteria(title_exclude=[term]))
                self.assertEqual(ok, not excluded)
                if excluded:
                    self.assertEqual(reason, f"title excluded: '{term}'")

    def test_blank_terms_never_match(self):
        self.assertEqual(self.check(mkjob("Engineer"), criteria(title_exclude=["", "  "])), (True, ""))

    def test_locations(self):
        crit = criteria(locations_include=["canada", "new york", "remote"])
        ok = [
            mkjob(location="Toronto, Canada"),
            mkjob(location="New York City"),
            mkjob(location="Remote - US"),
            mkjob(location="Anywhere", remote=Remote.REMOTE),  # remote job, "remote" allowed
            mkjob(location="San Francisco; Toronto, Canada"),
        ]
        for job in ok:
            with self.subTest(location=job.location):
                self.assertEqual(self.check(job, crit), (True, ""))
        for loc in ("", "2 Locations"):  # cannot tell: provisional, never a pass
            ok_, reason = self.check(mkjob(location=loc), crit)
            self.assertFalse(ok_)
            self.assertTrue(reason.startswith("location unconfirmed"), reason)
        ok_, reason = self.check(mkjob(location="Berlin, Germany"), crit)
        self.assertFalse(ok_)
        self.assertEqual(reason, "location 'Berlin, Germany' not in allowed list")

    def test_region_codes_are_case_sensitive_and_only_for_locations(self):
        crit = criteria(locations_include=["ON", "BC"])
        for loc in ("Toronto, ON", "Remote - ON", "Burnaby, BC, CA", "ON"):
            with self.subTest(location=loc):
                self.assertTrue(self.check(mkjob(location=loc), crit)[0])
        for loc in ("Hybrid, on-site", "Berlin, Germany", "Sydney, NSW", "Boston, MA"):
            with self.subTest(location=loc):
                self.assertFalse(self.check(mkjob(location=loc), crit)[0])
        # Title terms are still case-insensitive even when written in capitals.
        self.assertEqual(self.check(mkjob("Ai Engineer"), criteria(title_include=["AI"])), (True, ""))

    def test_shipped_criteria_is_canada_only(self):
        import tomllib

        with open(ROOT / "config" / "criteria.toml", "rb") as f:
            crit = from_dict(Criteria, tomllib.load(f))
        passes = [
            ("Toronto, ON", Remote.UNKNOWN), ("Toronto, Canada", Remote.ONSITE), ("Vancouver, BC", Remote.HYBRID),
            ("Remote - Canada", Remote.REMOTE), ("Canada (Remote)", Remote.REMOTE), ("Remote, ON", Remote.REMOTE),
            ("Montréal, QC", Remote.UNKNOWN), ("Calgary, Alberta", Remote.ONSITE),
            ("Remote (US or Canada)", Remote.REMOTE), ("Waterloo", Remote.ONSITE),
            ("San Francisco; Toronto, Canada", Remote.HYBRID), ("London, ON", Remote.HYBRID),
            ("Victoria, BC", Remote.ONSITE), ("Kingston", Remote.ONSITE), ("Red Deer, Alberta", Remote.ONSITE),
        ]
        drops = [
            ("Remote", Remote.REMOTE), ("Remote - US", Remote.REMOTE), ("Remote, United States", Remote.REMOTE),
            ("Anywhere", Remote.REMOTE), ("New York, NY", Remote.HYBRID), ("San Francisco, CA", Remote.ONSITE),
            ("London, United Kingdom", Remote.ONSITE), ("Amsterdam, NL", Remote.ONSITE),
            ("Bratislava, SK", Remote.ONSITE), ("Seattle, WA - on-site", Remote.ONSITE),
            ("London", Remote.ONSITE), ("Victoria, Australia", Remote.ONSITE), ("Cambridge, MA", Remote.ONSITE),
            ("Richmond, VA", Remote.ONSITE),
        ]
        for loc, remote in passes:
            with self.subTest(passes=loc):
                self.assertTrue(self.check(mkjob(location=loc, remote=remote), crit)[0])
        for loc, remote in drops:
            with self.subTest(drops=loc):
                self.assertFalse(self.check(mkjob(location=loc, remote=remote), crit)[0])

    def test_remote_job_without_remote_term_is_not_rescued(self):
        crit = criteria(locations_include=["canada"])
        ok, _ = self.check(mkjob(location="Berlin", remote=Remote.REMOTE), crit)
        self.assertFalse(ok)

    def test_empty_locations_include_allows_all(self):
        self.assertEqual(self.check(mkjob(location="Mars"), criteria()), (True, ""))

    def test_allowed_remote(self):
        crit = criteria(allowed_remote=[Remote.REMOTE, Remote.HYBRID])
        self.assertEqual(self.check(mkjob(remote=Remote.HYBRID), crit), (True, ""))
        self.assertEqual(self.check(mkjob(remote=Remote.ONSITE), crit), (False, "remote type onsite not allowed"))
        self.assertEqual(self.check(mkjob(remote=Remote.UNKNOWN), crit), (False, "remote type unknown not allowed"))

    def test_age(self):
        crit = criteria(max_age_days=60)
        self.assertEqual(self.check(mkjob(posted_at="2026-09-16T12:00:00+00:00"), crit), (False, "posted 75 days ago (max 60)"))
        self.assertEqual(self.check(mkjob(posted_at="2026-11-01"), crit), (True, ""))
        self.assertEqual(self.check(mkjob(posted_at="2026-10-01T00:00:00Z"), crit), (True, ""))  # 60 days: allowed
        self.assertEqual(self.check(mkjob(posted_at="2026-09-01T10:00:00.123-05:00"), crit)[0], False)
        self.assertEqual(self.check(mkjob(posted_at="2027-01-01"), crit), (True, ""))  # future
        self.assertEqual(self.check(mkjob(posted_at="not a date"), crit), (True, ""))
        self.assertEqual(self.check(mkjob(posted_at=""), crit), (True, ""))
        self.assertEqual(self.check(mkjob(posted_at="2020-01-01"), criteria(max_age_days=0)), (True, ""))

    def test_naive_now_is_treated_as_utc(self):
        ok, _ = check_listing(mkjob(posted_at="2020-01-01"), criteria(max_age_days=30), now=NOW.replace(tzinfo=None))
        self.assertFalse(ok)

    def test_check_order_title_before_location(self):
        crit = criteria(title_include=["engineer"], locations_include=["canada"])
        ok, reason = self.check(mkjob("Chef", location="Berlin"), crit)
        self.assertEqual(reason, "title has none of the include terms")


class CheckDescriptionTests(unittest.TestCase):
    CRIT = criteria(description_exclude=["security clearance", "ts/sci", "must be a us citizen"])

    def test_excluded_phrase(self):
        job = mkjob(description="Requires an active Security Clearance.")
        self.assertEqual(check_description(job, self.CRIT), (False, "description excluded: 'security clearance'"))
        self.assertFalse(check_description(mkjob(description="TS/SCI required"), self.CRIT)[0])

    def test_clean_description_passes(self):
        self.assertEqual(check_description(mkjob(description="Build APIs."), self.CRIT), (True, ""))

    def test_skipped_when_no_description(self):
        self.assertEqual(check_description(mkjob(description=""), self.CRIT), (True, ""))

    def test_word_boundary(self):
        crit = criteria(description_exclude=["clearance"])
        self.assertTrue(check_description(mkjob(description="Our clearances are fast"), crit)[0])
        self.assertFalse(check_description(mkjob(description="Needs clearance."), crit)[0])


# --------------------------------------------------------------------------- ingest


class FakeFetcher:
    """Scripted per company: each fetch() pops the next result (jobs or an Exception)."""

    ats_type = AtsType.GREENHOUSE

    def __init__(self, scripts: dict[str, list]):
        self.scripts = scripts
        self.fetch_calls: list[str] = []
        self.search_terms: list[list[str]] = []

    def fetch(self, company, http, *, search_terms):
        self.fetch_calls.append(company.company_id)
        self.search_terms.append(search_terms)
        result = self.scripts[company.company_id].pop(0)
        if isinstance(result, Exception):
            raise result
        return result


class EnrichingFakeFetcher(FakeFetcher):
    def __init__(self, scripts, details: dict[str, object] | None = None):
        super().__init__(scripts)
        self.details = details or {}
        self.enrich_calls: list[str] = []

    def enrich(self, job, company, http):
        self.enrich_calls.append(job.job_id)
        detail = self.details.get(job.title, "Generic description.")
        if isinstance(detail, Exception):
            raise detail
        if isinstance(detail, Job):
            return detail
        return replace(job, description_text=detail)


class IngestTestBase(unittest.TestCase):
    def setUp(self):
        self.db = Database(":memory:")
        self.addCleanup(self.db.close)
        self.addCleanup(self.db.close)
        self.settings = IngestSettings(close_after_missed_runs=2, canary_drop_ratio=0.0)
        self.crit = criteria(title_include=["engineer"], title_exclude=["senior"], locations_include=["canada"],
                             description_exclude=["clearance"])
        self.http = object()  # fakes never touch it
        self.add_company("acme")

    def add_company(self, cid: str, ats=AtsType.GREENHOUSE, active=True):
        self.db.upsert_company(Company(company_id=cid, name=cid.title(), ats_type=ats, active=active))

    def run_ingest(self, fetcher, **kw) -> IngestReport:
        with mock.patch("job_applier.pipeline.ingest.get_fetcher", lambda ats: fetcher if ats == AtsType.GREENHOUSE else None):
            return ingest_all(self.db, self.http, kw.pop("crit", self.crit), self.settings, now=kw.pop("now", NOW), **kw)

    def state(self, job: Job):
        return self.db.get_job(job.job_id)

    def stage(self, job: Job) -> Stage:
        return self.state(job).stage


class IngestFilterTests(IngestTestBase):
    def test_new_jobs_are_filtered(self):
        good = mkjob("Backend Engineer")
        senior = mkjob("Senior Engineer")
        far = mkjob("Platform Engineer", location="Berlin, Germany")
        chef = mkjob("Chef")
        report = self.run_ingest(FakeFetcher({"acme": [[good, senior, far, chef]]}))
        self.assertEqual(report.companies_ok, 1)
        self.assertEqual(report.new_jobs, 3)  # the out-of-area job is never stored
        self.assertEqual(report.dropped_location, 1)
        self.assertEqual((report.passed_filter, report.filtered_out), (1, 2))
        self.assertEqual(self.stage(good), Stage.PASSED_FILTER)
        self.assertEqual(self.state(senior).filter_reason, "title excluded: 'senior'")
        self.assertIsNone(self.db.get_job(far.job_id))
        self.assertEqual(self.state(chef).filter_reason, "title has none of the include terms")
        self.assertEqual(self.state(good).filter_reason, "")

    def test_search_terms_come_from_criteria(self):
        crit = replace(self.crit, workday_search_terms=["intern"])
        fetcher = FakeFetcher({"acme": [[]]})
        self.run_ingest(fetcher, crit=crit)
        self.assertEqual(fetcher.search_terms, [["intern"]])

    def test_rerun_does_not_refilter_or_recount(self):
        job = mkjob("Backend Engineer")
        fetcher = FakeFetcher({"acme": [[job], [job]]})
        self.run_ingest(fetcher)
        self.db.set_stage(job.job_id, Stage.SHORTLISTED)
        report = self.run_ingest(fetcher)
        self.assertEqual((report.new_jobs, report.passed_filter, report.filtered_out), (0, 0, 0))
        self.assertEqual(self.stage(job), Stage.SHORTLISTED)

    def test_description_exclude_applied_when_description_present(self):
        job = mkjob("Backend Engineer", description="Needs a security clearance.")
        report = self.run_ingest(FakeFetcher({"acme": [[job]]}))
        self.assertEqual(report.filtered_out, 1)
        self.assertEqual(self.state(job).filter_reason, "description excluded: 'clearance'")


class IngestLifecycleTests(IngestTestBase):
    def test_fetch_failure_does_not_close_jobs(self):
        a, b = mkjob("Backend Engineer"), mkjob("Data Engineer")
        for failure in (FetchError("HTTP 500"), HttpError("down"), RuntimeError("adapter bug")):
            self.setUp()
            fetcher = FakeFetcher({"acme": [[a, b], failure, failure, failure]})
            self.run_ingest(fetcher)
            for _ in range(3):
                report = self.run_ingest(fetcher)
                self.assertEqual(report.companies_ok, 0)
                self.assertEqual(len(report.companies_failed), 1)
                self.assertEqual(report.closed_jobs, 0)
            for job in (a, b):
                st = self.state(job)
                self.assertTrue(st.is_open)
                self.assertEqual(st.missed_runs, 0)
            fails = self.db.recent_fetch_failures("")
            self.assertEqual(len(fails), 3)
            self.assertIn(str(failure), fails[0]["error"])
            self.assertEqual(self.db.last_successful_job_count("acme"), 2)

    def test_closed_only_after_close_after_misses_then_reopens(self):
        a, b = mkjob("Backend Engineer"), mkjob("Data Engineer")
        fetcher = FakeFetcher({"acme": [[a, b], [a], [a], [a, b]]})
        self.run_ingest(fetcher)
        r2 = self.run_ingest(fetcher)
        self.assertEqual(r2.closed_jobs, 0)
        self.assertEqual((self.state(b).is_open, self.state(b).missed_runs), (True, 1))
        r3 = self.run_ingest(fetcher)
        self.assertEqual(r3.closed_jobs, 1)
        self.assertFalse(self.state(b).is_open)
        self.assertTrue(self.state(a).is_open)
        r4 = self.run_ingest(fetcher)
        self.assertEqual(r4.new_jobs, 0)  # reopening is not "new"
        self.assertTrue(self.state(b).is_open)
        self.assertEqual(self.state(b).missed_runs, 0)

    def test_zero_jobs_canary_does_not_close(self):
        a, b = mkjob("Backend Engineer"), mkjob("Data Engineer")
        fetcher = FakeFetcher({"acme": [[a, b], []]})
        self.run_ingest(fetcher)
        report = self.run_ingest(fetcher)
        self.assertEqual(report.companies_ok, 1)
        self.assertEqual(report.closed_jobs, 0)
        self.assertEqual(len(report.canary_warnings), 1)
        self.assertIn("acme returned 0 jobs (last run: 2)", report.canary_warnings[0])
        self.assertIn("open jobs NOT closed", report.canary_warnings[0])
        for job in (a, b):
            self.assertEqual((self.state(job).is_open, self.state(job).missed_runs), (True, 0))

    def test_zero_jobs_with_no_history_is_not_a_warning(self):
        report = self.run_ingest(FakeFetcher({"acme": [[]]}))
        self.assertEqual((report.companies_ok, report.canary_warnings), (1, []))

    def test_drop_ratio_warns_and_suppresses_closure(self):
        jobs = [mkjob(f"Engineer {i}") for i in range(10)]
        self.settings.canary_drop_ratio = 0.5
        fetcher = FakeFetcher({"acme": [jobs, jobs[:2]]})
        self.run_ingest(fetcher)
        report = self.run_ingest(fetcher)
        self.assertEqual(len(report.canary_warnings), 1)
        self.assertIn("2 jobs (last run: 10)", report.canary_warnings[0])
        self.assertEqual(self.state(jobs[5]).missed_runs, 0)  # a suspect drop closes nothing this run
        self.assertEqual(report.suppressed_closures, ["acme"])

    def test_drop_ratio_off_by_default(self):
        jobs = [mkjob(f"Engineer {i}") for i in range(10)]
        fetcher = FakeFetcher({"acme": [jobs, jobs[:2]]})
        self.run_ingest(fetcher)
        self.assertEqual(self.run_ingest(fetcher).canary_warnings, [])

    def test_one_company_failure_does_not_stop_the_run(self):
        self.add_company("beta")
        job = mkjob("Backend Engineer", cid="beta")
        fetcher = FakeFetcher({"acme": [FetchError("boom")], "beta": [[job]]})
        report = self.run_ingest(fetcher)
        self.assertEqual(report.companies_ok, 1)
        self.assertEqual(report.companies_failed, [("acme", "boom")])
        self.assertEqual(self.stage(job), Stage.PASSED_FILTER)

    def test_unexpected_error_after_fetch_is_contained(self):
        self.add_company("beta")
        bad = mkjob("Backend Engineer", cid="missing-company")  # FK violation on insert
        good = mkjob("Backend Engineer", cid="beta")
        fetcher = FakeFetcher({"acme": [[bad]], "beta": [[good]]})
        with self.assertLogs("job_applier.pipeline.ingest", level="ERROR") as logs:
            report = self.run_ingest(fetcher)
        self.assertIn("ingest failed for acme", logs.output[0])
        self.assertEqual([c for c, _ in report.companies_failed], ["acme"])
        self.assertEqual(self.stage(good), Stage.PASSED_FILTER)

    def test_unsupported_ats_skipped(self):
        self.add_company("mystery", ats=AtsType.UNKNOWN)
        self.add_company("other", ats=AtsType.OTHER_ATS)
        fetcher = FakeFetcher({"acme": [[]]})
        report = self.run_ingest(fetcher)
        self.assertEqual(report.skipped_unsupported, ["mystery", "other"])
        self.assertEqual(fetcher.fetch_calls, ["acme"])
        self.assertEqual(self.db.last_successful_job_count("mystery"), None)  # no run recorded

    def test_company_ids_and_inactive(self):
        self.add_company("beta")
        self.add_company("gamma", active=False)
        fetcher = FakeFetcher({"acme": [[]], "beta": [[]], "gamma": [[]]})
        report = self.run_ingest(fetcher, company_ids=["beta", "gamma", "nope"])
        self.assertEqual(fetcher.fetch_calls, ["beta"])
        self.assertEqual(sorted(c for c, _ in report.companies_failed), ["gamma", "nope"])
        fetcher2 = FakeFetcher({"acme": [[]], "beta": [[]]})
        self.run_ingest(fetcher2)  # default: all active
        self.assertEqual(sorted(fetcher2.fetch_calls), ["acme", "beta"])

    def test_summary_lines(self):
        report = IngestReport(companies_ok=2, companies_failed=[("x", "boom")], skipped_unsupported=["y"],
                              new_jobs=3, closed_jobs=1, passed_filter=2, filtered_out=1, enriched=2,
                              canary_warnings=["z returned 0 jobs"])
        text = "\n".join(report.summary_lines())
        for needle in ("2", "FAILED x: boom", "y", "WARNING z returned 0 jobs", "3", "closed jobs: 1"):
            self.assertIn(needle, text)


class IngestEnrichTests(IngestTestBase):
    def test_enrich_only_for_passed_jobs_without_description(self):
        passed = mkjob("Backend Engineer")
        excluded = mkjob("Senior Engineer")
        has_desc = mkjob("Data Engineer", description="Already here.")
        fetcher = EnrichingFakeFetcher({"acme": [[passed, excluded, has_desc]]}, {"Backend Engineer": "Fresh detail."})
        report = self.run_ingest(fetcher)
        self.assertEqual(fetcher.enrich_calls, [passed.job_id])
        self.assertEqual(report.enriched, 1)
        self.assertEqual(self.state(passed).job.description_text, "Fresh detail.")  # persisted
        self.assertEqual(self.stage(passed), Stage.PASSED_FILTER)
        self.assertEqual(self.state(excluded).job.description_text, "")
        self.assertEqual((report.passed_filter, report.filtered_out), (2, 1))

    def test_description_exclude_after_enrich(self):
        job = mkjob("Backend Engineer")
        fetcher = EnrichingFakeFetcher({"acme": [[job]]}, {"Backend Engineer": "Active security clearance needed."})
        report = self.run_ingest(fetcher)
        self.assertEqual(self.stage(job), Stage.FILTERED_OUT)
        self.assertEqual(self.state(job).filter_reason, "description excluded: 'clearance'")
        self.assertEqual((report.passed_filter, report.filtered_out, report.enriched), (0, 1, 1))

    def test_enrich_error_tolerated(self):
        a, b = mkjob("Backend Engineer"), mkjob("Data Engineer")
        fetcher = EnrichingFakeFetcher(
            {"acme": [[a, b]]}, {"Backend Engineer": FetchError("detail 500"), "Data Engineer": "Ok detail."}
        )
        report = self.run_ingest(fetcher)
        self.assertEqual(report.enriched, 1)
        self.assertEqual(report.companies_failed, [])
        self.assertEqual(self.stage(a), Stage.NEW)  # unverified: its years rule never ran; retried next run
        self.assertEqual(self.state(a).job.description_text, "")
        self.assertEqual(self.state(b).job.description_text, "Ok detail.")

    def test_enriched_location_is_rechecked(self):
        # List data said "2 Locations" (cannot tell); the detail page names the real place.
        job = mkjob("Backend Engineer", location="2 Locations")
        detail = replace(job, location="Berlin, Germany", description_text="Details.")
        fetcher = EnrichingFakeFetcher({"acme": [[job]]}, {"Backend Engineer": detail})
        self.run_ingest(fetcher)
        self.assertEqual(self.stage(job), Stage.FILTERED_OUT)
        self.assertEqual(self.state(job).filter_reason, "location 'Berlin, Germany' not in allowed list")

    def test_fetcher_without_enrich_is_fine(self):
        job = mkjob("Backend Engineer")
        report = self.run_ingest(FakeFetcher({"acme": [[job]]}))
        self.assertEqual((report.enriched, report.passed_filter), (0, 1))


class RefilterTests(IngestTestBase):
    def test_refilter_reevaluates_only_filter_stages(self):
        jobs = {
            "filtered": mkjob("Senior Engineer"),  # will pass once 'senior' is allowed
            "passed": mkjob("Backend Engineer"),  # will fail once title_include changes
            "scored": mkjob("Scored Engineer"),
            "short": mkjob("Short Engineer"),
            "skipped": mkjob("Skipped Engineer"),
            "applied": mkjob("Applied Engineer"),
        }
        self.run_ingest(FakeFetcher({"acme": [list(jobs.values())]}))
        # make the user-owned stages look like later pipeline stages
        for key, stage in (("scored", Stage.SCORED), ("short", Stage.SHORTLISTED), ("skipped", Stage.SKIPPED),
                           ("applied", Stage.APPLIED)):
            self.db.set_stage(jobs[key].job_id, stage)
        self.assertEqual(self.stage(jobs["filtered"]), Stage.FILTERED_OUT)

        new_crit = criteria(title_include=["senior", "short", "scored", "skipped", "applied"], locations_include=["canada"])
        passed, filtered = refilter(self.db, new_crit, now=NOW)
        self.assertEqual((passed, filtered), (1, 1))
        self.assertEqual(self.stage(jobs["filtered"]), Stage.PASSED_FILTER)
        self.assertEqual(self.state(jobs["filtered"]).filter_reason, "")
        self.assertEqual(self.stage(jobs["passed"]), Stage.FILTERED_OUT)
        self.assertEqual(self.state(jobs["passed"]).filter_reason, "title has none of the include terms")
        # user / scoring stages never touched, even though 'Backend' etc. would now fail
        expect = {"scored": Stage.SCORED, "short": Stage.SHORTLISTED, "skipped": Stage.SKIPPED, "applied": Stage.APPLIED}
        for key, stage in expect.items():
            self.assertEqual(self.stage(jobs[key]), stage, key)
        strict = criteria(title_include=["nothing-matches"])
        refilter(self.db, strict, now=NOW)
        for key, stage in expect.items():
            self.assertEqual(self.stage(jobs[key]), stage, key)

    def test_refilter_applies_description_exclude_and_skips_closed(self):
        with_desc = mkjob("Backend Engineer", description="Needs clearance")
        closed = mkjob("Data Engineer")
        self.run_ingest(FakeFetcher({"acme": [[with_desc, closed]]}))
        self.db.set_stage(with_desc.job_id, Stage.PASSED_FILTER)
        self.db.set_stage(closed.job_id, Stage.PASSED_FILTER)
        self.db.conn.execute("UPDATE jobs SET is_open = 0 WHERE job_id = ?", (closed.job_id,))
        passed, filtered = refilter(self.db, self.crit, now=NOW)
        self.assertEqual((passed, filtered), (0, 1))
        self.assertEqual(self.state(with_desc).filter_reason, "description excluded: 'clearance'")
        self.assertEqual(self.stage(closed), Stage.PASSED_FILTER)


if __name__ == "__main__":
    unittest.main()
