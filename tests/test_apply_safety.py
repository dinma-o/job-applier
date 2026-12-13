"""Safety tests: first-page failure, submit confirmation, submit-button choice, yes/no guard, learned scope."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from job_applier.apply.answer_bank import BankEntry, LEARNED, load_bank, match_learned, save_learned
from job_applier.apply.fields import FormField, FormSnapshot
from job_applier.apply.mapper import build_plan
from job_applier.models import Experience, Job, Profile

try:
    import playwright.sync_api  # noqa: F401
    from job_applier.apply.browser import _find_submit, _looks_submitted, run_application
    from job_applier.apply.browser import _sync_playwright
    HAVE_PW = True
except ImportError:
    HAVE_PW = False


def _job():
    return Job(job_id="acme:x:1", company_id="acme", source="x", source_job_id="1", title="Intern")


def _plan(fields, *, bank=None, company="Acme", profile=None):
    profile = profile or Profile(
        name="Alex Doe", location="Toronto, Canada",
        experiences=[Experience(id="u", kind="education", title="BSc", org="State University",
                                start="2020-09", end="2024-05")])
    snap = FormSnapshot(page_url="https://x.example/apply", fields=fields)
    from job_applier.models import Company
    co = Company(company_id="acme", name=company) if company else None
    return build_plan(snap, job=_job(), company=co, profile=profile, bank=bank or [], llm=None)


def _values(plan):
    return {f.selector: f.value for f in plan.fills}


@unittest.skipUnless(HAVE_PW, "playwright not installed")
class FirstPageFailureTests(unittest.TestCase):
    def _run(self, url):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            return run_application(url, root / "prof", lambda s: None, resume_pdf="",
                                   screenshot_path=root / "s.png", approve=lambda s: "skip",
                                   hold=lambda: None, headless=True)

    def test_unreachable_url_fails_without_raising(self):
        res = self._run("http://127.0.0.1:9/")
        self.assertEqual((res.status, res.reason), ("failed", "site_error"))
        self.assertTrue(any("could not open" in n for n in res.summary.notes), res.summary.notes)

    def test_missing_file_fails_without_raising(self):
        res = self._run((Path(tempfile.gettempdir()) / "no-such-page-xyz.html").as_uri())
        self.assertEqual((res.status, res.reason), ("failed", "site_error"))


@unittest.skipUnless(HAVE_PW, "playwright not installed")
class SubmittedTests(unittest.TestCase):
    def test_positive(self):
        for url, body in [
            ("https://jobs.example.com/apply", "Thank you for applying!"),
            ("https://jobs.example.com/apply", "Your application has been submitted"),
            ("https://jobs.example.com/job/1/confirmation", ""),
            ("https://jobs.example.com/thank-you?x=1", ""),
            ("https://jobs.example.com/a/application-submitted/", ""),
            ("https://jobs.example.com/apply/success", ""),
        ]:
            self.assertTrue(_looks_submitted(url, body), url)

    def test_negative(self):
        for url in [
            "https://jobs.example.com/successfactors/apply?x=1",
            "https://jobs.example.com/thanksgiving-jobs/apply",
            "https://jobs.example.com/apply?next=confirmation",
            "https://jobs.example.com/apply?status=success",
            "https://success.example.com/apply",
            "https://jobs.example.com/apply#thank-you",
        ]:
            self.assertFalse(_looks_submitted(url, "Please review your answers"), url)


@unittest.skipUnless(HAVE_PW, "playwright not installed")
class FindSubmitTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._cm = _sync_playwright()()
        cls.pw = cls._cm.__enter__()
        cls.browser = cls.pw.chromium.launch(headless=True)

    @classmethod
    def tearDownClass(cls):
        cls.browser.close()
        cls._cm.__exit__(None, None, None)

    def _find(self, html):
        page = self.browser.new_page()
        try:
            page.set_content(html)
            found = _find_submit(page)
            return None if found is None else (found.inner_text() or found.get_attribute("value") or "").strip()
        finally:
            page.close()

    def test_linkedin_and_submit_application(self):
        html = ('<form><input name="a"><button type="button">Apply with LinkedIn</button>'
                '<button type="button">Submit application</button></form>')
        self.assertEqual(self._find(html), "Submit application")

    def test_only_login_style_button_gives_none(self):
        self.assertIsNone(self._find('<form><input name="a"><button type="button">Apply with LinkedIn</button></form>'))
        self.assertIsNone(self._find('<form><button type="submit">Apply using Google</button></form>'))
        self.assertIsNone(self._find("<button>Apply with Indeed</button>"))

    def test_generic_apply_is_not_a_submit(self):
        self.assertIsNone(self._find("<button>Apply</button>"))
        self.assertIsNone(self._find("<button>Autofill with resume</button>"))

    def test_type_submit_wins(self):
        html = '<form><input name="a"><button type="submit">Send it</button></form><button>Submit application</button>'
        self.assertEqual(self._find(html), "Send it")

    def test_ambiguous_returns_none(self):
        self.assertIsNone(self._find("<button>Submit</button><button>Finish</button>"))

    def test_ambiguous_prefers_the_filled_form(self):
        html = ('<form><button type="submit">Search</button></form>'
                '<form><input name="a"><button type="submit">Submit</button></form>')
        self.assertEqual(self._find(html), "Submit")

    def test_input_submit(self):
        self.assertEqual(self._find('<form><input name="a"><input type="submit" value="Go"></form>'), "Go")


class YesNoGuardTests(unittest.TestCase):
    def _one(self, field):
        plan = _plan([field])
        return _values(plan).get(field.selector), plan

    def test_reside_yes_no_select_gets_no_country(self):
        f = FormField("#a", "select", "Do you currently reside in Canada?", options=["Yes", "No"])
        value, plan = self._one(f)
        self.assertNotIn(value, ("Canada",))
        self.assertTrue(plan.manual)

    def test_attending_school_gets_no_school_name(self):
        f = FormField("#a", "radio", "Are you currently attending a school?", options=["Yes", "No"])
        value, plan = self._one(f)
        self.assertIsNone(value)
        self.assertTrue(plan.manual)

    def test_yes_no_sentence_without_options_on_choice_field(self):
        f = FormField("#a", "select", "Have you attended a college or university?", options=["Maybe", "Other"])
        self.assertIsNone(self._one(f)[0])

    def test_yes_no_sentence_in_a_plain_text_box_gets_no_country_or_school(self):
        for label in ("Do you currently reside in Canada?", "Are you currently attending a school?"):
            f = FormField("#t", "text", label)
            value, plan = self._one(f)
            self.assertIsNone(value, label)
            self.assertTrue(plan.manual, label)

    def test_a_plain_text_country_label_without_a_question_still_fills(self):
        self.assertEqual(self._one(FormField("#t", "text", "Country of residence"))[0], "Canada")

    def test_genuine_country_and_school_still_fill(self):
        c = FormField("#c", "select", "Country", options=["Canada", "United States"])
        s = FormField("#s", "text", "School")
        plan = _plan([c, s])
        vals = _values(plan)
        self.assertEqual(vals["#c"], "Canada")
        self.assertEqual(vals["#s"], "State University")


class LearnedScopeTests(unittest.TestCase):
    def _bank(self, d, rows):
        path = Path(d) / "bank.csv"
        path.write_text("question_pattern,answer,category,approved,last_used,source_job\n" + rows, encoding="utf-8")
        return path

    def test_old_csv_loads_global(self):
        with tempfile.TemporaryDirectory() as d:
            bank = load_bank(self._bank(d, "Favorite colour,Blue,learned,yes,,j1\n"))
            self.assertEqual(bank[0].scope, "")
            self.assertIsNotNone(match_learned(bank, "Favorite colour", scope="acme"))
            self.assertIsNotNone(match_learned(bank, "Favorite colour"))

    def test_scoped_entry_only_for_same_company(self):
        bank = [BankEntry("Favorite colour", "Blue", LEARNED, True, scope="acme")]
        self.assertIsNotNone(match_learned(bank, "Favorite colour", scope="Acme"))
        self.assertIsNone(match_learned(bank, "Favorite colour", scope="other"))
        self.assertIsNone(match_learned(bank, "Favorite colour"))

    def test_scope_round_trips_and_old_header_is_upgraded(self):
        with tempfile.TemporaryDirectory() as d:
            path = self._bank(d, "Q one,A,learned,yes,,j1\n")
            save_learned(path, [BankEntry("Q two", "B", LEARNED, True, scope="acme")])
            bank = load_bank(path)
            self.assertEqual([(e.question_pattern, e.scope) for e in bank], [("Q one", ""), ("Q two", "acme")])

    def test_mapper_respects_scope(self):
        f = FormField("#a", "text", "Favorite colour")
        bank = [BankEntry("Favorite colour", "Blue", LEARNED, True, scope="otherco")]
        self.assertNotIn("#a", _values(_plan([f], bank=bank)))
        bank = [BankEntry("Favorite colour", "Blue", LEARNED, True, scope="acme")]
        self.assertEqual(_values(_plan([f], bank=bank))["#a"], "Blue")

    def test_learned_legal_answer_is_still_flagged(self):
        f = FormField("#a", "select", "Will you now or in the future require sponsorship?", options=["Yes", "No"])
        bank = [BankEntry("Will you now or in the future require sponsorship?", "No", LEARNED, True)]
        plan = _plan([f], bank=bank)
        fill = next(x for x in plan.fills if x.selector == "#a")
        self.assertTrue(fill.needs_review)
        g = FormField("#b", "text", "I certify that the information above is true")
        bank = [BankEntry("I certify that the information above is true", "Yes", LEARNED, True)]
        self.assertTrue(next(x for x in _plan([g], bank=bank).fills if x.selector == "#b").needs_review)


if __name__ == "__main__":
    unittest.main()
