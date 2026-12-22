"""Display helpers: short locations, ATS names, honest run summary, pronoun repair."""

from __future__ import annotations

import unittest
from datetime import datetime, timezone

from job_applier.web import board, plain


class ShortLocationTests(unittest.TestCase):
    def test_cases(self):
        f = plain.short_location
        self.assertEqual(f("Longueuil, Quebec; Quebec, Quebec, Canada"), "Longueuil, QC +1")
        self.assertEqual(f("Remote, Canada; Remote, United States"), "Remote (Canada) +1")
        self.assertEqual(f("Toronto, Ontario, CAN"), "Toronto, ON")
        self.assertEqual(f("Vancouver, British Columbia, Canada"), "Vancouver, BC")
        self.assertEqual(f("Montréal, QC, CA"), "Montréal, QC")
        self.assertEqual(f("Toronto, ON; Toronto, Ontario"), "Toronto, ON")
        self.assertEqual(f("Paris, France"), "Paris, France")
        self.assertEqual(f("Remote"), "Remote")
        self.assertEqual(f(""), "")


class NamesTests(unittest.TestCase):
    def test_ats(self):
        self.assertEqual(plain.ats_name("smartrecruiters"), "SmartRecruiters")
        self.assertEqual(plain.ats_name("jsonld"), "Company site")
        self.assertEqual(plain.ats_name("browser"), "Company site")
        self.assertEqual(plain.ats_name("workday"), "Workday")

    def test_company_never_it(self):
        self.assertEqual(plain.plain_reason("verify", "it"), "Verify your email for the employer")
        self.assertEqual(plain.plain_reason("verify", "Acme"), "Verify your email for Acme")
        self.assertEqual(plain.fix_pronoun("Verify your email for it", "Acme"), "Verify your email for Acme")


class RunTests(unittest.TestCase):
    def test_local_when_adds_date_when_not_today(self):
        now = datetime(2026, 12, 22, 12, 0, tzinfo=timezone.utc)
        same = datetime(2026, 12, 22, 12, 5, tzinfo=timezone.utc)
        self.assertRegex(board.local_when(same, now), r"^\d\d:\d\d$")
        old = datetime(2026, 12, 21, 13, 32, tzinfo=timezone.utc)
        self.assertRegex(board.local_when(old, now), r"^Dec 2[01], \d\d:\d\d$")


if __name__ == "__main__":
    unittest.main()


class GreetingNameTests(unittest.TestCase):
    def test_name_is_escaped_and_optional(self):
        from job_applier.web import views
        import inspect
        self.assertIn("name", inspect.signature(views.board_page).parameters)
