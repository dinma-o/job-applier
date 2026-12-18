"""Live-run fixes: resume-first autofill, file chip counts as filled, Yes/No button groups, non-input dropdowns,
city fallback, resume-first step, new-tab Apply. Synthetic fixtures only; offline."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from job_applier.apply.extract_js import extract_script
from job_applier.apply.fields import FieldFill, FillPlan, parse_snapshot
from job_applier.apply.fill_js import fill_script

try:
    import playwright.sync_api  # noqa: F401
    from job_applier.apply import browser, combobox
    HAVE_PW = True
except ImportError:
    HAVE_PW = False

FIX = Path(__file__).parent / "fixtures"
ASHBY = (FIX / "ashby_autofill_form.html").as_uri()


def _fill(selector, kind, label, value):
    return FieldFill(selector, kind, label, value, "profile")


def _snapshot(frame):
    return parse_snapshot(json.dumps(frame.evaluate(extract_script())))


@unittest.skipUnless(HAVE_PW, "playwright not installed")
class _Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.pdf = self.root / "Sample-Resume.pdf"
        self.pdf.write_bytes(b"%PDF-1.4 test")
        self.addCleanup(self.tmp.cleanup)

    def _page(self, url, fn):
        with browser._sync_playwright()() as pw:
            ctx = pw.chromium.launch_persistent_context(str(self.root / "p"), headless=True)
            try:
                page = ctx.new_page()
                page.goto(url)
                return fn(page)
            finally:
                ctx.close()


class AutofillFirstTests(_Base):
    @staticmethod
    def _plan(snap):
        by = {f.name or f.label: f for f in snap.fields}
        vals = {"_systemfield_name": "Alex Rivera", "_systemfield_email": "alex@example.com", "phone": "555-0100"}
        fills = [_fill(by[k].selector, by[k].kind, by[k].label, v) for k, v in vals.items() if k in by]
        return FillPlan(job_id="x", fills=fills)

    def test_typed_values_survive_the_resume_parser(self):
        seen = {}

        def go(page):
            frame = page.main_frame
            snap = _snapshot(frame)
            acc = browser.Summary(url=page.url)
            browser._fill_step(page, frame, snap, self._plan, str(self.pdf), acc)
            seen["vals"] = page.evaluate(
                "() => [_systemfield_name.value, _systemfield_email.value, phone.value]")
            seen["acc"] = acc
        self._page(ASHBY, go)
        self.assertEqual(seen["vals"], ["Alex Rivera", "alex@example.com", "555-0100"])
        self.assertNotIn("Resume", seen["acc"].required_empty)

    def test_wait_autofill_none_when_nothing_starts(self):
        def go(page):
            return browser._wait_autofill(page.main_frame, seconds=6)
        self.assertEqual(self._page((FIX / "mock_form.html").as_uri(), go), "none")

    def test_wait_autofill_completes(self):
        def go(page):
            page.main_frame.locator("#autofill_file").set_input_files(str(self.pdf))
            return browser._wait_autofill(page.main_frame, seconds=10)
        self.assertEqual(self._page(ASHBY, go), "completed")

    def test_refill_puts_back_a_cleared_required_field(self):
        def go(page):
            frame = page.main_frame
            snap = _snapshot(frame)
            plan = self._plan(snap)
            acc = browser.Summary(url=page.url)
            empty = browser._required_empty(frame, snap, set())
            self.assertIn("Name", empty)
            left = browser._refill_empty(page, frame, snap, plan, empty, set(), acc)
            return left, page.evaluate("() => _systemfield_name.value")
        left, val = self._page(ASHBY, go)
        self.assertEqual(val, "Alex Rivera")
        self.assertNotIn("Name", left)


class FileChipTests(_Base):
    def test_uploaded_file_counts_as_filled(self):
        def go(page):
            frame = page.main_frame
            snap = _snapshot(frame)
            self.assertIn("Resume", browser._required_empty(frame, snap, set()))
            ok: set[str] = set()
            done = browser._upload(frame, snap, str(self.pdf), None, ok)
            browser._wait_autofill(frame, seconds=10)  # the page re-renders the Resume box with a chip
            return done, ok, browser._required_empty(frame, snap, ok)
        done, ok, empty = self._page(ASHBY, go)
        self.assertTrue(done and ok)
        self.assertNotIn("Resume", empty)

    def test_filename_chip_counts_as_filled(self):
        def go(page):
            frame = page.main_frame
            return browser._required_empty(frame, _snapshot(frame), set())
        self.assertNotIn("Resume", self._page(ASHBY + "?chip=1", go))

    def test_hint_text_is_not_a_chip(self):
        def go(page):
            page.evaluate("() => { document.querySelector('#resume_box p').textContent = 'Accepted: .pdf, .docx'; }")
            frame = page.main_frame
            return browser._required_empty(frame, _snapshot(frame), set())
        self.assertIn("Resume", self._page(ASHBY, go))


class YesNoButtonTests(_Base):
    def test_group_is_extracted_as_radio_with_options(self):
        def go(page):
            return _snapshot(page.main_frame)
        snap = self._page(ASHBY, go)
        groups = [f for f in snap.fields if f.options == ["Yes", "No"]]
        self.assertEqual(len(groups), 1)
        g = groups[0]
        self.assertEqual(g.kind, "radio")
        self.assertTrue(g.required)
        self.assertIn("sponsorship", g.label)
        self.assertFalse([f for f in snap.fields if f.kind == "checkbox"])  # the hidden twin is not a field
        self.assertIn("_systemfield_name", [f.name for f in snap.fields])  # underscore names are real fields

    def test_fill_clicks_the_matching_button_and_gate_notices(self):
        def go(page):
            frame = page.main_frame
            snap = _snapshot(frame)
            g = [f for f in snap.fields if f.kind == "radio"][0]
            before = browser._required_empty(frame, snap, set())
            frame.evaluate(fill_script(FillPlan("x", fills=[_fill(g.selector, "radio", g.label, "No")]), alert=False))
            after = browser._required_empty(frame, snap, set())
            state = page.evaluate("() => Array.from(document.querySelectorAll('._yesno button')).map(b => [b.getAttribute('aria-pressed'), b.className])")
            frame.evaluate(fill_script(FillPlan("x", fills=[_fill(g.selector, "radio", g.label, "No")]), alert=False))
            again = page.evaluate("() => document.querySelectorAll('._yesno button')[1].getAttribute('aria-pressed')")
            frame.evaluate(fill_script(FillPlan("x", fills=[_fill(g.selector, "radio", g.label, "Yes")]), alert=False))
            flipped = page.evaluate("() => document.querySelectorAll('._yesno button')[0].getAttribute('aria-pressed')")
            vals = combobox.read_values(frame, snap)
            return g.label, before, after, state, again, flipped, vals[g.selector], page.evaluate("() => !!window.__submitted")
        label, before, after, state, again, flipped, read, submitted = self._page(ASHBY, go)
        self.assertIn(label, before)
        self.assertNotIn(label, after)
        self.assertEqual(state[0][0], "false")
        self.assertEqual(state[1][0], "true")
        self.assertIn("_active_x", state[1][1])
        self.assertEqual(again, "true")   # a second fill does not un-press it
        self.assertEqual(flipped, "true")
        self.assertEqual(read, "Yes")
        self.assertFalse(submitted)       # the click never sends the form

    def test_ordinary_two_button_row_is_not_a_group(self):
        def go(page):
            page.set_content('<label for="a">A</label><input id="a"><label for="b">B</label><input id="b">'
                             '<label for="c">C</label><input id="c"><div><button>Attach</button><button>Enter manually</button></div>')
            return _snapshot(page.main_frame)
        snap = self._page("about:blank", go)
        self.assertEqual([f.kind for f in snap.fields], ["text", "text", "text"])


class NonInputDropdownTests(_Base):
    CC = (FIX / "sr_country_code.html").as_uri()

    def test_country_code_div_is_chosen_by_clicking(self):
        def go(page):
            frame = page.main_frame
            why: list[str] = []
            ok = combobox.choose(frame, "#cc", "Canada +1", why)
            return ok, page.inner_text("#cc"), why
        ok, shown, why = self._page(self.CC, go)
        self.assertTrue(ok, why)
        self.assertEqual(shown, "Canada +1")

    def test_text_typed_non_input_falls_back_to_the_dropdown_path(self):
        def go(page):
            frame = page.main_frame
            snap = _snapshot(frame)
            plan = FillPlan("x", fills=[_fill("#cc", "text", "Country code", "Canada +1"),
                                        _fill("#first", "text", "First name", "Alex")])
            acc = browser.Summary(url=page.url)
            browser._fill_step(page, frame, snap, lambda s: plan, "", acc)
            return page.inner_text("#cc"), page.input_value("#first"), acc.notes
        shown, first, notes = self._page(self.CC, go)
        self.assertEqual((shown, first), ("Canada +1", "Alex"))
        self.assertFalse(any("Locator." in n for n in notes), notes)

    def test_failure_note_is_never_a_raw_playwright_error(self):
        def go(page):
            why: list[str] = []
            combobox.choose(page.main_frame, "#cc", "Narnia +99", why)
            return why
        why = self._page(self.CC, go)
        self.assertTrue(why)
        self.assertFalse(any("Locator." in w or "Error:" in w for w in why), why)

    def test_explain_hides_playwright_text(self):
        self.assertIn("cannot be typed", combobox._explain(
            Exception("Locator.fill: Element is not an <input>, <textarea> or [contenteditable] element\nCall log")))
        self.assertNotIn("Locator.", combobox._explain(Exception("Locator.click: something odd")))


class CityFallbackTests(_Base):
    PAGE = (FIX / "remote_search_combobox.html").as_uri()

    def _run(self, options, value, profile_city=""):
        def go(page):
            page.evaluate("o => { DATA.city.options = o; }", options)
            frame = page.main_frame
            plan = FillPlan("x", fills=[_fill("#city", "combobox", "Location (City)", value)])
            done, failed = combobox.fill_comboboxes(frame, plan, profile_city)
            shown = page.evaluate("() => { const e = document.querySelector('#city').closest('.select__control').querySelector('.select__single-value'); return e ? e.textContent : ''; }")
            return done, failed, shown
        return self._page(self.PAGE, go)

    def test_profile_city_is_tried_first(self):
        done, failed, shown = self._run(["Toronto, Ontario, Canada", "Ottawa, Ontario, Canada"],
                                        "Greater Waterloo Region", "Toronto")
        self.assertEqual((done, shown), (["Location (City)"], "Toronto, Ontario, Canada"))

    def test_starts_with_city_when_exact_match_misses(self):
        done, failed, shown = self._run(["Toronto Downtown, ON, Canada", "Ottawa, ON, Canada"], "Toronto, ON, Canada")
        self.assertEqual(shown, "Toronto Downtown, ON, Canada")
        self.assertFalse(failed)

    def test_different_places_stay_manual(self):
        done, failed, shown = self._run(["Toronto Downtown, ON, Canada", "Toronto East, ON, Canada"], "Toronto, ON, Canada")
        self.assertEqual(shown, "")
        self.assertTrue(failed and "several options fit" in failed[0], failed)


class ResumeFirstAndNewTabTests(_Base):
    def test_resume_first_step_advances_with_continue(self):
        seen = {}

        def make_plan(snap):
            seen.setdefault("snaps", []).append([f.kind for f in snap.fields])
            return FillPlan(job_id="x")
        res = browser.run_application(
            (FIX / "resume_first_step.html").as_uri(), self.root / "prof", make_plan, resume_pdf=str(self.pdf),
            screenshot_path=self.root / "s.png", approve=lambda s: "skip", hold=lambda: None,
            headless=True, unattended=True)
        self.assertEqual(res.status, "ready_to_review", res.summary.notes)
        self.assertEqual(seen["snaps"][0], ["file"])
        self.assertEqual(seen["snaps"][-1], ["file", "text", "text", "email", "tel"])
        self.assertEqual(len(res.summary.uploaded), 1)  # attached once, not again on step 2

    def test_href_less_apply_opens_form_in_new_tab(self):
        res = browser.run_application(
            (FIX / "apply_newtab_landing.html").as_uri(), self.root / "prof",
            lambda snap: FillPlan(job_id="x"), resume_pdf=str(self.pdf),
            screenshot_path=self.root / "s.png", approve=lambda s: "skip", hold=lambda: None,
            headless=True, unattended=True)
        self.assertEqual(res.status, "ready_to_review", res.summary.notes)


# ------------------------------------------------------------------ Greenhouse follow-ups (SpaceX live run)


class NumericRangeTests(unittest.TestCase):
    GPA = ["Not applicable/Do not recall"] + [f"{x / 10:.1f} out of 4.0" for x in range(40, 29, -1)] + ["Below 3.0 out of 4.0"]

    def pick(self, value, options):
        from job_applier.apply.combobox import match_numeric_range
        m = match_numeric_range(value, options)
        return m.option if m.status == "match" else m.status

    def test_point_grid_takes_highest_not_above(self):
        self.assertEqual(self.pick("3.75", self.GPA), "3.7 out of 4.0")
        self.assertEqual(self.pick("3.75 / 4.0", self.GPA), "3.7 out of 4.0")
        self.assertEqual(self.pick("4.0", self.GPA), "4.0 out of 4.0")
        self.assertEqual(self.pick("2.8", self.GPA), "Below 3.0 out of 4.0")

    def test_other_scale_is_converted(self):
        self.assertEqual(self.pick("4.5/5.0", self.GPA), "3.6 out of 4.0")

    def test_ranges(self):
        r = ["3.5 - 4.0", "3.0 - 3.49", "Below 3.0", "Not applicable"]
        self.assertEqual(self.pick("3.8", r), "3.5 - 4.0")
        self.assertEqual(self.pick("3.2", r), "3.0 - 3.49")
        self.assertEqual(self.pick("2.5", r), "Below 3.0")
        self.assertEqual(self.pick("3.9", ["3.7 or above", "Below 3.7"]), "3.7 or above")
        self.assertEqual(self.pick("85", ["90%+", "80% - 89%", "Below 80%"]), "80% - 89%")

    def test_boundary_and_junk_are_not_guessed(self):
        self.assertEqual(self.pick("3.5", ["3.5 - 4.0", "3.0 - 3.5"]), "ambiguous")
        self.assertEqual(self.pick("n/a", self.GPA), "none")
        self.assertEqual(self.pick("3.9", ["Not applicable", "Other"]), "none")


class TieBreakTests(unittest.TestCase):
    EDM = ["Riverton, Manitoba, Canada", "Riverton, England, United Kingdom", "Riverton, Kentucky, United States"]

    def test_province_and_country_break_the_tie(self):
        from job_applier.apply.combobox import tiebreak_location
        for loc in ("Riverton, Manitoba, Canada", "Riverton, MB, Canada", "Riverton, MB"):
            m = tiebreak_location("Riverton", self.EDM, loc)
            self.assertEqual(m.option, "Riverton, Manitoba, Canada", loc)

    def test_no_agreement_stays_a_tie(self):
        from job_applier.apply.combobox import tiebreak_location
        self.assertIsNone(tiebreak_location("Riverton", self.EDM, ""))
        self.assertIsNone(tiebreak_location("Riverton", self.EDM, "Paris, France"))
        self.assertIsNone(tiebreak_location("Riverton", self.EDM, "Riverton"))  # city alone says nothing
        two_canadian = ["Riverton, Manitoba, Canada", "Riverton, Ontario, Canada"]
        self.assertIsNone(tiebreak_location("Riverton", two_canadian, "Toronto, Canada"))  # country ties


class RemoteSearchBoxTests(_Base):
    PAGE = (FIX / "remote_search_combobox.html").as_uri()

    def test_school_with_a_rendered_page_of_options_is_marked_searchable(self):
        from job_applier.apply.fields import FormField, FormSnapshot

        def go(page):
            page.evaluate("() => { DELAY = 0; DATA.school.preload = true; DATA.school.options = ['Aardvark College', 'Exampleton, University of']; }")
            snap = FormSnapshot(fields=[FormField("#school", "combobox", "School", required=True),
                                        FormField("#degree", "combobox", "Degree", required=True)])
            combobox.populate_options(page.main_frame, snap)
            return [(f.label, f.searchable, len(f.options)) for f in snap.fields]
        got = self._page(self.PAGE, go)
        self.assertEqual(got[0], ("School", True, 2))   # options present but only a page of the index
        self.assertEqual(got[1][:2], ("Degree", False))  # a short fixed list stays a plain select

    def test_long_unlabelled_list_is_searchable(self):
        from job_applier.apply.fields import FormField, FormSnapshot

        def go(page):
            page.evaluate("() => { DELAY = 0; DATA.degree.options = Array.from({length: 40}, (_, i) => 'Option ' + i); }")
            snap = FormSnapshot(fields=[FormField("#degree", "combobox", "Degree", required=True)])
            combobox.populate_options(page.main_frame, snap)
            return snap.fields[0].searchable
        self.assertTrue(self._page(self.PAGE, go))

    def test_school_is_typed_and_picked_among_variants(self):
        def go(page):
            page.evaluate("() => { DATA.school.options = ['University of Exampleton', 'University of Exampleton - Northfield Campus', 'Exampleton College']; }")
            why: list[str] = []
            ok = combobox.choose(page.main_frame, "#school", "University of Exampleton", why)
            return ok, page.inner_text("#school >> xpath=ancestor::div[contains(@class,'select__control')]"), why
        ok, shown, why = self._page(self.PAGE, go)
        self.assertTrue(ok, why)
        self.assertIn("University of Exampleton", shown)
        self.assertNotIn("Northfield", shown)

    def test_unlisted_school_is_not_replaced(self):
        def go(page):
            page.evaluate("() => { DATA.school.options = ['University of Exampletown', 'Exampleton College']; }")
            why: list[str] = []
            return combobox.choose(page.main_frame, "#school", "University of Exampleton", why), why
        ok, why = self._page(self.PAGE, go)
        self.assertFalse(ok)
        self.assertTrue(why)

    def test_city_tie_broken_by_profile_location_else_manual(self):
        edm = TieBreakTests.EDM

        def run(loc):
            def go(page):
                page.evaluate("o => { DATA.city.options = o; }", edm)
                plan = FillPlan("x", fills=[_fill("#city", "combobox", "Location (City)", "Riverton")])
                done, failed = combobox.fill_comboboxes(page.main_frame, plan, "Riverton", loc)
                shown = page.evaluate("() => { const e = document.querySelector('#city').closest('.select__control').querySelector('.select__single-value'); return e ? e.textContent : ''; }")
                return done, failed, shown
            return self._page(self.PAGE, go)
        done, failed, shown = run("Riverton, Manitoba, Canada")
        self.assertEqual((shown, failed), ("Riverton, Manitoba, Canada", []))
        done, failed, shown = run("")
        self.assertEqual(shown, "")
        self.assertTrue(failed and "several options fit" in failed[0], failed)


class FillPlanNoteTests(unittest.TestCase):
    def test_left_for_you_lines_carry_the_reason(self):
        from types import SimpleNamespace
        from job_applier.config import Settings
        from job_applier.models import Job
        from job_applier.packet import export as ex
        tmp = Path(tempfile.mkdtemp())
        job = Job(job_id="acme:x:1", company_id="acme", source="x", source_job_id="1", title="Engineer",
                  url="https://example.invalid/1", location="Toronto", description_text="d")
        ok = SimpleNamespace(label="Email", selector="#e", source="profile", value="SECRET", needs_review=False, note="")
        bad = SimpleNamespace(label="School", selector="#s", source="manual", value="", needs_review=True,
                              note="no matching option; closest: Example University")
        bare = SimpleNamespace(label="Portfolio", selector="#p", source="manual", value="", needs_review=False, note="")
        plan = SimpleNamespace(page_url="https://example.invalid/apply", fills=[ok], manual=[bad, bare])
        text = ex.write_fill_plan(Settings(root=tmp), job, "Acme", plan).read_text()
        self.assertIn("- School -> manual (needs review): no matching option; closest: Example University", text)
        self.assertIn("- Portfolio -> manual", text)
        self.assertIn("- Email -> profile", text)
        self.assertNotIn("SECRET", text)


if __name__ == "__main__":
    unittest.main()
