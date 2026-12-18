"""Ashby live-run fixes: Yes/No button radios reach the model path, location and availability stay deterministic."""

from __future__ import annotations

import unittest

from job_applier.apply.fields import Confidence, DraftAnswer, FormField, FormSnapshot
from job_applier.apply.mapper import build_plan
from job_applier.models import Company, Experience, Job, Profile

YEARS = "Do you have a minimum of 2 years of mobile engineering experience, not including internships?"
AI = ("Are you familiar with or open to using AI tools (such as Github Copilot, ChatGPT, Claude Code, Cursor) "
      "to assist with writing code or problem solving?")
BASED = ("Are you currently based out of the New York City or San Francisco area, and able to work out of our "
         "office 2-3 days per week?")
WEEKEND = "Are you able to work a standard work week, with 1 of the days covering weekend shifts each week?"


class ChoiceLLM:
    model_label = "stub"

    def __init__(self, answer):
        self.answer, self.calls = answer, []

    def call_json(self, **kw):
        self.calls.append(kw)
        return DraftAnswer(self.answer, [], Confidence.HIGH)


def _profile(fixed=None, work=(), location="Calgary, AB, Canada"):
    exps = [Experience(id="u", kind="education", title="BSc", org="Example University", start="2023-09", end="2027-04")]
    for i, (title, start, end) in enumerate(work):
        exps.append(Experience(id=f"w{i}", kind="work", title=title, org=f"Org{i}", start=start, end=end))
    return Profile(name="Alex Rivera", location=location, experiences=exps, fixed_answers=fixed or {})


def _run(label, llm=None, *, profile=None, location="New York, NY", kind="radio", options=("Yes", "No")):
    job = Job(job_id="r:ashby:1", company_id="r", source="ashby", source_job_id="1", title="Android Engineer",
              location=location, description_text="Build the app.")
    field = FormField("#q", kind, label, options=list(options), required=True)
    plan = build_plan(FormSnapshot("https://x.test", "Apply", [field]), job=job, company=Company("r", "Ramp"),
                      profile=profile or _profile(), bank=[], llm=llm)
    fills = plan.fills + plan.manual
    return fills[0], bool(plan.fills)


class YesNoButtonTests(unittest.TestCase):
    def test_yes_no_questions_no_longer_hit_value_rules(self):
        for label in (YEARS, AI):
            fill, filled = _run(label)  # no model: needs_model, not "no matching option; wanted: <phone/url>"
            self.assertFalse(filled)
            self.assertIn("needs_model", fill.note, label)

    def test_model_answers_are_used_and_flagged(self):
        fill, filled = _run(AI, ChoiceLLM("Yes"))
        self.assertEqual((filled, fill.value, fill.needs_review), (True, "Yes", True))
        self.assertIn("[src:model]", fill.note)

    def test_model_answer_outside_options_stays_blank(self):
        _, filled = _run(AI, ChoiceLLM("Absolutely"))
        self.assertFalse(filled)


class YearsGuardTests(unittest.TestCase):
    def test_internship_only_experience_forces_no(self):
        prof = _profile(work=[("Software Developer Co-op", "2024-05", "2026-12")])  # 32 months, all co-op
        fill, filled = _run(YEARS, ChoiceLLM("Yes"), profile=prof)
        self.assertEqual((filled, fill.value, fill.needs_review), (True, "No", True))
        self.assertIn("changed Yes to No", fill.note)

    def test_real_work_years_allow_the_models_yes(self):
        prof = _profile(work=[("Software Developer", "2023-01", "2025-06")])  # 30 months
        fill, _ = _run(YEARS, ChoiceLLM("Yes"), profile=prof)
        self.assertEqual(fill.value, "Yes")

    def test_internships_count_when_label_does_not_exclude_them(self):
        prof = _profile(work=[("Software Developer Intern", "2023-01", "2025-06")])
        label = "Do you have a minimum of 2 years of mobile engineering experience?"
        fill, _ = _run(label, ChoiceLLM("Yes"), profile=prof)
        self.assertEqual(fill.value, "Yes")

    def test_no_work_at_all_forces_no(self):
        fill, _ = _run(YEARS, ChoiceLLM("Yes"))
        self.assertEqual(fill.value, "No")

    def test_range_questions_never_exceed_evidence(self):
        fill, _ = _run("How many years of experience do you have?", ChoiceLLM("5-9"),
                       kind="select", options=("0", "1-4", "5-9", "10+"))
        self.assertEqual(fill.value, "0")


