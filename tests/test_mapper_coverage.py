"""Mapper coverage: standard ATS question families, each with its failure case (no safe answer -> blank + flag)."""

from __future__ import annotations

import unittest

from job_applier.apply.fields import Confidence, DraftAnswer, FormField, FormSnapshot
from job_applier.apply.mapper import build_plan
from job_applier.models import Company, Experience, Job, Profile


def _profile(fixed=None, links=None) -> Profile:
    return Profile(
        name="Alex Rivera", email="alex.rivera@example.com", phone="+1-555-0100", location="Toronto, ON, Canada",
        links=links if links is not None else {"github": "https://github.com/example",
                                                "linkedin": "https://www.linkedin.com/in/example",
                                                "portfolio": "https://example.com"},
        experiences=[Experience(id="uni", kind="education", title="BSc Computer Science", org="Example University",
                                start="2023-09", end="2027-04")],
        fixed_answers=fixed if fixed is not None else {})


class StubLLM:
    model_label = "stub"

    def __init__(self):
        self.calls = []

    def call_json(self, **kw):
        self.calls.append(kw)
        return DraftAnswer("I built rate limiting.", [], Confidence.HIGH)


def _plan(fields, *, fixed=None, llm=None, location="Toronto, ON", cover_note="", bank=None, profile=None):
    job = Job(job_id="acme:lever:1", company_id="acme", source="lever", source_job_id="1", title="Intern",
              location=location, description_text="Build APIs.")
    return build_plan(FormSnapshot("https://x.test/apply", "Apply", fields), job=job, company=Company("acme", "Acme"),
                      profile=profile or _profile(fixed), bank=bank or [], llm=llm, cover_note=cover_note)


def _f(label, kind="text", options=None, **kw):
    return FormField(selector="#" + str(abs(hash(label))), kind=kind, label=label, options=options or [],
                     required=True, **kw)


def _one(field, **kw):
    plan = _plan([field], **kw)
    both = plan.fills + plan.manual
    assert len(both) == 1
    return both[0], bool(plan.fills)


class FreeTextTests(unittest.TestCase):
    def test_generic_textarea_without_model_is_needs_model(self):
        for label in ("Type your response", "Additional information", "Anything else you'd like us to know?"):
            fill, filled = _one(_f(label, "textarea"))
            self.assertFalse(filled, label)
            self.assertIn("needs_model", fill.note)
            self.assertIn("free-text question", fill.note)

    def test_text_box_with_additional_information_label_goes_to_model(self):
        fill, filled = _one(_f("Additional information", "text"), llm=StubLLM())
        self.assertTrue(filled)
        self.assertEqual((fill.source, fill.needs_review), ("llm", True))
        self.assertIn("[src:model]", fill.note)

    def test_generic_label_gets_a_real_question_and_short_limit(self):
        llm = StubLLM()
        _one(_f("Type your response", "textarea"), llm=llm)
        prompt = llm.calls[0]["user"]
        self.assertIn("briefly say why you are interested", prompt)
        self.assertIn("Maximum length: 80 words", prompt)
        self.assertIn("strictly truthful", llm.calls[0]["system"])

    def test_cover_note_pasted_when_packet_has_one(self):
        fill, filled = _one(_f("Cover letter", "textarea"), cover_note="Dear team, I am keen.", llm=StubLLM())
        self.assertTrue(filled)
        self.assertEqual((fill.value, fill.source, fill.needs_review), ("Dear team, I am keen.", "profile", True))
        self.assertIn("[src:profile]", fill.note)

    def test_cover_note_too_long_for_field_stays_blank(self):
        fill, filled = _one(_f("Cover letter", "textarea", max_length=10), cover_note="x" * 50)
        self.assertFalse(filled)

    def test_cover_letter_without_note_uses_model_path(self):
        fill, filled = _one(_f("Cover letter", "textarea"))
        self.assertFalse(filled)
        self.assertIn("needs_model", fill.note)

    def test_cover_letter_file_upload_is_manual(self):
        fill, filled = _one(_f("Cover letter", "file"), cover_note="hi")
        self.assertFalse(filled)


