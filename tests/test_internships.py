"""Internships / co-ops: included when open to new grads, STUDENT_ONLY when the text requires being a student."""

from __future__ import annotations

import unittest

from job_applier.models import Stage
from job_applier.pipeline.filter import evaluate, reason_code, rule_block, stretch_flags

from .test_muse_rules import NOW, mk, real
from .webtest_util import WebBase


def stage_of(job):
    return evaluate(job, real(), now=NOW)


class InternRuleTests(unittest.TestCase):
    def test_returning_to_school_is_student_only(self):
        for text in ("You must be returning to full-time studies in the fall.",
                     "Candidates must be returning to school after the work term.",
                     "Must be enrolled in a university for the duration of the internship.",
                     "Applicants are currently enrolled and returning to their program.",
                     "You are enrolled in a co-op program at your school.",
                     "Have at least one academic term remaining.",
                     "Not graduating before May 2028."):
            j = mk("Software Engineer Intern", desc=text)
            stage, reason = stage_of(j)
            self.assertEqual(stage, Stage.FILTERED_OUT, text)
            self.assertEqual(reason_code(reason), "STUDENT_ONLY", text)
            self.assertTrue(rule_block(j, real()), text)

    def test_welcoming_grads_is_included(self):
        j = mk("Software Engineer Intern", desc="Open to recent graduates. Must be returning to school? No need.")
        self.assertEqual(stage_of(j)[0], Stage.PASSED_FILTER)
        j = mk("Software Developer Co-op", desc="Graduating in 2027? Must be returning to school after the term.")
        self.assertEqual(stage_of(j)[0], Stage.PASSED_FILTER)

    def test_vague_wording_is_included(self):
        for text in ("Open to students or recent graduates.", "Currently pursuing a degree in computer science."):
            self.assertEqual(stage_of(mk("Backend Developer Intern", desc=text))[0], Stage.PASSED_FILTER, text)

    def test_employment_type_marks_internship(self):
        j = mk("Software Engineer", desc="Must be returning to school.", etype="Internship")
        self.assertEqual(reason_code(stage_of(j)[1]), "STUDENT_ONLY")

    def test_missing_description_included(self):
        self.assertEqual(stage_of(mk("Software Engineer Intern"))[0], Stage.PASSED_FILTER)

    def test_non_intern_unaffected(self):
        j = mk("Software Engineer", desc="Must be returning to school.")
        self.assertEqual(stage_of(j)[0], Stage.PASSED_FILTER)
        self.assertEqual(stage_of(mk("Senior Software Engineer Intern"))[0], Stage.FILTERED_OUT)

    def test_flag(self):
        self.assertIn("Internship", stretch_flags(mk("Software Engineer Intern")))
        self.assertNotIn("Internship", stretch_flags(mk("Software Engineer")))


class InternBoardTests(WebBase):
    def test_board_shows_internship_tag_and_hides_student_only(self):
        ok = self.add_job("Software Engineer Intern", desc="Students or recent graduates welcome.")
        bad = self.add_job("Software Developer Intern", desc="Must be returning to school after the work term.")
        token, _ = self.pair()
        _, _, body = self.request("GET", "/discover", cookie=token)  # the roles list moved from Home to Discover
        html = body.decode()
        from job_applier.web import board
        self.assertIn(f'data-ref="{board.job_ref(ok.job_id)}"', html)
        self.assertNotIn(board.job_ref(bad.job_id), html)
        import re
        row = re.search(r'<li[^>]*data-ref="%s"[^>]*>' % board.job_ref(ok.job_id), html).group(0)
        self.assertIn('data-intern="1"', row)  # Discover marks internships on the row and counts them in the Internships chip
        self.assertIn("Internships", html)


if __name__ == "__main__":
    unittest.main()
