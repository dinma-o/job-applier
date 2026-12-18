"""Dropdown option matching: pure normaliser tests, mapper safety, and a browser test on a synthetic
remote-search combobox (delayed results, nothing listed until you type). Offline only."""

from __future__ import annotations

import unittest
from pathlib import Path

from job_applier.apply.combobox import match_option, search_queries
from job_applier.apply.fields import FormField
from job_applier.apply.mapper import _finalize

try:
    import playwright.sync_api  # noqa: F401
    HAVE_PW = True
except ImportError:
    HAVE_PW = False

PAGE = Path(__file__).parent / "fixtures" / "remote_search_combobox.html"


def pick(value, options):
    m = match_option(value, options)
    return m.option if m.status == "match" else m.status


class NormaliserTests(unittest.TestCase):
    def test_school_word_order_and_case(self):
        self.assertEqual(pick("University of Waterloo", ["Ottawa, University of", "Waterloo, University of"]),
                         "Waterloo, University of")
        self.assertEqual(pick("example university", ["Example University"]), "Example University")
        self.assertEqual(pick("Universite de Montreal", ["Université de Montréal"]), "Université de Montréal")

    def test_different_school_never_matches(self):
        self.assertEqual(pick("Example University", ["Example University of Technology", "Other"]), "none")
        self.assertEqual(pick("University of Waterloo", ["University of Waterloo - Conrad Grebel"]), "none")

    def test_degrees(self):
        self.assertEqual(pick("BSc", ["Bachelor of Science", "Bachelor of Arts"]), "Bachelor of Science")
        self.assertEqual(pick("B.Sc.", ["Bachelor of Science"]), "Bachelor of Science")
        self.assertEqual(pick("PhD", ["Doctor of Philosophy (Ph.D.)"]), "Doctor of Philosophy (Ph.D.)")
        self.assertEqual(pick("Bachelor of Science", ["Bachelor of Arts", "Master of Science"]), "none")
        self.assertEqual(pick("Bachelor of Science", ["Bachelor's Degree", "Other"]), "Bachelor's Degree")
        self.assertEqual(pick("MSc", ["Bachelor's Degree", "Master's Degree"]), "Master's Degree")

    def test_discipline_not_confused(self):
        self.assertEqual(pick("Computer Science", ["Computer Engineering", "Computer Software Engineering"]), "none")
        self.assertEqual(pick("Computer Science", ["Computing Science", "Computer Engineering"]), "Computing Science")
        self.assertEqual(pick("Computer Science", ["Computer Science"]), "Computer Science")

    def test_coop_suffix_is_not_the_value(self):
        self.assertEqual(pick("Computer Science (Co-op)", ["Co-op"]), "none")
        self.assertEqual(pick("Computer Science (Co-op)", ["Computer Science"]), "Computer Science")

    def test_country_code_options(self):
        for opts in (["Canada +1", "United States +1", "United Kingdom +44"],
                     ["+1 (Canada)", "+1 (United States)", "+44 (United Kingdom)"],
                     ["Canada (+1)", "United States (+1)", "United Kingdom (+44)"]):
            self.assertEqual(pick("Canada", opts), opts[0])
            self.assertEqual(pick("United Kingdom", opts), opts[2])
        self.assertEqual(pick("Canada", ["Canada Day Islands +1", "Other +9"]), "none")
        self.assertEqual(pick("United States", ["United States Minor Outlying Islands +1", "United States +1"]),
                         "United States +1")
        self.assertEqual(pick("United States", ["United States Minor Outlying Islands +1", "Canada +1"]), "none")
        self.assertEqual(pick("Canada +1", ["Canada +1", "Canada (+1)"]), "Canada +1")

    def test_canadian_places(self):
        opts = ["Toronto, Ontario, Canada", "London, Ontario, Canada", "London, United Kingdom"]
        self.assertEqual(pick("Toronto, ON", opts), "Toronto, Ontario, Canada")
        self.assertEqual(pick("Toronto, ON, Canada", ["Toronto, Ontario"]), "Toronto, Ontario")
        self.assertEqual(pick("London, ON", opts), "London, Ontario, Canada")
        self.assertEqual(pick("London", opts), "ambiguous")  # two Londons: the human decides
        self.assertEqual(pick("Portland, OR", ["Portland, Maine"]), "none")

    def test_other_only_when_literal(self):
        self.assertEqual(pick("Example University", ["Other"]), "none")
        self.assertEqual(pick("Other", ["Example", "Other"]), "Other")

    def test_ties_list_at_most_three(self):
        m = match_option("London", ["London, ON", "London, UK", "London, KY", "London, OH"])
        self.assertEqual(m.status, "ambiguous")
        self.assertLessEqual(len(m.candidates), 3)
        self.assertIn("several options fit", m.note())

    def test_search_queries(self):
        self.assertEqual(search_queries("Toronto, ON, Canada"), ["Toronto, ON, Canada", "Toronto"])
        self.assertIn("Waterloo", search_queries("University of Waterloo"))