class LocationTests(unittest.TestCase):
    OPTS = ["Yes", "No"]

    def test_commute_uses_fixed_answer(self):
        fill, filled = _one(_f("Are you able to commute to our Waterloo office?", "radio", self.OPTS),
                            fixed={"willing_onsite": "Yes"}, location="Waterloo, ON")
        self.assertTrue(filled)
        self.assertEqual((fill.value, fill.needs_review), ("Yes", True))
        self.assertIn("[src:fixed_answer]", fill.note)

    def test_commute_derived_only_when_job_is_in_profile_city(self):
        fill, filled = _one(_f("Are you willing to work on-site or hybrid?", "radio", self.OPTS), location="Toronto, ON")
        self.assertTrue(filled)
        self.assertTrue(fill.needs_review)
        self.assertIn("[src:profile]", fill.note)

    def test_commute_elsewhere_blank_and_flagged(self):
        fill, filled = _one(_f("Are you able to commute to our Austin office?", "radio", self.OPTS),
                            location="Austin, TX")
        self.assertFalse(filled)
        self.assertIn("profile_missing", fill.note)

    def test_a11_canadian_defaults_yes_flagged(self):
        for loc in ("Vancouver, BC", "Remote, Canada", "Canada", "Calgary"):
            fill, filled = _one(_f("Are you able to commute to our Toronto office", "radio", self.OPTS), location=loc)
            self.assertEqual((filled, fill.value, fill.needs_review), (True, "Yes", True), loc)
            self.assertIn("[src:default]", fill.note)
            self.assertIn("assumed willing to work on-site/hybrid in Canada: change fixed_answers.willing_onsite",
                          fill.note)

    def test_a11_us_job_stays_blank(self):
        for loc in ("New York, NY", "Remote, US", ""):
            _, filled = _one(_f("Are you willing to work on-site?", "radio", self.OPTS), location=loc)
            self.assertFalse(filled, loc)

    def test_a11_profile_answer_always_wins(self):
        for val in ("No", "Yes"):
            fill, filled = _one(_f("Are you willing to work hybrid?", "radio", self.OPTS),
                                fixed={"willing_onsite": val}, location="Vancouver, BC")
            self.assertEqual((filled, fill.value), (True, val))
            self.assertIn("[src:fixed_answer]", fill.note)

    def test_a11_acknowledgement_dropdown_vs_checkbox(self):
        label = "This is a hybrid role requiring 3 days in office. Do you acknowledge?"
        fill, filled = _one(_f(label, "select", ["Yes", "No"]), location="Ottawa, ON")
        self.assertEqual((filled, fill.value, fill.needs_review), (True, "Yes", True))
        _, filled = _one(_f("I understand this is a hybrid position and acknowledge it", "checkbox", ["I acknowledge"]),
                         location="Ottawa, ON")
        self.assertFalse(filled)  # acknowledgement tick boxes stay the user's own click

    def test_a11_does_not_cover_relocation(self):
        _, filled = _one(_f("Are you willing to relocate?", "radio", self.OPTS), location="Vancouver, BC")
        self.assertFalse(filled)
        _, filled = _one(_f("Would you relocate to our hybrid Vancouver office?", "radio", self.OPTS),
                         location="Vancouver, BC")
        self.assertFalse(filled)

    def test_commute_or_relocate_falls_back_to_relocation_answer(self):
        fill, filled = _one(_f("Are you able to commute to Vancouver or willing to relocate?", "radio", self.OPTS),
                            fixed={"willing_to_relocate": "Yes"}, location="Vancouver, BC")
        self.assertTrue(filled)
        self.assertEqual(fill.value, "Yes")

    def test_relocation_blank_when_unset(self):
        fill, filled = _one(_f("Are you willing to relocate?", "radio", self.OPTS))
        self.assertFalse(filled)
        self.assertIn("willing_to_relocate", fill.note)

    def test_relocation_from_fixed_answer(self):
        fill, filled = _one(_f("Are you willing to relocate?", "radio", self.OPTS), fixed={"willing_to_relocate": "Yes"})
        self.assertEqual((filled, fill.value), (True, "Yes"))
        self.assertIn("[src:fixed_answer]", fill.note)


class MissingFactsTests(unittest.TestCase):
    def test_gpa_stays_blank_with_exact_label(self):
        for label in ("GPA (Undergraduate)", "What is your cumulative GPA?"):
            fill, filled = _one(_f(label), llm=StubLLM())
            self.assertFalse(filled)
            self.assertIn("no gpa in fixed_answers", fill.note)
            self.assertIn(label, fill.note)

    def test_gpa_never_reaches_the_model(self):
        llm = StubLLM()
        _one(_f("Describe your GPA and academic standing", "textarea"), llm=llm)
        self.assertEqual(llm.calls, [])

    def test_address_questions_stay_blank(self):
        for label in ("Address", "Home address", "Street address", "Postal code"):
            fill, filled = _one(_f(label))
            self.assertFalse(filled, label)
            self.assertIn("not stored in the profile", fill.note)

    def test_location_still_maps_to_city(self):
        fill, filled = _one(_f("Current location"))
        self.assertTrue(filled)
        self.assertEqual(fill.value, "Toronto, ON, Canada")

    def test_salary_blank_unless_profile_has_it(self):
        fill, filled = _one(_f("Desired salary"))
        self.assertFalse(filled)
        self.assertIn("salary_expectation", fill.note)
        fill, filled = _one(_f("Desired salary"), fixed={"salary_expectation": "Open to discussing"})
        self.assertEqual((filled, fill.value), (True, "Open to discussing"))
        self.assertIn("[src:fixed_answer]", fill.note)


