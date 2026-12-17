"""Extractor label quality on a synthetic page (Lever card, Workable icon svg, Greenhouse 'Select...').
Offline: the fixture is loaded from disk into headless Chromium."""

from __future__ import annotations

import json
import unittest
from pathlib import Path

from job_applier.apply.extract_js import extract_script
from job_applier.apply.fields import parse_snapshot, tidy_label

try:
    import playwright.sync_api  # noqa: F401
    HAVE_PW = True
except ImportError:
    HAVE_PW = False

PAGE = Path(__file__).parent / "fixtures" / "label_patterns.html"


class TidyLabelTests(unittest.TestCase):
    def test_strips_markers_and_icon_text(self):
        self.assertEqual(tidy_label("Address SVGs not supported by this browser. *"), ("Address", True))
        self.assertEqual(tidy_label("Why us? (required)"), ("Why us?", True))
        self.assertEqual(tidy_label("Pronouns   Required"), ("Pronouns", True))
        self.assertEqual(tidy_label("Plain  label"), ("Plain label", False))

    def test_widget_text_after_asterisk_is_cut(self):
        self.assertEqual(tidy_label("Current location \u2731No location found...Loading"), ("Current location", True))
        self.assertEqual(tidy_label("Resume/CV \u2731ATTACH RESUME/CVCouldn't auto-read resume.Analyzing resume...Success!"),
                         ("Resume/CV", True))

    def test_parse_snapshot_cleans_and_sets_required(self):
        snap = parse_snapshot(json.dumps({"fields": [
            {"selector": "#a", "kind": "text", "label": "Address SVGs not supported by this browser.",
             "required": False}]}))
        self.assertEqual(snap.fields[0].label, "Address")


@unittest.skipUnless(HAVE_PW, "playwright not installed")
class ExtractorLabelTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from playwright.sync_api import sync_playwright
        cls.pw = sync_playwright().start()
        cls.browser = cls.pw.chromium.launch()
        page = cls.browser.new_page()
        page.goto(PAGE.as_uri())
        snap = parse_snapshot(json.dumps(page.evaluate(extract_script())))
        page.close()
        cls.by_name = {f.name: f for f in snap.fields}
        cls.by_sel = {f.selector: f for f in snap.fields}

    @classmethod
    def tearDownClass(cls):
        cls.browser.close()
        cls.pw.stop()

    def test_lever_card_uses_question_not_placeholder(self):
        f = self.by_name["cards[q1]"]
        self.assertEqual(f.label, "Why do you want to work at Example Co in Toronto?")
        self.assertTrue(f.required)
        self.assertEqual(self.by_name["cards[q2]"].label, "Describe a project you led")
        self.assertEqual(self.by_name["cards[q2]"].selector, "#q2")

    def test_workable_icon_text_not_in_label(self):
        f = self.by_name["address"]
        self.assertEqual(f.label, "Address")
        self.assertTrue(f.required)
        self.assertEqual(f.selector, "#addr")

    def test_label_outside_wrapper_beats_generic_placeholder(self):
        self.assertEqual(self.by_name["employer"].label, "Current employer?")

    def test_legend_cleaned(self):
        self.assertEqual(self.by_name["auth"].label, "Are you legally authorized to work in Canada?")

    def test_labelledby_beats_placeholder(self):
        f = self.by_name["pronouns"]
        self.assertEqual(f.label, "Preferred pronouns")
        self.assertTrue(f.required)

    def test_greenhouse_select_placeholder_not_label(self):
        f = self.by_sel["#q_visa"]
        self.assertEqual(f.label, "Will you now or in the future require visa sponsorship?")
        self.assertTrue(f.required)
        self.assertEqual(self.by_name["office"].label, "Which office would you prefer?")
        self.assertEqual(self.by_name["source"].label, "How did you hear about us?")
        self.assertEqual(self.by_name["source"].options, ["Referral"])

    def test_selectors_stable(self):
        f = self.by_name["first_name"]
        self.assertEqual((f.selector, f.label), ("#fn", "First name"))


if __name__ == "__main__":
    unittest.main()


@unittest.skipUnless(HAVE_PW, "playwright not installed")
class LeverWidgetLabelTests(unittest.TestCase):
    def test_lever_labels_exclude_widget_text(self):
        from playwright.sync_api import sync_playwright
        with sync_playwright() as pw:
            b = pw.chromium.launch()
            page = b.new_page()
            page.goto((Path(__file__).parent / "fixtures" / "lever_widgets.html").as_uri())
            snap = parse_snapshot(json.dumps(page.evaluate(extract_script())))
            b.close()
        by = {f.name: f for f in snap.fields}
        self.assertEqual(by["location"].label, "Current location")
        self.assertTrue(by["location"].required)
        self.assertEqual(by["resume"].label, "Resume/CV")
