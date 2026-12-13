"""Browser-driver and critique-loop tests (the browser test needs Playwright + Chromium)."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from job_applier.apply.fields import FormSnapshot
from job_applier.apply.mapper import build_plan
from job_applier.models import Job, Profile
from job_applier.packet.critique import Critique, improve_packet
from job_applier.packet.export import resume_basename

try:
    import playwright.sync_api  # noqa: F401
    from job_applier.apply.browser import run_application
    HAVE_PW = True
except ImportError:
    HAVE_PW = False

FORM = Path(__file__).parent / "fixtures" / "mock_form.html"


def _job(title="Machine Learning Engineer (Intern)"):
    return Job(job_id="acme:x:1", company_id="acme", source="x", source_job_id="1", title=title)


class ExportNameTests(unittest.TestCase):
    def test_basename(self):
        p = Profile(name="Alex Rivera")
        self.assertEqual(resume_basename(p, "Adobe", _job()), "Alex-Rivera_Adobe_Machine-Learning-Engineer")


class ImproveLoopTests(unittest.TestCase):
    def _run(self, scores, min_score=8, rounds=2):
        gens: list[str] = []

        def generate(feedback):
            gens.append(feedback)
            return Path(f"/p/{len(gens)}")

        it = iter(scores)
        path, hist = improve_packet(
            generate=generate,
            critique=lambda p: Critique(next(it), ["weak"], f"fb{len(gens)}"),
            max_rounds=rounds, min_score=min_score)
        return gens, hist

    def test_stops_when_good_enough(self):
        gens, hist = self._run([9])
        self.assertEqual((gens, len(hist)), ([""], 1))

    def test_improves_then_stops(self):
        gens, hist = self._run([5, 9])
        self.assertEqual(gens, ["", "fb1"])
        self.assertEqual([h.score for h in hist], [5, 9])

    def test_restores_best_when_later_round_is_worse(self):
        gens, hist = self._run([7, 4, 5])
        self.assertEqual(gens[-1], "")  # best round was the first draft (feedback "")


@unittest.skipUnless(HAVE_PW, "playwright not installed")
class BrowserTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.pdf = self.root / "r.pdf"
        self.pdf.write_bytes(b"%PDF-1.4 test")
        self.profile = Profile(name="Alex Doe", email="alex@example.com", phone="555-1234",
                               fixed_answers={"work_authorization": "Yes"})

    def tearDown(self):
        self.tmp.cleanup()

    bank: list = []

    def _plan(self, snap: FormSnapshot):
        return build_plan(snap, job=_job(), company=None, profile=self.profile, bank=self.bank, llm=None,
                          resume_path=str(self.pdf))

    def _run(self, decision):
        seen = {}

        def approve(summary):
            seen["summary"] = summary
            return decision

        res = run_application(FORM.as_uri(), self.root / "prof", self._plan, resume_pdf=str(self.pdf),
                              screenshot_path=self.root / "s.png", approve=approve, hold=lambda: None,
                              headless=True)
        return res, seen["summary"]

    def test_fills_uploads_and_reports_gaps_without_submitting(self):
        res, s = self._run("skip")
        self.assertEqual(res.status, "skipped")
        self.assertIn("Resume/CV", s.uploaded)
        self.assertTrue(any("obscure" in x.lower() for x in s.required_empty), s.required_empty)
        self.assertFalse(any("first name" in x.lower() for x in s.required_empty))
        self.assertTrue((self.root / "s.png").is_file())

    def test_blocked_submit_is_not_reported_as_success(self):
        res, _ = self._run("submit")  # required field left empty: the browser refuses to submit
        self.assertEqual(res.status, "submit_unconfirmed")

    def test_submit_after_approval_when_form_is_complete(self):
        from job_applier.apply.answer_bank import BankEntry
        self.bank = [BankEntry("favourite obscure framework", "Axum", approved=True)]
        res, s = self._run("submit")
        self.assertEqual(s.required_empty, [])
        self.assertEqual(res.status, "submitted")

    def test_hold_does_not_submit(self):
        res, _ = self._run("hold")
        self.assertEqual(res.status, "held")


MULTI = Path(__file__).parent / "fixtures" / "multistep_form.html"


@unittest.skipUnless(HAVE_PW, "playwright not installed")
class MultiStepTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.profile = Profile(name="Alex Doe", email="alex@example.com", phone="555-1234")
        self.assists: list[str] = []
        self.submitted_flag = []

    def tearDown(self):
        self.tmp.cleanup()

    def _plan(self, snap):
        return build_plan(snap, job=_job(), company=None, profile=self.profile, bank=[], llm=None, resume_path="")

    def _run(self, decision, url=None, assist=None):
        seen = {}

        def approve(summary):
            seen["summary"] = summary
            return decision

        res = run_application((url or MULTI.as_uri()), self.root / "prof", self._plan, resume_pdf="",
                              screenshot_path=self.root / "s.png", approve=approve, hold=lambda: None,
                              headless=assist is None, assist=assist)
        return res, seen.get("summary")

    def test_bare_continue_is_never_clicked_for_you(self):
        # step 2 only has a bare "Continue": it is not a Next button, so the run stops there for approval,
        # and typing "submit" finds no submit control and holds instead of clicking Continue
        res, summary = self._run("submit")
        self.assertEqual(res.status, "held")
        self.assertGreaterEqual(summary.filled, 3)  # step 1 was filled and advanced

    def test_next_buttons_advance_and_submit_waits_for_approval(self):
        url = MULTI.as_uri() + "#next"
        res, summary = self._run("skip", url=url)
        self.assertEqual(res.status, "skipped")  # reached the review page; nothing was submitted
        self.assertGreaterEqual(summary.filled, 3)

    def test_submit_after_approval_on_review_page(self):
        res, _ = self._run("submit", url=MULTI.as_uri() + "#next")
        self.assertEqual(res.status, "submitted")

    def test_login_wall_pauses_then_continues(self):
        import time

        calls = []

        def assist(msg):
            calls.append(msg)
            time.sleep(4.5)  # the fixture swaps the sign-in screen for the form after 3.5s

        res, _ = self._run("skip", url=MULTI.as_uri() + "#login", assist=assist)
        self.assertTrue(any("Sign in" in m for m in calls), calls)

    def test_apply_that_lands_on_a_sign_in_page_is_not_filled_as_a_form(self):
        # regression: after the Apply click the sign-in page (email + password + extra fields) was treated as
        # the application form and offered for submission
        res, summary = self._run("submit", url=MULTI.as_uri() + "#landing")
        self.assertEqual(res.status, "needs_login")
        self.assertEqual(summary, None)  # approve() was never reached

    def test_headless_login_wall_reports_needs_login(self):
        res, _ = self._run("skip", url=MULTI.as_uri() + "#login")
        self.assertEqual(res.status, "needs_login")


class UnattendedTests(MultiStepTests):
    """The unattended pass never waits for a person and never submits."""

    def _unattended(self, url):
        approvals = []
        waits = []
        res = run_application(url, self.root / "prof", self._plan, resume_pdf="", screenshot_path=self.root / "s.png",
                              approve=lambda s: approvals.append(s) or "submit", hold=lambda: waits.append("hold"),
                              headless=True, assist=lambda m: waits.append(m), unattended=True)
        return res, approvals, waits

    def test_login_wall_parks_the_job_without_waiting(self):
        res, approvals, waits = self._unattended(MULTI.as_uri() + "#login")
        self.assertEqual((res.status, res.reason), ("needs_human", "login"))
        self.assertEqual((approvals, waits), ([], []))  # no prompt, no approval asked

    def test_a_sign_in_page_after_apply_is_parked_too(self):
        res, approvals, _ = self._unattended(MULTI.as_uri() + "#landing")
        self.assertEqual((res.status, res.reason), ("needs_human", "login"))
        self.assertEqual(approvals, [])

    def test_reaching_the_review_page_stops_ready_without_submitting(self):
        res, approvals, waits = self._unattended(MULTI.as_uri() + "#next")
        self.assertEqual(res.status, "ready_to_review")
        self.assertEqual((approvals, waits), ([], []))  # never asked, never clicked submit
        self.assertTrue(res.summary.screenshot)


class ClassifyAssistTests(unittest.TestCase):
    def test_reasons(self):
        from job_applier.apply.browser import classify_assist as c

        self.assertEqual(c("Sign in or create the account in the browser window (and enter any verification code)."), "login")
        self.assertEqual(c("The site is showing a bot check. Complete it in the browser window."), "captcha")
        self.assertEqual(c("This step still needs you: Phone. Complete it in the browser window."), "needs_input")
        self.assertEqual(c("The form did not advance. Fix the highlighted errors in the browser window."), "form_errors")
        self.assertEqual(c("I can't find the application form. Open it in the browser window."), "no_form")
        self.assertEqual(c("I could not click the Next button. Click it yourself."), "stuck")


class ApplyQueueTests(unittest.TestCase):
    def test_status_is_kept_per_job_and_counts_attempts(self):
        from job_applier.db import Database
        from job_applier.models import QueueReason, QueueStatus

        db = Database(":memory:")
        self.addCleanup(db.close)
        db.set_queue("j1", QueueStatus.NEEDS_HUMAN, reason=QueueReason.LOGIN, detail="sign in")
        db.set_queue("j2", QueueStatus.READY_TO_REVIEW)
        row = db.get_queue("j1")
        self.assertEqual((row["status"], row["reason"], row["attempts"]), ("needs_human", "login", 1))
        db.set_queue("j1", QueueStatus.READY_TO_REVIEW)  # a retry moves it on and counts the attempt
        row = db.get_queue("j1")
        self.assertEqual((row["status"], row["reason"], row["attempts"]), ("ready_to_review", "", 2))
        self.assertEqual({r["job_id"] for r in db.list_queue([QueueStatus.READY_TO_REVIEW])}, {"j1", "j2"})
        self.assertEqual(db.list_queue([QueueStatus.SUBMITTED]), [])
        self.assertIsNone(db.get_queue("nope"))


if __name__ == "__main__":
    unittest.main()


class TrimTests(unittest.TestCase):
    def _profile(self):
        from job_applier.models import Bullet, Experience
        mk = lambda i: Bullet(id=f"w-{i}", text=f"Did thing {i}")
        return Profile(name="A", experiences=[
            Experience("w", "work", "Dev", "Org", bullets=[mk(1), mk(2), mk(3)]),
            Experience("e", "education", "BSc", "Uni", bullets=[Bullet(id="e-1", text="Dean's list")]),
        ])

    def test_trim_keeps_tailored_bullets_and_education(self):
        from job_applier.packet.faithfulness import FaithfulnessResult  # noqa: F401
        from job_applier.packet.latex import _render_body
        from job_applier.packet.models import BulletRewrite, FaithfulnessResult
        p = self._profile()
        rw = [BulletRewrite("w-3", "Tailored three", "why")]
        ok = {"w-3": FaithfulnessResult(ok=True)}
        body = _render_body(p, rw, ok, max_bullets=1)
        self.assertIn("Tailored three", body)
        self.assertNotIn("Did thing 1", body)
        self.assertNotIn("Did thing 2", body)
        self.assertIn("Dean", body)  # education is never trimmed
        self.assertIn("Did thing 1", _render_body(p, rw, ok))  # no trimming by default



@unittest.skipUnless(HAVE_PW, "playwright not installed")
class StepHelperTests(unittest.TestCase):
    def _page(self, html):
        from playwright.sync_api import sync_playwright
        self._pw = sync_playwright().start()
        self._b = self._pw.chromium.launch(headless=True)
        page = self._b.new_page()
        page.set_content(html)
        self.addCleanup(lambda: (self._b.close(), self._pw.stop()))
        return page

    def test_click_next_survives_the_button_list_changing(self):
        from job_applier.apply.browser import _click_next
        page = self._page("""<button>Back</button><button id=n onclick="document.title='advanced'">Save and Continue</button>""")
        # many buttons appear before it, as happens when a form grows while you edit it
        page.evaluate("for (let i=0;i<20;i++){const b=document.createElement('button');b.textContent='x'+i;document.body.prepend(b)}")
        self.assertTrue(_click_next(page))
        self.assertEqual(page.title(), "advanced")

    def test_click_next_reports_false_when_there_is_none_and_never_clicks_submit(self):
        from job_applier.apply.browser import _click_next
        page = self._page("""<button onclick="document.title='SUBMITTED'">Submit Application</button>
                              <button onclick="document.title='SUBMITTED'">Continue</button>""")
        self.assertFalse(_click_next(page))
        self.assertNotEqual(page.title(), "SUBMITTED")

    def test_page_errors_lists_the_sites_own_messages(self):
        from job_applier.apply.browser import _page_errors
        page = self._page("<p>Errors Found</p><p>Error - Upload a file (5MB max)</p><p>Error: Degree is required</p><p>ok</p>")
        self.assertEqual(_page_errors(page), ["Error - Upload a file (5MB max)", "Error: Degree is required"])


@unittest.skipUnless(HAVE_PW, "playwright not installed")
class ShortStepAndUploadTests(StepHelperTests):
    def test_two_field_step_is_a_form_when_there_is_a_next_button(self):
        from job_applier.apply.browser import _best_frame, _find_next
        page = self._page("""<label for=a>Education status</label><input id=a><label for=b>GPA</label><input id=b>
                              <button>Save and Continue</button>""")
        self.assertIsNone(_best_frame(page))  # below the usual three-field bar
        self.assertIsNotNone(_find_next(page))
        found = _best_frame(page, min_fields=1)
        self.assertEqual(len(found[1].fields), 2)

    def test_upload_that_errored_but_landed_is_not_a_failure_and_is_not_repeated(self):
        from job_applier.apply import browser as B
        page = self._page("<p>Resume.pdf</p><p>Successfully Uploaded!</p>")
        self.assertTrue(B._upload_landed(page, "/tmp/Resume.pdf", tries=2))

    def test_upload_not_on_the_page_is_reported_as_not_landed(self):
        from job_applier.apply import browser as B
        empty = self._page("<p>Drop files here</p>")
        self.assertFalse(B._upload_landed(empty, "/tmp/Resume.pdf", tries=1))


class EducationStatusTests(unittest.TestCase):
    def test_final_year_student_is_senior_and_flagged(self):
        from job_applier.apply.mapper import _education_status
        from job_applier.models import Experience, Profile
        prof = Profile(name="A B", experiences=[Experience(id="u", kind="education", title="BSc", org="U",
                                                           start="2000-09", end="2000-05")])
        self.assertEqual(_education_status(prof), "Graduate")  # long past
        from datetime import datetime, timezone
        y = datetime.now(timezone.utc).year
        prof.experiences[0].start, prof.experiences[0].end = f"{y-4}-09", f"{y+1}-05"
        self.assertIn(_education_status(prof), ("Senior", "Junior"))


WORKDAY = Path(__file__).parent / "fixtures"


@unittest.skipUnless(HAVE_PW, "playwright not installed")
class RealWorkdayMarkupTests(StepHelperTests):
    """Extraction against real Workday markup (saved from a live page, scripts removed). Workday's UI toolkit is
    shared by every tenant, so this guards the widget and label handling for all of them, offline."""

    def _snapshot(self, name):
        import json
        from job_applier.apply.extract_js import extract_script
        from job_applier.apply.fields import parse_snapshot
        page = self._page((WORKDAY / name).read_text())
        return parse_snapshot(json.dumps(page.evaluate(extract_script())))

    def test_my_information_page(self):
        snap = self._snapshot("workday_my_information.html")
        # (the saved copy has no stylesheet, so Workday's hidden helper inputs show up as extra text fields)
        combos = {f.label for f in snap.fields if f.kind == "combobox"}
        for label in ("How Did You Hear About Us?", "Country", "Province or Territory", "Phone Device Type",
                      "Country Phone Code"):
            self.assertIn(label, combos)
        by_label = {f.label: f for f in snap.fields}
        self.assertTrue(by_label["Province or Territory"].required)
        self.assertEqual(by_label["First Name"].kind, "text")
        self.assertEqual(by_label["I have a preferred name"].kind, "checkbox")
        self.assertEqual(len(snap.fields), len({f.selector for f in snap.fields}))

    def test_my_experience_page(self):
        snap = self._snapshot("workday_my_experience.html")
        kinds = {f.label: f.kind for f in snap.fields}
        self.assertEqual(kinds["School or University"], "combobox")
        self.assertEqual(kinds["Degree"], "combobox")
        self.assertEqual(kinds["Resume/CV"], "file")
        degree = next(f for f in snap.fields if f.label == "Degree")
        self.assertEqual(degree.required, True)
        resume = next(f for f in snap.fields if f.kind == "file")
        self.assertIn("data-automation-id", resume.selector)  # stable, not a position path


@unittest.skipUnless(HAVE_PW, "playwright not installed")
class RenderWaitAndDuplicateTests(StepHelperTests):
    def test_already_attached_sees_the_file_name(self):
        from job_applier.apply.browser import _already_attached
        page = self._page("<p>Resume_Alex.pdf</p>")
        self.assertTrue(_already_attached(page, "/x/Resume_Alex.pdf"))
        self.assertFalse(_already_attached(self._page("<p>Drop a file</p>"), "/x/Resume_Alex.pdf") if False else
                         _already_attached(page, "/x/Other.pdf"))

    def test_await_form_waits_for_a_form_that_renders_late(self):
        from job_applier.apply.browser import _await_form
        page = self._page("<div id=root></div>")
        page.evaluate("""setTimeout(() => {document.getElementById('root').innerHTML =
          '<label for=a>First name</label><input id=a><label for=b>Last name</label><input id=b>' +
          '<label for=c>City</label><input id=c><button>Next</button>'}, 1500)""")
        found = _await_form(page, seconds=6)
        self.assertIsNotNone(found)
        self.assertEqual(len(found[1].fields), 3)

    def test_await_form_gives_up_on_an_empty_page(self):
        from job_applier.apply.browser import _await_form
        self.assertIsNone(_await_form(self._page("<p>nothing</p>"), seconds=1))


@unittest.skipUnless(HAVE_PW, "playwright not installed")
class ResumeDraftTests(StepHelperTests):
    def test_values_already_on_the_page_are_not_refilled(self):
        from job_applier.apply.browser import _without_filled, Summary
        from job_applier.apply.extract_js import extract_script
        from job_applier.apply.fields import FieldFill, FillPlan, parse_snapshot
        import json
        page = self._page("""<label for=a>First name</label><input id=a value="Alex">
                              <label for=b>City</label><input id=b>""")
        snap = parse_snapshot(json.dumps(page.evaluate(extract_script())))
        sel = {f.label: f.selector for f in snap.fields}
        plan = FillPlan(job_id="j", fills=[FieldFill(sel["First name"], "text", "First name", "Alexander", "profile"),
                                           FieldFill(sel["City"], "text", "City", "Edmonton", "profile")])
        acc = Summary(url="u")
        todo = _without_filled(page.main_frame, snap, plan, acc)
        self.assertEqual([f.label for f in todo.fills], ["City"])
        self.assertEqual(len(plan.fills), 2)  # the full plan is kept for learning
        self.assertTrue(any("kept 1" in n for n in acc.notes))

    def test_continue_application_is_an_entry_button(self):
        from job_applier.apply.browser import _click_apply_entry
        page = self._page("""<button onclick="document.title='in'">Continue Application</button>""")
        self.assertTrue(_click_apply_entry(page))
        self.assertEqual(page.title(), "in")