class AvailabilityTests(unittest.TestCase):
    def test_start_date_from_fixed(self):
        fill, filled = _one(_f("When can you start?"), fixed={"available_from": "January 2027"})
        self.assertEqual((filled, fill.value), (True, "January 2027"))

    def test_notice_period_is_not_the_start_date(self):
        fill, filled = _one(_f("Notice period"), fixed={"available_from": "January 2027"})
        self.assertFalse(filled)
        self.assertIn("notice_period", fill.note)
        fill, filled = _one(_f("Notice period"), fixed={"notice_period": "2 weeks"})
        self.assertEqual(fill.value, "2 weeks")


class HowHeardTests(unittest.TestCase):
    def test_prefers_company_website_option(self):
        fill, filled = _one(_f("How did you hear about us?", "select",
                               ["LinkedIn", "Employee Referral", "Company Website", "Other"]))
        self.assertEqual((filled, fill.value), (True, "Company Website"))
        self.assertFalse(fill.needs_review)
        self.assertIn("[src:default]", fill.note)

    def test_job_board_when_no_company_site(self):
        fill, _ = _one(_f("Where did you hear about this job?", "select", ["Employee Referral", "Job Board", "Agency"]))
        self.assertEqual(fill.value, "Job Board")

    def test_never_invents_a_referral(self):
        fill, filled = _one(_f("How did you hear about us?", "select", ["Employee Referral", "Friend", "Agency"]))
        self.assertFalse(filled)
        self.assertTrue(fill.note.startswith("no matching option"))

    def test_text_box(self):
        fill, filled = _one(_f("How did you hear about this position?"))
        self.assertEqual((filled, fill.value), (True, "Company website"))

    def test_fixed_answer_wins(self):
        fill, _ = _one(_f("How did you hear about us?", "select", ["LinkedIn", "Company Website"]),
                       fixed={"how_heard": "LinkedIn"})
        self.assertEqual(fill.value, "LinkedIn")
        self.assertIn("[src:fixed_answer]", fill.note)

    def test_referral_name_is_blank(self):
        for label in ("Referral name", "If referred, by whom? (name)", "Employee referral"):
            fill, filled = _one(_f(label), llm=StubLLM())
            self.assertFalse(filled, label)

    def test_referred_yes_no_blank_unless_set(self):
        fill, filled = _one(_f("Were you referred by a current employee?", "radio", ["Yes", "No"]))
        self.assertFalse(filled)
        fill, filled = _one(_f("Were you referred by a current employee?", "radio", ["Yes", "No"]),
                            fixed={"referred_by_employee": "No"})
        self.assertEqual((filled, fill.value, fill.needs_review), (True, "No", True))


class HistoryAndLegalTests(unittest.TestCase):
    YN = ["Yes", "No"]

    def test_previously_worked_derived_and_flagged(self):
        fill, filled = _one(_f("Have you previously worked at Acme?", "radio", self.YN))
        self.assertEqual((filled, fill.value, fill.needs_review), (True, "No", True))

    def test_previously_applied_blank_unless_set(self):
        fill, filled = _one(_f("Have you previously applied to Acme?", "radio", self.YN))
        self.assertFalse(filled)
        fill, filled = _one(_f("Have you previously applied to Acme?", "radio", self.YN),
                            fixed={"previously_applied": "No"})
        self.assertEqual((filled, fill.value, fill.needs_review), (True, "No", True))

    def test_relative_at_company(self):
        label = "Do you have a relative who works at Acme?"
        _, filled = _one(_f(label, "radio", self.YN))
        self.assertFalse(filled)
        fill, filled = _one(_f(label, "radio", self.YN), fixed={"relative_at_company": "No"})
        self.assertEqual((filled, fill.needs_review), (True, True))

    def test_over_18(self):
        label = "Are you at least 18 years of age?"
        _, filled = _one(_f(label, "radio", self.YN))
        self.assertFalse(filled)
        fill, filled = _one(_f(label, "radio", self.YN), fixed={"over_18": "Yes"})
        self.assertEqual((filled, fill.value, fill.needs_review), (True, "Yes", True))

    def test_background_check_consent_and_criminal(self):
        label = "Do you consent to a background check?"
        _, filled = _one(_f(label, "radio", self.YN))
        self.assertFalse(filled)
        fill, filled = _one(_f(label, "radio", self.YN), fixed={"background_check_consent": "Yes"})
        self.assertEqual((filled, fill.needs_review), (True, True))
        _, filled = _one(_f("Have you ever been convicted of a felony?", "radio", self.YN),
                         fixed={"background_check_consent": "Yes"}, llm=StubLLM())
        self.assertFalse(filled)

    def test_background_consent_checkbox_is_never_ticked(self):
        _, filled = _one(_f("I consent to a background check", "checkbox", ["I consent"]),
                         fixed={"background_check_consent": "Yes"})
        self.assertFalse(filled)