class MapperSafetyTests(unittest.TestCase):
    def test_degree_not_fuzzy_matched_to_other_degree(self):
        f = FormField("#d", "select", "Degree", options=["Bachelor of Arts", "Master of Science"])
        fill = _finalize(f, "Bachelor of Science", "profile")
        self.assertEqual(fill.source, "manual")
        self.assertIn("closest", fill.note)

    def test_degree_generic_level(self):
        f = FormField("#d", "select", "Degree", options=["High School", "Bachelor's Degree", "Other"])
        self.assertEqual(_finalize(f, "Bachelor of Science", "profile").value, "Bachelor's Degree")

    def test_tied_city_left_for_human(self):
        f = FormField("#c", "select", "Location (City)", options=["London, ON", "London, UK"])
        fill = _finalize(f, "London", "profile")
        self.assertEqual(fill.source, "manual")
        self.assertIn("several options fit", fill.note)

    def test_school_falls_to_other_never(self):
        f = FormField("#s", "select", "School", options=["Example University of Technology", "Other"])
        self.assertEqual(_finalize(f, "Example University", "profile").source, "manual")

    def test_yes_no_question_with_city_word_unaffected(self):
        f = FormField("#y", "select", "Are you located in this city?", options=["Yes", "No"])
        self.assertEqual(_finalize(f, "Yes", "profile").value, "Yes")


@unittest.skipUnless(HAVE_PW, "Playwright not installed")
class RemoteSearchBrowserTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from playwright.sync_api import sync_playwright
        cls.pw = sync_playwright().start()
        try:
            cls.browser = cls.pw.chromium.launch(headless=True)
        except Exception as e:  # browsers not installed
            cls.pw.stop()
            raise unittest.SkipTest(f"Chromium unavailable: {e}")

    @classmethod
    def tearDownClass(cls):
        cls.browser.close()
        cls.pw.stop()

    def setUp(self):
        self.page = self.browser.new_page()
        self.page.goto(PAGE.as_uri())
        self.frame = self.page.main_frame

    def tearDown(self):
        self.page.close()

    def _choose(self, sel, value):
        from job_applier.apply.combobox import choose
        why: list[str] = []
        ok = choose(self.frame, sel, value, why)
        shown = self.page.evaluate("s => { const e=document.querySelector(s).closest('.select__control').querySelector('.select__single-value'); return e ? e.textContent : ''; }", sel)
        return ok, shown, why

    def test_school_word_order_with_delayed_remote_search(self):
        self.assertEqual(self._choose("#school", "University of Waterloo")[:2], (True, "Waterloo, University of"))

    def test_city_province_abbreviation(self):
        self.assertEqual(self._choose("#city", "Toronto, ON, Canada")[:2], (True, "Toronto, Ontario, Canada"))

    def test_degree_generic_level_from_preloaded_list(self):
        self.assertEqual(self._choose("#degree", "Bachelor of Science")[:2], (True, "Bachelor's Degree"))

    def test_discipline_never_maps_to_other_discipline(self):
        ok, shown, why = self._choose("#discipline", "Computer Science")
        self.assertEqual((ok, shown), (True, "Computer Science"))
        self.page.evaluate("DATA.discipline.options = ['Computer Engineering', 'Computer Software Engineering', 'Other']")
        ok, shown2, why = self._choose("#discipline", "Computer Science")
        self.assertFalse(ok)
        self.assertEqual(shown2, "Computer Science")  # untouched: the earlier value stays, nothing new chosen
        self.assertTrue(any("option not in the list" in w for w in why), why)

    def test_ambiguous_city_left_alone(self):
        ok, shown, why = self._choose("#city", "London")
        self.assertFalse(ok)
        self.assertEqual(shown, "")
        self.assertTrue(any("several options fit" in w and "London" in w for w in why), why)

    def test_unknown_school_not_replaced_by_other(self):
        ok, shown, why = self._choose("#school", "Nowhere College")
        self.assertFalse(ok)
        self.assertEqual(shown, "")


if __name__ == "__main__":
    unittest.main()