class LocationTests(unittest.TestCase):
    def test_profile_elsewhere_answers_no_without_model(self):
        llm = ChoiceLLM("Yes")
        fill, filled = _run(BASED, llm)
        self.assertEqual((filled, fill.value, fill.needs_review), (True, "No", True))
        self.assertIn("not among the places named", fill.note)
        self.assertEqual(llm.calls, [])

    def test_profile_in_named_city_answers_yes(self):
        prof = _profile(location="Brooklyn, New York, USA")
        fill, _ = _run("Are you currently based in New York or Toronto and able to work in our office 3 days per week?",
                       profile=prof)
        self.assertEqual((fill.value, fill.needs_review), ("Yes", True))

    def test_willing_onsite_no_wins(self):
        prof = _profile(fixed={"willing_onsite": "No"}, location="Toronto, ON, Canada")
        fill, _ = _run("Are you currently based in Toronto and able to work in the office?", profile=prof)
        self.assertEqual(fill.value, "No")

    def test_region_questions_are_not_decided(self):
        fill, filled = _run("Are you currently based in North America?")
        self.assertFalse(filled)


class AvailabilityTests(unittest.TestCase):
    def test_weekend_shifts_never_go_to_the_model(self):
        llm = ChoiceLLM("No")
        fill, filled = _run(WEEKEND, llm)
        self.assertFalse(filled)
        self.assertIn("availability: your own call", fill.note)
        self.assertEqual(llm.calls, [])

    def test_other_availability_wordings_stay_manual(self):
        llm = ChoiceLLM("Yes")
        for label in ("Are you able to work night shifts?", "Are you open to on-call rotations?",
                      "Are you willing to work overtime when needed?", "Are you willing to travel up to 25% of the time?",
                      "Are you able to start immediately?", "Are you able to work in person 4 days per week?"):
            fill, filled = _run(label, llm)
            self.assertFalse(filled, label)
            self.assertIn("availability", fill.note, label)
        self.assertEqual(llm.calls, [])

    def test_fixed_keys_override(self):
        for label, key in ((WEEKEND, "weekend_shifts_ok"), ("Are you open to on-call rotations?", "on_call_ok"),
                           ("Are you willing to travel up to 25% of the time?", "travel_percent_ok")):
            fill, filled = _run(label, profile=_profile(fixed={key: "Yes"}))
            self.assertEqual((filled, fill.value, fill.needs_review), (True, "Yes", True), key)
            self.assertIn("[src:fixed_answer]", fill.note)

    def test_canada_onsite_default_still_applies(self):
        fill, filled = _run("Are you able to commute to our Toronto office?", location="Toronto, ON")
        self.assertEqual((filled, fill.value), (True, "Yes"))


class StarlinkTests(unittest.TestCase):
    def test_graduate_and_doctorate_gpa_text_is_na_flagged(self):
        for label in ("GPA (Graduate)", "GPA (Doctorate)", "Master's GPA", "Doctorate GPA"):
            fill, filled = _run(label, kind="text", options=())
            self.assertEqual((filled, fill.value, fill.needs_review), (True, "N/A", True), label)

    def test_graduate_gpa_choice_uses_na_option_or_stays_manual(self):
        fill, filled = _run("GPA (Graduate)", kind="select", options=("3.5-4.0", "Not applicable", "Below 3.5"))
        self.assertEqual((filled, fill.value), (True, "Not applicable"))
        fill, filled = _run("GPA (Graduate)", kind="select", options=("3.5-4.0", "3.0-3.5"))
        self.assertFalse(filled)
        self.assertIn("no matching option", fill.note)

    def test_graduate_gpa_not_na_when_profile_has_a_graduate_degree(self):
        prof = _profile()
        prof.experiences.append(Experience(id="m", kind="education", title="MSc Computing", org="Example University",
                                           start="2027-09", end="2029-04"))
        _, filled = _run("GPA (Graduate)", kind="text", options=(), profile=prof)
        self.assertFalse(filled)

    def test_undergraduate_gpa_stays_blank_unless_fixed(self):
        for label in ("GPA (Undergraduate)", "GPA"):
            fill, filled = _run(label, kind="text", options=())
            self.assertFalse(filled)
            self.assertIn("gpa", fill.note.lower())
        fill, filled = _run("GPA (Undergraduate)", kind="text", options=(), profile=_profile(fixed={"gpa": "3.7/4.0"}))
        self.assertEqual((filled, fill.value), (True, "3.7/4.0"))

    def test_test_scores_never_get_na(self):
        for label in ("SAT Score", "ACT Score", "GRE score", "GMAT Score", "SAT"):
            fill, filled = _run(label, kind="text", options=())
            self.assertFalse(filled, label)
            self.assertIn("answer N/A yourself if you did not take it", fill.note)

    def test_test_scores_from_fixed_answers(self):
        fill, filled = _run("SAT Score", kind="text", options=(), profile=_profile(fixed={"sat_score": "1450"}))
        self.assertEqual((filled, fill.value, fill.needs_review), (True, "1450", True))
        _, filled = _run("ACT Score", kind="text", options=(), profile=_profile(fixed={"sat_score": "1450"}))
        self.assertFalse(filled)  # the SAT key does not answer the ACT box

    def test_close_personal_relationships(self):
        label = "Do you have any close personal relationships (e.g. family members) with anyone at Starlink?"
        llm = ChoiceLLM("No")
        fill, filled = _run(label, llm)
        self.assertFalse(filled)
        self.assertIn("conflict question: your own answer", fill.note)
        self.assertEqual(llm.calls, [])
        fill, filled = _run(label, profile=_profile(fixed={"relative_at_company": "No"}))
        self.assertEqual((filled, fill.value, fill.needs_review), (True, "No", True))

    def test_comfortable_with_travel_is_availability(self):
        label = "Are you comfortable with the travel requirements for this role?"
        llm = ChoiceLLM("Yes")
        fill, filled = _run(label, llm)
        self.assertFalse(filled)
        self.assertIn("availability: your own call", fill.note)
        self.assertEqual(llm.calls, [])
        fill, filled = _run(label, profile=_profile(fixed={"travel_percent_ok": "Yes"}))
        self.assertEqual((filled, fill.value), (True, "Yes"))