class SelfIdTests(unittest.TestCase):
    DECL = ["Male", "Female", "Non-binary", "Decline to self-identify"]

    def test_fixed_decline_picks_explicit_option_and_flags(self):
        fill, filled = _one(_f("Gender", "select", self.DECL), fixed={"gender": "Prefer not to say"})
        self.assertEqual((filled, fill.value, fill.needs_review), (True, "Decline to self-identify", True))
        self.assertIn("[src:fixed_answer]", fill.note)

    def test_no_fixed_answer_uses_page_decline_option(self):
        fill, filled = _one(_f("Race / Ethnicity", "select", ["Asian", "White", "I do not wish to answer"]))
        self.assertEqual((filled, fill.value, fill.needs_review), (True, "I do not wish to answer", True))
        self.assertIn("[src:default-decline]", fill.note)

    def test_unlisted_orientation_question_with_decline(self):
        fill, filled = _one(_f("Sexual orientation", "radio", ["Heterosexual", "Prefer not to say"]))
        self.assertEqual((filled, fill.value), (True, "Prefer not to say"))

    def test_no_explicit_decline_option_stays_blank(self):
        for fixed in ({}, {"gender": "Prefer not to say"}):
            fill, filled = _one(_f("Gender", "select", ["Male", "Female", "Non-binary"]), fixed=fixed)
            self.assertFalse(filled, fixed)

    def test_veteran_and_disability_blank_without_decline(self):
        for label in ("Veteran status", "Do you have a disability?"):
            _, filled = _one(_f(label, "select", ["Yes", "No"]))
            self.assertFalse(filled, label)

    def test_pronouns_blank_when_empty_and_no_decline(self):
        fill, filled = _one(_f("Pronouns"), fixed={"pronouns": ""})
        self.assertFalse(filled)

    def test_demographics_never_reach_the_model(self):
        llm = StubLLM()
        _one(_f("Please describe your gender identity", "textarea"), llm=llm)
        self.assertEqual(llm.calls, [])


class LinksTests(unittest.TestCase):
    def test_links_from_profile(self):
        for label, want in (("LinkedIn URL", "https://www.linkedin.com/in/example"),
                            ("GitHub profile", "https://github.com/example"),
                            ("Portfolio / website", "https://example.com")):
            fill, filled = _one(_f(label, "url"))
            self.assertEqual((filled, fill.value), (True, want), label)

    def test_missing_link_blank(self):
        _, filled = _one(_f("GitHub URL", "url"), profile=_profile(links={}))
        self.assertFalse(filled)


class ChoiceLLM:
    model_label = "stub"

    def __init__(self, answer):
        self.answer, self.calls = answer, []

    def call_json(self, **kw):
        self.calls.append(kw)
        return DraftAnswer(self.answer, [], Confidence.HIGH)


