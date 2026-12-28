"""Coverage fixes: systems-verification titles, platform-developer titles, placeholder locations, junk titles."""

import tomllib
import unittest
from datetime import datetime, timezone
from pathlib import Path

from job_applier.config import from_dict
from job_applier.fetchers.browser import _make_job
from job_applier.models import Company, Criteria, Job, Remote, Stage
from job_applier.pipeline.filter import (evaluate, is_placeholder_location, location_status, reason_code,
                                         technical_verdict)
from job_applier.textutil import is_junk_title

NOW = datetime(2026, 12, 27, tzinfo=timezone.utc)
CRITERIA = from_dict(Criteria, tomllib.loads((Path(__file__).resolve().parents[1] / "config" / "criteria.toml").read_text("utf-8")),
                     path="criteria")


def make(title, desc="", location="Toronto, ON", **kw):
    return Job(job_id="x:y:1", company_id="x", source="lever", source_job_id="1", title=title, location=location,
               remote=Remote.UNKNOWN, url="u", apply_url="u", posted_at="2026-11-01", description_text=desc, **kw)


SYSTEMS_VERIFICATION = """Role overview: support system verification and validation plans for the constellation.
Develop verification matrices, test procedures and requirements-based testing for acceptance testing and
integration. Experience in requirements-based testing of complex telecommunication systems."""


class VerificationTests(unittest.TestCase):
    def test_systems_verification_engineer_passes_with_systems_evidence(self):
        self.assertEqual(technical_verdict(make("System Verification Engineer", SYSTEMS_VERIFICATION), CRITERIA)[0], "ok")

    def test_verification_without_any_evidence_still_rejected(self):
        d = "Inspect incoming food product, complete quality forms and monitor the production line."
        self.assertEqual(technical_verdict(make("Quality Verification Engineer", d), CRITERIA)[0], "no")

    def test_hardware_design_verification_stays_out(self):
        for t in ("ASIC Design Verification Engineer", "RF Hardware Validation Engineer", "DFT Verification Engineer"):
            self.assertEqual(technical_verdict(make(t, SYSTEMS_VERIFICATION), CRITERIA)[0], "no", t)

    def test_plain_engineer_not_helped_by_the_rule(self):
        self.assertEqual(technical_verdict(make("Process Engineer", SYSTEMS_VERIFICATION), CRITERIA)[0], "no")


class PlatformTitleTests(unittest.TestCase):
    def test_technical_salesforce_associate_is_pending_not_excluded(self):
        stage, reason = evaluate(make("Technical Salesforce Associate (Bilingual FR/EN)", location="Montreal"), CRITERIA, now=NOW)
        self.assertEqual((stage, reason_code(reason)), (Stage.PROVISIONAL, "TECH_PENDING"))

    def test_salesforce_developer_with_evidence_passes(self):
        d = "Build Apex classes and Lightning Web Components, write SOQL, integrate REST API, use Git and JavaScript."
        stage, _ = evaluate(make("Salesforce Associate Developer", d), CRITERIA, now=NOW)
        self.assertEqual(stage, Stage.PASSED_FILTER)

    def test_business_roles_stay_out(self):
        for t in ("Salesforce Account Executive", "Senior Salesforce Developer", "Salesforce Sales Manager"):
            stage, reason = evaluate(make(t, "Sell licences. Quota carrying."), CRITERIA, now=NOW)
            self.assertEqual(stage, Stage.FILTERED_OUT, t)
        stage, reason = evaluate(make("Salesforce Business Analyst", "Run workshops, write user stories and manage stakeholders."), CRITERIA, now=NOW)
        self.assertEqual(reason_code(reason), "NOT_TECHNICAL")


class PlaceholderLocationTests(unittest.TestCase):
    def test_ui_text_is_a_placeholder(self):
        for loc in ("Showing 1 location", "Showing 12 locations", "3 locations", "Multiple Locations", "View all locations",
                    "Location", "See map", "View map"):
            self.assertTrue(is_placeholder_location(loc), loc)
            self.assertEqual(location_status(make("Data Scientist", location=loc), CRITERIA), "provisional", loc)

    def test_real_places_are_not_placeholders(self):
        for loc in ("Toronto, ON", "Remote - Canada", "Showing Toronto"):
            self.assertFalse(is_placeholder_location(loc), loc)

    def test_showing_one_location_is_unconfirmed_not_non_canada(self):
        stage, reason = evaluate(make("Data Scientist", location="Showing 1 location"), CRITERIA, now=NOW)
        self.assertEqual((stage, reason_code(reason)), (Stage.PROVISIONAL, "LOCATION_UNCONFIRMED"))


class JunkTitleTests(unittest.TestCase):
    def test_junk(self):
        for t in ("", " ", "x", "Showing 1 location", "Showing 12 locations", "Applied R&D (288)", "Engineering (12)",
                  "Seoul, South Korea", "Toronto, ON", "Boston, MA", "Canada", "Remote", "Search open jobs at Oracle",
                  "View all jobs", "Load more", "Sign in", "Job alerts", "Apply now", "Learn more", "Back to search",
                  "We use cookies to improve your experience", "Cookie Settings", "View Job View Job"):
            self.assertTrue(is_junk_title(t), t)

    def test_real_titles_are_kept(self):
        for t in ("Data Analyst, Toronto", "Developer", "Software Engineer, Canada", "Head of Ad Sales, Canada",
                  "Enterprise Account Executive, Canada", "Forklift Operator - Mississauga, ON", "QA Engineer, ON",
                  "Software Engineer (2)", "Enterprise Architect (2026-192)", "Zookeeper", "Remote Software Engineer",
                  "Analyst, NY", "Ingénieur logiciel, Québec", "Software Developer (Cloud)", "IT Support"):
            self.assertFalse(is_junk_title(t), t)

    def test_browser_never_makes_a_job_from_junk(self):
        co = Company(company_id="x", name="X", careers_url="https://x.example/jobs") if "careers_url" in Company.__dataclass_fields__ else None
        if co is None:
            self.skipTest("Company shape differs")
        self.assertIsNone(_make_job(co, "Applied R&D (288)", "https://x.example/jobs", "", "", ""))
        self.assertIsNotNone(_make_job(co, "Data Analyst, Toronto", "https://x.example/jobs/1", "1", "", ""))


if __name__ == "__main__":
    unittest.main()


class AgeIsNotExperience(unittest.TestCase):
    """Amazon's eligibility line "Are 18 years of age or older" was read as 18 years of experience (A122)."""

    def test_age_lines_are_not_years_of_experience(self):
        from job_applier.pipeline.filter import required_years

        text = "- Are 18 years of age or older  - Experience with at least one general-purpose programming language"
        self.assertFalse(required_years(text).stated)
        self.assertFalse(required_years("Must be 18 years old or older. Experience with Java.").stated)

    def test_real_requirements_still_count(self):
        from job_applier.pipeline.filter import required_years

        self.assertEqual(required_years("Requires 5+ years of experience in Java.").minimum, 5)
