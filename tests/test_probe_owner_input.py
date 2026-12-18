import unittest

from job_applier.apply import probe
from job_applier.apply.fields import FormField, FormSnapshot
from job_applier.apply.fields import FieldFill, FillPlan

HYBRID = "This role is a Hybrid position where the resource will be required to be on site"


def judge(fields, note="no profile fact; no answer available for this field"):
    """Every field left to the human with the mapper's own note (the real mapper wording)."""
    snap = FormSnapshot(fields=fields)
    plan = FillPlan(job_id="j", manual=[FieldFill(selector=f.selector, kind=f.kind, label=f.label, value="",
                                                  source="manual", needs_review=True, note=note) for f in fields])
    return probe.judge_form(snap, plan)


def result(ref, ats, bucket, reason, notes=()):
    return probe.ProbeResult(ats, "Co", ref, bucket, reason, notes=list(notes))


class OwnerInput(unittest.TestCase):
    def test_hybrid_acknowledgement_prefix(self):
        for kind in ("checkbox", "radio"):
            res = judge([FormField("#h", kind, HYBRID, required=True, options=["Yes", "No"])])
            self.assertEqual(res[:2], ("ready", "owner_input"), kind)

    def test_owner_questions_ready_but_not_zero_touch(self):
        for label in ("SAT Score", "GPA (Graduate)", "Are you comfortable with the travel requirements listed?",
                      "Do you have any close personal relationships (e.g. family members) at Acme?"):
            res = judge([FormField("#q", "text", label, required=True)])
            self.assertEqual(res[:2], ("ready", "owner_input"), label)

    def test_unlabelled_yes_no_beside_owner_question(self):
        res = judge([FormField("#a", "radio", "Do you have any close personal relationships at Acme?",
                               required=True, options=["Yes", "No"]),
                     FormField("#b", "radio", "", required=True, options=["Yes", "No"])],
                    note="no profile fact")
        self.assertEqual(res[:2], ("ready", "owner_input"))

    def test_non_owner_unknown_question_stays_failure(self):
        res = judge([FormField("#q", "text", "Zorblax index", required=True),
                     FormField("#s", "text", "SAT Score", required=True)])
        self.assertEqual(res[:2], ("partial", "no_answer"))

    def test_summary_headlines_and_todo_list(self):
        rs = [result("a", "lever", "ready", "owner_input", ["owner_input x1", "owner: SAT Score"]),
              result("b", "lever", "ready", "owner_input", ["owner: SAT Score", "owner: Address"]),
              result("c", "lever", "ready", "needs_model"), result("d", "lever", "broken", "no_form"),
              result("e", "ashby", "human_expected", "captcha")]
        text = probe.summarize(rs)
        self.assertIn("Reached review (ready + human_expected + owner_input): 4/5 = 80%", text)
        self.assertIn("Zero-touch (ready without owner_input; needs_model counts as ready): 1/5 = 20%", text)
        todo = text.split("Owner input needed at review (label: jobs)")[1]
        self.assertLess(todo.index("SAT Score"), todo.index("Address"))

    def test_compare_handles_old_reason_names(self):
        old = {"results": [{"ref": "a", "bucket": "partial", "reason": "profile_missing"},
                           {"ref": "b", "bucket": "ready", "reason": "ack_tick_at_review"},
                           {"ref": "c", "bucket": "mystery", "reason": "gone"}]}
        new = [result("a", "lever", "ready", "owner_input"), result("b", "lever", "ready", "owner_input"),
               result("c", "lever", "ready", "ready")]
        text = probe.compare(old, new)
        self.assertIn("improved", text)
        self.assertNotIn("regressed  ", text)


if __name__ == "__main__":
    unittest.main()


class TestScoreLabels(unittest.TestCase):
    def test_every_standardised_test_score_label_is_an_owner_item(self):
        from job_applier.apply.probe import _OWNER_LABEL
        for label in ("SAT Score", "ACT Score", "GRE Score", "GMAT Score", "LSAT", "TOEFL score", "Test scores"):
            self.assertTrue(_OWNER_LABEL.search(label), label)
        for label in ("Active Security Clearance(s)", "Can you perform all of the essential functions of this job"):
            self.assertTrue(_OWNER_LABEL.search(label), label)
        for label in ("Citizenship Status", "Are you legally authorized to work in the United States?"):
            self.assertTrue(_OWNER_LABEL.search(label), label)
        self.assertFalse(_OWNER_LABEL.search("Favourite programming language"))