def _star(label, *, kind="select", options=(), profile=None, llm=None, company="Starlink / SpaceX",
          url="https://job-boards.greenhouse.io/spacex/jobs/1", cid="spacex"):
    job = Job(job_id="s:gh:1", company_id=cid, source="greenhouse", source_job_id="1", title="Engineer",
              location="Redmond, WA", url=url, description_text="Build.")
    field = FormField("#q", kind, label, options=list(options), required=True)
    plan = build_plan(FormSnapshot("https://x.test", "Apply", [field]), job=job, company=Company(cid, company),
                      profile=profile or _profile(), bank=[], llm=llm)
    fills = plan.fills + plan.manual
    return fills[0], bool(plan.fills)


class ScreeningTests(unittest.TestCase):  # assumption A16
    CLEAR = ["None", "Secret", "Top Secret"]
    EMP = ["Current employee", "Former employee", "Never employed"]
    HIST = "SpaceX & SpaceXAI Employment History"
    ESS = "Can you perform all of the essential functions of the job with or without reasonable accommodation?"

    def test_clearance_unset_is_manual_and_never_modelled(self):
        llm = ChoiceLLM("None")
        fill, filled = _star("Active Security Clearance(s)", options=self.CLEAR, llm=llm)
        self.assertFalse(filled)
        self.assertIn("clearance: not in your profile", fill.note)
        self.assertEqual(llm.calls, [])

    def test_clearance_none_picks_the_none_option(self):
        fill, filled = _star("Active Security Clearance(s)", options=self.CLEAR,
                             profile=_profile(fixed={"security_clearance": "None"}))
        self.assertEqual((filled, fill.value, fill.needs_review), (True, "None", True))
        self.assertIn("[src:fixed_answer]", fill.note)

    def test_clearance_secret_does_not_pick_top_secret(self):
        fill, _ = _star("Active Security Clearance(s)", options=self.CLEAR,
                        profile=_profile(fixed={"security_clearance": "Secret"}))
        self.assertEqual(fill.value, "Secret")

    def test_clearance_none_with_no_none_option_stays_manual(self):
        _, filled = _star("Active Security Clearance(s)", options=["Secret", "Top Secret"],
                          profile=_profile(fixed={"security_clearance": "None"}))
        self.assertFalse(filled)

    def test_clearance_yes_no_form(self):
        fill, _ = _star("Do you hold an active security clearance?", kind="radio", options=["Yes", "No"],
                        profile=_profile(fixed={"security_clearance": "None"}))
        self.assertEqual(fill.value, "No")

    def test_employment_history_alias_match_answers_never(self):
        fill, filled = _star(self.HIST, options=self.EMP)
        self.assertEqual((filled, fill.value, fill.needs_review), (True, "Never employed", True))

    def test_alias_from_url_when_company_string_differs(self):
        fill, filled = _star("Have you previously worked for SpaceX?", kind="radio", options=["Yes", "No"],
                             company="Starlink", cid="starlink")
        self.assertEqual((filled, fill.value), (True, "No"))

    def test_employer_named_in_profile_is_manual(self):
        prof = _profile(work=[("Engineer", "2022-01", "2023-01")])
        prof.experiences[-1].org = "SpaceX"
        fill, filled = _star(self.HIST, options=self.EMP, profile=prof)
        self.assertFalse(filled)
        self.assertIn("you worked there: your own answer", fill.note)

    def test_unrelated_company_in_label_is_manual(self):
        fill, filled = _star("Have you previously been employed by Initech Holdings?", kind="radio",
                             options=["Yes", "No"])
        self.assertFalse(filled)
        self.assertIn("does not match", fill.note)

    def test_ambiguous_or_missing_never_option_is_manual_and_never_yes(self):
        _, filled = _star(self.HIST, options=["Current employee", "Former employee"])
        self.assertFalse(filled)

    def test_generic_us_wording(self):
        fill, _ = _star("Are you a current or former employee?", kind="radio", options=["Yes", "No"])
        self.assertEqual(fill.value, "No")

    def test_essential_functions(self):
        llm = ChoiceLLM("Yes")
        for kind in ("radio", "select"):
            fill, filled = _star(self.ESS, kind=kind, options=["Yes", "No"], llm=llm)
            self.assertFalse(filled)
            self.assertIn("accommodation question: your own answer", fill.note)
        self.assertEqual(llm.calls, [])
        fill, filled = _star(self.ESS, kind="radio", options=["Yes", "No"],
                             profile=_profile(fixed={"essential_functions_ok": "Yes"}))
        self.assertEqual((filled, fill.value, fill.needs_review), (True, "Yes", True))


