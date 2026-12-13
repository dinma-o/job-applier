"""Learning from your answers: diff, save/replace, and precedence over the generic rules."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from job_applier.apply.answer_bank import (LEARNED, BankEntry, load_bank, match, match_learned, save_learned)
from job_applier.apply.fields import FieldFill, FillPlan, FormField, FormSnapshot
from job_applier.apply.learn import diff_answers


def snap(*fields):
    return FormSnapshot(fields=list(fields))


class DiffTest(unittest.TestCase):
    def setUp(self):
        self.sponsor = FormField("#s", "combobox", "Will you require sponsorship for a visa?",
                                 options=["No", "Yes, but not one of the visas listed here"])
        self.blank = FormField("#b", "combobox", "Are you subject to any employment agreements?", options=["Yes", "No"])
        self.name = FormField("#n", "text", "First Name")
        self.why = FormField("#w", "textarea", "Why do you want to work at GitLab?")
        self.plan = FillPlan(job_id="j", fills=[
            FieldFill("#s", "combobox", self.sponsor.label, "No", "profile"),
            FieldFill("#n", "text", "First Name", "Alex", "profile")])

    def diff(self, values):
        return diff_answers(self.plan, snap(self.sponsor, self.blank, self.name, self.why), values,
                            job_id="j", company_name="GitLab")

    def test_unchanged_answers_are_not_learned(self):
        self.assertEqual(self.diff({"#s": "No", "#n": "Alex"}), [])

    def test_blank_you_filled_is_learned_and_ready(self):
        out = self.diff({"#s": "No", "#b": "No"})
        self.assertEqual([(e.question_pattern, e.answer, e.approved, e.category) for e in out],
                         [(self.blank.label, "No", True, LEARNED)])

    def test_correction_of_a_wrong_answer_is_learned(self):
        out = self.diff({"#s": "Yes, but not one of the visas listed here"})
        self.assertEqual(out[0].answer, "Yes, but not one of the visas listed here")
        self.assertTrue(out[0].approved)

    def test_long_or_company_specific_text_waits_for_approval(self):
        out = self.diff({"#w": "I like it because " * 20})
        self.assertFalse(out[0].approved)

    def test_partial_widget_text_is_not_a_change(self):
        plan = FillPlan(job_id="j", fills=[FieldFill("#c", "combobox", "Country", "Canada +1", "profile")])
        f = FormField("#c", "combobox", "Country")
        self.assertEqual(diff_answers(plan, snap(f), {"#c": "+1"}, job_id="j"), [])


class WorkdayShapeTest(unittest.TestCase):
    def test_repeated_pill_text_collapses(self):
        from job_applier.apply.combobox import _collapse_repeat
        self.assertEqual(_collapse_repeat("Canada (+1) Canada (+1)"), "Canada (+1)")
        self.assertEqual(_collapse_repeat("Company Website Company Website"), "Company Website")
        self.assertEqual(_collapse_repeat("Job Board"), "Job Board")

    def test_widget_text_that_extends_the_planned_value_is_not_a_change(self):
        plan = FillPlan(job_id="j", fills=[FieldFill("#c", "combobox", "Country Phone Code", "Canada", "profile")])
        f = FormField("#c", "combobox", "Country Phone Code")
        self.assertEqual(diff_answers(plan, snap(f), {"#c": "Canada (+1)"}, job_id="j"), [])


class BankTest(unittest.TestCase):
    def test_save_replaces_same_question_and_learned_beats_generic(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "bank.csv"
            q = "Will you require sponsorship for a visa?"
            save_learned(path, [BankEntry(q, "No", LEARNED, True)])
            save_learned(path, [BankEntry(q, "Yes, but not one of the visas listed here", LEARNED, True)])
            bank = load_bank(path)
            self.assertEqual(len(bank), 1)
            self.assertEqual(match_learned(bank, q).answer, "Yes, but not one of the visas listed here")
            self.assertIsNone(match_learned(bank, "something else"))

    def test_unapproved_learned_entry_is_not_used(self):
        self.assertIsNone(match_learned([BankEntry("Q one here", "x", LEARNED, False)], "Q one here"))


if __name__ == "__main__":
    unittest.main()


class WorkdayMappingTest(unittest.TestCase):
    """Rules must read the label, not just the internal field name ('countryRegion' is not a country)."""

    def test_rules_pick_the_right_field(self):
        from job_applier.apply.mapper import _match_rule
        cases = [("Province or Territory", "countryRegion", "province"), ("Phone Extension", "extension", "phone_ext"),
                 ("Country Phone Code", "countryPhoneCode", "phone_code"), ("Phone Device Type", "phoneType", "phone_type"),
                 ("City", "city", "city_only"), ("Country", "country", "country"), ("Phone Number", "phoneNumber", "phone")]
        for label, name, want in cases:
            rule = _match_rule(FormField("#x", "combobox", label, name=name))
            self.assertEqual(rule.key if rule else None, want, label)


class QuestionnaireLabelTest(unittest.TestCase):
    """A dropdown whose accessible name is only "Select One Required" must be labelled by the question beside it."""

    def test_label_comes_from_the_question_next_to_the_button(self):
        try:
            from playwright.sync_api import sync_playwright
        except ImportError:
            self.skipTest("playwright not installed")
        import json
        from job_applier.apply.extract_js import extract_script
        from job_applier.apply.fields import parse_snapshot
        html = """<main>
          <div><div>Are you eligible to work in the country in which this position is located?*</div>
            <div><button type="button" aria-haspopup="listbox" id="q1" aria-label="Select One Required">Select One</button></div></div>
          <div><div>Have you signed a non-compete agreement?*</div>
            <div><button type="button" aria-haspopup="listbox" id="q2" aria-label="Select One Required">Select One</button></div></div>
          <div><label for="q3">Province or Territory</label><button type="button" aria-haspopup="listbox" id="q3"
            aria-label="Province or Territory Select One Required">Select One</button></div></main>"""
        with sync_playwright() as pw:
            b = pw.chromium.launch(headless=True)
            page = b.new_page()
            page.set_content(html)
            snap = parse_snapshot(json.dumps(page.evaluate(extract_script())))
            b.close()
        labels = {f.selector: f.label for f in snap.fields}
        self.assertEqual(labels["#q1"], "Are you eligible to work in the country in which this position is located?")
        self.assertEqual(labels["#q2"], "Have you signed a non-compete agreement?")
        self.assertEqual(labels["#q3"], "Province or Territory")  # a proper <label> still wins
        self.assertEqual(len(snap.fields), 3)

    def test_affirmative_sentence_becomes_yes_on_yes_no_lists(self):
        from job_applier.apply.mapper import _finalize
        f = FormField("#x", "combobox", "Are you eligible to work?", options=["Yes", "No"])
        fill = _finalize(f, "Authorized to work in Canada", "profile", review=True)
        self.assertEqual((fill.value, fill.needs_review), ("Yes", True))


class AuthorizationCountryTest(unittest.TestCase):
    def _plan(self, label, location="Montreal, Quebec"):
        from job_applier.apply.mapper import build_plan
        from job_applier.models import Job, Profile
        prof = Profile(name="A B", fixed_answers={"work_authorization": "Authorized to work in Canada"})
        job = Job(job_id="j", company_id="c", source="s", source_job_id="1", title="T", location=location)
        snap = FormSnapshot(fields=[FormField("#a", "combobox", label, options=["Yes", "No"])])
        return build_plan(snap, job=job, company=None, profile=prof, bank=[], llm=None)

    def test_generic_question_on_a_canadian_job_is_yes_and_flagged(self):
        plan = self._plan("Are you eligible to work in the country in which this position is located?")
        self.assertEqual([(f.value, f.needs_review) for f in plan.fills], [("Yes", True)])

    def test_question_about_another_country_is_never_answered_yes(self):
        plan = self._plan("Are you legally authorized to work in the United States?")
        self.assertEqual(plan.fills, [])
        self.assertIn("authorized in canada", plan.manual[0].note.lower())

    def test_generic_question_on_a_us_job_is_left_to_you(self):
        plan = self._plan("Are you eligible to work in the country in which this position is located?",
                          location="San Jose, California")
        self.assertEqual(plan.fills, [])


class ExtractorLabelRegressionTest(unittest.TestCase):
    def _snap(self, html):
        try:
            from playwright.sync_api import sync_playwright
        except ImportError:
            self.skipTest("playwright not installed")
        import json
        from job_applier.apply.extract_js import extract_script
        from job_applier.apply.fields import parse_snapshot
        with sync_playwright() as pw:
            b = pw.chromium.launch(headless=True)
            page = b.new_page()
            page.set_content(html)
            snap = parse_snapshot(json.dumps(page.evaluate(extract_script())))
            b.close()
        return snap

    def test_a_filled_dropdown_is_still_named_by_its_question(self):
        snap = self._snap("""<div><div>Are you eligible to work here?*</div><div>
            <button type="button" aria-haspopup="listbox" id="q1" aria-label="Yes Required">Yes</button></div></div>""")
        self.assertEqual(snap.fields[0].label, "Are you eligible to work here?")

    def test_date_parts_carry_the_question(self):
        snap = self._snap("""<div><div>What is your expected graduation date?*</div><div>
            <input id=m aria-label="Month"><span>/</span><input id=d aria-label="Day"><span>/</span><input id=y aria-label="Year"></div></div>""")
        self.assertEqual([f.label for f in snap.fields], [
            "What is your expected graduation date? Month", "What is your expected graduation date? Day",
            "What is your expected graduation date? Year"])

    def test_placeholder_labels_are_never_learned(self):
        from job_applier.apply.learn import diff_answers
        from job_applier.apply.fields import FillPlan
        snap = FormSnapshot(fields=[FormField("#a", "combobox", "Yes Required"), FormField("#b", "text", "Month"),
                                    FormField("#c", "text", "Notice period")])
        out = diff_answers(FillPlan(job_id="j", fills=[], manual=[]), snap, {"#a": "Yes", "#b": "6", "#c": "2 weeks"}, job_id="j")
        self.assertEqual([e.question_pattern for e in out], ["Notice period"])
