"""A115: Workday school/years/skills/upload fixes and the hidden-window launch arguments."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from job_applier import browser_launch
from job_applier.apply import mapper
from job_applier.apply.fields import SKILL_SEP, FormField, FormSnapshot
from job_applier.config import Settings, load_settings
from job_applier.models import Company, Experience, Job, Profile

try:
    from job_applier.apply import browser as B
    from job_applier.apply import combobox
    HAVE_PW = True
except ImportError:
    HAVE_PW = False


def _profile():
    return Profile(
        name="Alex Doe", location="Toronto, Canada",
        experiences=[Experience(id="u", kind="education", title="BSc", org="University of Exampleton",
                                start="2022-09", end="2027-05")],
        skills={"languages": ["C#", "Rust", "Python", "SQL"], "tools": ["Git", "BigQuery", "Jira"],
                "concepts": ["REST APIs", "unit testing"]})


def _plan(fields, desc="Use SQL and Python with BigQuery to build analytics."):
    job = Job(job_id="bdo:w:1", company_id="bdo", source="workday", source_job_id="1",
              title="Business Analyst", description_text=desc)
    return mapper.build_plan(FormSnapshot(page_url="https://x.myworkdayjobs.com/apply", fields=fields), job=job,
                             company=Company(company_id="bdo", name="BDO"), profile=_profile(), bank=[], llm=None)


def _by(plan):
    return {f.selector: f for f in plan.fills + plan.manual}


class SchoolTests(unittest.TestCase):
    def test_school_with_empty_list_placeholder_is_not_a_yes_no_question(self):
        for opts in ([], ["No Items."], ["No results"]):
            f = FormField("#education-4--school", "combobox", "School or University", required=True,
                          options=opts, searchable=True)
            got = _by(_plan([f]))["#education-4--school"]
            self.assertEqual((got.source, got.value), ("profile", "University of Exampleton"), opts)

    def test_real_yes_no_list_is_still_a_yes_no_question(self):
        f = FormField("#a", "select", "Do you attend a university?", options=["Yes", "No"])
        self.assertEqual(_by(_plan([f]))["#a"].source, "manual")


class YearTests(unittest.TestCase):
    def test_education_years_from_start_and_end(self):
        fields = [FormField("#education-4--firstYearAttended-dateSectionYear-input", "text", "From Year"),
                  FormField("#education-4--lastYearAttended-dateSectionYear-input", "text", "To (Actual or Expected) Year")]
        got = _by(_plan(fields))
        self.assertEqual(got[fields[0].selector].value, "2022")
        self.assertEqual(got[fields[1].selector].value, "2027")

    def test_a_work_year_box_is_left_alone(self):
        f = FormField("#workExperience-1--startDate-dateSectionYear-input", "text", "Year")
        self.assertEqual(_by(_plan([f]))[f.selector].source, "manual")


class SkillTests(unittest.TestCase):
    def test_skills_are_relevant_first_and_capped(self):
        f = FormField("#skills--skills", "combobox", "Type to Add Skills", searchable=True)
        got = _by(_plan([f]))["#skills--skills"]
        items = got.value.split(SKILL_SEP)
        self.assertEqual(got.source, "profile")
        self.assertEqual(set(items[:3]), {"SQL", "Python", "BigQuery"})
        self.assertLessEqual(len(items), mapper.MAX_SKILLS + 4)
        self.assertGreaterEqual(len(items), 5)
        self.assertEqual(items[-1] in ("REST APIs", "unit testing"), True)  # concepts last

    def test_choose_many_skips_misses_and_caps(self):
        class Frame:
            pass
        calls = []
        orig = combobox.choose
        combobox.choose = lambda fr, sel, v, why=None, *a, **k: (calls.append(v) or v not in ("Rust", "Git"))
        try:
            got = combobox.choose_many(Frame(), "#s", ["C#", "Rust", "Python", "Git", "SQL", "Jira", "A", "B", "C", "D", "E"])
        finally:
            combobox.choose = orig
        self.assertNotIn("Rust", got)
        self.assertEqual(len(got), 8)


class UploadTests(unittest.TestCase):
    def test_combined_slot_takes_the_resume(self):
        f = FormField('input[data-automation-id="file-upload-input-ref"]', "file", "Resume, Cover Letter and Transcript")
        got = _by(_plan([f]))[f.selector]
        self.assertIn("upload your resume", got.note)
        self.assertFalse(B._cover_only(f))

    def test_cover_only_and_transcript_stay_manual_in_the_plan(self):
        c = FormField("#c", "file", "Cover Letter")
        t = FormField("#t", "file", "Transcript")
        self.assertTrue(B._cover_only(c))
        got = _by(_plan([c, t]))
        self.assertIn("yourself", got["#c"].note)
        self.assertIn("yourself", got["#t"].note)

    @unittest.skipUnless(HAVE_PW, "playwright not installed")
    def test_playwright_attaches_resume_and_cover(self):
        with tempfile.TemporaryDirectory() as d:
            resume, cover = Path(d) / "resume.pdf", Path(d) / "cover.txt"
            resume.write_bytes(b"%PDF-1.4\n%%EOF\n")
            cover.write_text("Hello")
            with B._sync_playwright()() as pw:
                br = pw.chromium.launch(**browser_launch.launch_kwargs())
                page = br.new_page()
                page.set_content('<label>Resume, Cover Letter and Transcript<input type="file" id="a"></label>'
                                 '<label>Cover Letter<input type="file" id="b"></label>')
                snap = FormSnapshot(fields=[FormField("#a", "file", "Resume, Cover Letter and Transcript"),
                                            FormField("#b", "file", "Cover Letter")])
                done = B._upload(page.main_frame, snap, str(resume))
                done_c = B._upload_cover(page.main_frame, snap, str(cover))
                names = page.evaluate("[...document.querySelectorAll('input')].map(i => [...i.files].map(f => f.name))")
                br.close()
        self.assertEqual(done, ["Resume, Cover Letter and Transcript"])
        self.assertEqual(done_c, ["Cover Letter"])
        self.assertEqual(names, [["resume.pdf"], ["cover.txt"]])


class IdempotentTests(unittest.TestCase):
    def test_the_tool_never_presses_add_buttons(self):
        # Workday's Add (education, work experience, websites) is not a Next-type button: repeated runs reuse rows
        for text in ("Add", "Add Another", "Add Education"):
            self.assertIsNone(B._NEXT_RE.match(text))


class WindowTests(unittest.TestCase):
    def tearDown(self):
        browser_launch.configure("hidden")

    def test_default_is_new_headless(self):
        self.assertEqual(browser_launch.launch_kwargs(), {"headless": True, "channel": "chromium"})
        self.assertEqual(Settings(root=Path(".")).apply.browser_window, "hidden")

    def test_offscreen_and_visible(self):
        k = browser_launch.launch_kwargs(offscreen=True)
        self.assertFalse(k["headless"])
        self.assertIn("--disable-renderer-backgrounding", k["args"])  # A116: minimized, not parked off screen
        self.assertNotIn("--window-position=-32000,-32000", k["args"])
        browser_launch.configure("offscreen")
        self.assertIn("--disable-renderer-backgrounding", browser_launch.launch_kwargs()["args"])
        browser_launch.configure("visible")
        self.assertEqual(browser_launch.launch_kwargs(), {"headless": False})

    def test_attended_runs_stay_visible_and_headless_flag_wins(self):
        self.assertEqual(browser_launch.launch_kwargs(visible_needed=True), {"headless": False})
        self.assertTrue(browser_launch.launch_kwargs(visible_needed=True, force_hidden=True)["headless"])

    def test_bad_value_falls_back_and_settings_load(self):
        self.assertEqual(browser_launch.configure("nonsense"), "hidden")
        self.assertEqual(load_settings().apply.browser_window, "hidden")

    def test_only_headless_launches_escalate(self):
        self.assertTrue(browser_launch.can_escalate(browser_launch.launch_kwargs()))
        self.assertFalse(browser_launch.can_escalate(browser_launch.launch_kwargs(offscreen=True)))

    @unittest.skipUnless(HAVE_PW, "playwright not installed")
    def test_wants_escalation_only_for_walls(self):
        mk = lambda st, r: B.BrowserResult(st, B.Summary(url="u"), None, r)  # noqa: E731
        self.assertTrue(B._wants_escalation(mk("needs_human", "blocked")))
        self.assertTrue(B._wants_escalation(mk("needs_human", "captcha")))
        self.assertTrue(B._wants_escalation(mk("needs_human", "no_form")))
        self.assertFalse(B._wants_escalation(mk("needs_human", "login")))
        self.assertFalse(B._wants_escalation(mk("ready_to_review", "")))

    @unittest.skipUnless(HAVE_PW, "playwright not installed")
    def test_new_headless_chromium_really_launches_and_screenshots(self):
        with B._sync_playwright()() as pw:
            br = pw.chromium.launch(**browser_launch.launch_kwargs())
            page = br.new_page()
            page.set_content("<p>hi</p>")
            shot = page.screenshot()
            br.close()
        self.assertTrue(shot.startswith(b"\x89PNG"))


if __name__ == "__main__":
    unittest.main()