class SynonymAndGpaRangeTests(unittest.TestCase):
    def test_how_heard_family_is_symmetric(self):
        for opts, want in ((["LinkedIn", "Careers site", "Other"], "Careers site"),
                           (["LinkedIn", "Company Website", "Other"], "Company Website"),
                           (["Our Website", "Agency"], "Our Website"),
                           (["Corporate website", "Agency"], "Corporate website")):
            fill, filled = _run("How did you hear about this job?", kind="select", options=opts, location="Toronto, ON")
            self.assertEqual((filled, fill.value), (True, want), opts)

    def test_pick_option_symmetry(self):
        from job_applier.apply.mapper import pick_option
        self.assertEqual(pick_option("Careers site", ["Company website", "X"]), "Company website")
        self.assertEqual(pick_option("Company website", ["Careers site", "X"]), "Careers site")
        self.assertEqual(pick_option("LinkedIn", ["Linked In", "X"]), "Linked In")
        self.assertEqual(pick_option("Linked In", ["LinkedIn", "X"]), "LinkedIn")
        self.assertIsNone(pick_option("Careers site", ["Employee referral", "Agency"]))

    def test_searchable_combobox_uses_family(self):
        field = FormField("#q", "combobox", "How did you hear about this job?", options=["LinkedIn", "Careers site"],
                          searchable=True)
        job = Job(job_id="r:a:1", company_id="r", source="a", source_job_id="1", title="x", location="Toronto, ON")
        plan = build_plan(FormSnapshot("https://x.test", "A", [field]), job=job, company=Company("r", "Ramp"),
                          profile=_profile(), bank=[], llm=None)
        self.assertEqual(plan.fills[0].value, "Careers site")

    OPTS = (["Not applicable/Do not recall"] + [f"{x / 10:.1f} out of 4.0" for x in range(40, 29, -1)]
            + ["Below 3.0 out of 4.0"])

    def _gpa(self, gpa, label="GPA (Undergraduate)", kind="select", options=None):
        return _run(label, kind=kind, options=self.OPTS if options is None else options,
                    profile=_profile(fixed={"gpa": gpa}))

    def test_gpa_range_option(self):
        fill, filled = self._gpa("2.71")
        self.assertEqual((filled, fill.value, fill.needs_review), (True, "Below 3.0 out of 4.0", True))
        self.assertIn("gpa range: Below 3.0 out of 4.0", fill.note)
        fill, filled = self._gpa("3.0")
        self.assertEqual((filled, fill.value), (True, "3.0 out of 4.0"))
        fill, _ = self._gpa("3.76")
        self.assertEqual(fill.value, "3.7 out of 4.0")  # never overstates

    def test_gpa_never_picks_not_applicable(self):
        fill, filled = self._gpa("not a number")
        self.assertFalse(filled)
        fill, filled = self._gpa("3.5", options=["Not applicable/Do not recall", "Yes"])
        self.assertFalse(filled)

    def test_gpa_unset_and_text_and_graduate(self):
        _, filled = _run("GPA (Undergraduate)", kind="select", options=self.OPTS)
        self.assertFalse(filled)
        fill, filled = self._gpa("2.71", kind="text", options=())
        self.assertEqual((filled, fill.value), (True, "2.71"))
        fill, filled = _run("GPA (Graduate)", kind="select", options=self.OPTS, profile=_profile(fixed={"gpa": "3.5"}))
        self.assertEqual((filled, fill.value), (True, "Not applicable/Do not recall"))  # N/A, never a range


if __name__ == "__main__":
    unittest.main()