class ChoiceQuestionTests(unittest.TestCase):
    YEARS = "How many years of experience working for a SaaS or healthcare technology company?"
    RANGES = ["0", "1-4", "5-9", "10+"]
    EHR = "Have you implemented or supported an EHR system in a clinical setting?"

    def test_without_model_is_needs_model(self):
        for label, opts in ((self.YEARS, self.RANGES), (self.EHR, ["Yes", "No"])):
            for kind in ("select", "radio"):
                fill, filled = _one(_f(label, kind, opts))
                self.assertFalse(filled, label)
                self.assertIn("needs_model", fill.note)

    def test_model_answer_is_validated_and_flagged(self):
        llm = ChoiceLLM("No")
        fill, filled = _one(_f(self.EHR, "radio", ["Yes", "No"]), llm=llm)
        self.assertEqual((filled, fill.value, fill.needs_review, fill.source), (True, "No", True, "llm"))
        self.assertIn("[src:model]", fill.note)
        self.assertIn("EXACTLY ONE", llm.calls[0]["system"])

    def test_answer_not_in_options_stays_blank(self):
        fill, filled = _one(_f(self.EHR, "radio", ["Yes", "No"]), llm=ChoiceLLM("Maybe"))
        self.assertFalse(filled)
        fill, filled = _one(_f(self.YEARS, "select", self.RANGES), llm=ChoiceLLM("lots"))
        self.assertFalse(filled)

    def test_years_never_exceed_profile_evidence(self):
        # the base fake profile has no work experience: a claimed range is lowered to the lowest option
        fill, filled = _one(_f(self.YEARS, "select", self.RANGES), llm=ChoiceLLM("10+"))
        self.assertEqual((filled, fill.value), (True, "0"))
        self.assertIn("lowered", fill.note)
        prof = _profile()
        prof.experiences.append(Experience(id="w", kind="work", title="Dev", org="Northwind", start="2025-05",
                                           end="2026-12"))
        fill, _ = _one(_f(self.YEARS, "select", self.RANGES), llm=ChoiceLLM("1-4"), profile=prof)
        self.assertEqual(fill.value, "1-4")
        fill, _ = _one(_f(self.YEARS, "select", self.RANGES), llm=ChoiceLLM("5-9"), profile=prof)
        self.assertEqual(fill.value, "0")  # about 2 years evidenced: 5-9 is not supported

    def test_checkbox_yes_no_only(self):
        fill, filled = _one(_f("Do you have experience training clinicians on workflow changes?", "checkbox",
                               ["Yes", "No"]), llm=ChoiceLLM("Yes"))
        self.assertEqual((filled, fill.value), (True, "true"))
        _, filled = _one(_f(self.YEARS, "checkbox", self.RANGES), llm=ChoiceLLM("0"))
        self.assertFalse(filled)

    def test_consent_and_sensitive_choices_never_reach_model(self):
        llm = ChoiceLLM("Yes")
        for label, kind in (("I acknowledge the privacy policy and terms", "checkbox"),
                            ("Are you a citizen of this country?", "radio"),
                            ("Do you hold an active security clearance?", "radio"),
                            ("Gender identity of the applicant?", "radio")):
            _one(_f(label, kind, ["Yes", "No"]), llm=llm)
        self.assertEqual(llm.calls, [])

    def test_llm_budget_limit(self):
        plan = _plan([_f(self.EHR, "radio", ["Yes", "No"]), _f(self.EHR + " Again", "radio", ["Yes", "No"])],
                     llm=ChoiceLLM("No"))
        self.assertEqual(len(plan.fills), 2)


class SalaryFitTests(unittest.TestCase):
    LABEL = "Does the salary range on this job meet your expectations?"
    OPTS = ["Yes", "No, I am looking for a higher range"]

    def test_defaults_to_yes_flagged(self):
        fill, filled = _one(_f(self.LABEL, "radio", self.OPTS))
        self.assertEqual((filled, fill.value, fill.needs_review), (True, "Yes", True))
        self.assertIn("[src:default]", fill.note)

    def test_profile_no_overrides(self):
        fill, filled = _one(_f(self.LABEL, "radio", self.OPTS), fixed={"salary_ok": "No"})
        self.assertEqual((filled, fill.value), (True, "No, I am looking for a higher range"))
        self.assertIn("[src:fixed_answer]", fill.note)

    def test_salary_expectation_question_still_blank_without_profile(self):
        _, filled = _one(_f("What are your salary expectations?"))
        self.assertFalse(filled)


if __name__ == "__main__":
    unittest.main()


class GpaTests(unittest.TestCase):
    """GPA comes from fixed_answers; graduate/doctorate boxes are never filled with the undergraduate number."""

    def _fill(self, label, gpa="2.71"):
        fixed = {"gpa": gpa} if gpa is not None else None
        return _one(_f(label), fixed=fixed, llm=StubLLM())

    def test_undergraduate_and_plain_gpa_filled(self):
        for label in ("GPA", "Cumulative GPA", "GPA (Undergraduate)"):
            fill, filled = self._fill(label)
            self.assertTrue(filled, label)
            self.assertEqual(fill.value, "2.71", label)

    def test_graduate_and_doctorate_are_na_not_the_undergrad_gpa(self):  # assumption A15
        for label in ("GPA (Graduate)", "GPA (Doctorate)", "Master's GPA", "PhD GPA"):
            fill, filled = self._fill(label)
            self.assertEqual((filled, fill.value, fill.needs_review), (True, "N/A", True), label)

    def test_missing_gpa_is_flagged(self):
        fill, filled = self._fill("GPA", gpa=None)
        self.assertFalse(filled)
        self.assertIn("no gpa in fixed_answers", fill.note)
