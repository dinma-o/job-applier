"""A19: ambiguous include words need technical evidence; clearly non-technical families are NOT_TECHNICAL."""

from __future__ import annotations

import unittest

from job_applier.models import Stage
from job_applier.pipeline.filter import evaluate, reason_code, rule_block, technical_verdict

from .test_muse_rules import NOW, mk, real

EMBEDDED = "You will write firmware in C for an embedded microcontroller board and debug with Python scripts."


def verdict(title, desc=""):
    return technical_verdict(mk(title, desc=desc), real())[0]


class NonTechnicalTests(unittest.TestCase):
    def test_walmart_style_titles_rejected(self):
        for title in ("Front End Checkout Team Associate", "Mobile Mortgage Advisor Representative",
                      "Security & Asset Protection Associate", "Welding Engineer"):
            with self.subTest(title=title):
                j = mk(title, desc="Help customers and keep the store running safely every shift.")
                stage, reason = evaluate(j, real(), now=NOW)
                self.assertEqual(stage, Stage.FILTERED_OUT)
                self.assertEqual(reason_code(reason), "NOT_TECHNICAL")
                self.assertTrue(rule_block(j, real()))

    def test_front_end_hyphen_variant_also_rejected(self):
        self.assertEqual(verdict("Front-End Checkout Associate", "x"), "no")

    def test_welding_engineer_without_evidence(self):
        self.assertEqual(verdict("Welding Engineer", "Weld structural steel."), "no")


class StrongTitleTests(unittest.TestCase):
    def test_strong_titles_pass_without_description(self):
        for title in ("Front-End Developer", "Software Engineer", "IT Support Analyst", "Data Engineer"):
            with self.subTest(title=title):
                stage, reason = evaluate(mk(title), real(), now=NOW)
                self.assertEqual(stage, Stage.PASSED_FILTER, reason)

    def test_internship_examples_pass(self):
        for title in ("Computer Architecture Intern", "Information Technology Co-op",
                      "Co-op, Robotics Research – Computer Vision"):
            with self.subTest(title=title):
                j = mk(title, desc="Open to recent graduates.")
                stage, reason = evaluate(j, real(), now=NOW)
                self.assertEqual(stage, Stage.PASSED_FILTER, reason)
                self.assertFalse(rule_block(j, real()))


class WeakTitleTests(unittest.TestCase):
    def test_electrical_engineer_with_evidence_passes(self):
        j = mk("Electrical Engineer", desc=EMBEDDED)
        self.assertEqual(evaluate(j, real(), now=NOW)[0], Stage.PASSED_FILTER)
        self.assertEqual(rule_block(j, real()), "")

    def test_electrical_engineer_without_evidence_rejected(self):
        j = mk("Electrical Engineer", desc="Design power distribution panels and review drawings.")
        stage, reason = evaluate(j, real(), now=NOW)
        self.assertEqual(stage, Stage.FILTERED_OUT)
        self.assertEqual(reason_code(reason), "NOT_TECHNICAL")
        self.assertTrue(rule_block(j, real()))

    def test_weak_title_without_description_is_provisional_not_rejected(self):
        j = mk("Electrical Engineer")
        stage, reason = evaluate(j, real(), now=NOW)
        self.assertEqual(stage, Stage.PROVISIONAL)
        self.assertIn("technical evidence pending", reason)
        self.assertEqual(reason_code(reason), "TECH_PENDING")
        self.assertEqual(rule_block(j, real()), "")  # not blocked while the text is missing

    def test_pending_resolves_when_description_loads(self):
        self.assertEqual(evaluate(mk("Electrical Engineer", desc=EMBEDDED), real(), now=NOW)[0], Stage.PASSED_FILTER)
        self.assertEqual(evaluate(mk("Electrical Engineer", desc="Panels."), real(), now=NOW)[0], Stage.FILTERED_OUT)

    def test_it_token_is_case_sensitive(self):
        self.assertEqual(verdict("IT Analyst"), "ok")
        stage, reason = evaluate(mk("Analyst, it depends"), real(), now=NOW)
        self.assertEqual(reason_code(reason), "TITLE_NOT_INCLUDED")


if __name__ == "__main__":
    unittest.main()


class AccuracyPassTests(unittest.TestCase):
    """New weak families: judged on description evidence, never admitted on the title alone. No hardware words (D4)."""

    EVID = "Python, SQL, Linux, Docker and git are used daily."

    def stage(self, title, desc=""):
        return evaluate(mk(title, desc=desc), real(), now=NOW)

    def test_new_families_pass_with_evidence(self):
        for t in ("Quality Assurance Analyst", "Application Support Analyst", "Service Desk Analyst", "SOC Analyst, Junior",
                  "Threat Intelligence Analyst", "Identity and Access Management Analyst"):
            with self.subTest(title=t):
                self.assertEqual(self.stage(t, self.EVID)[0], Stage.PASSED_FILTER)

    def test_new_families_rejected_without_evidence_and_provisional_without_text(self):
        for t in ("Quality Assurance Analyst", "Service Desk Analyst"):
            with self.subTest(title=t):
                s, r = self.stage(t, "Greet guests and answer phones all day.")
                self.assertEqual((s, reason_code(r)), (Stage.FILTERED_OUT, "NOT_TECHNICAL"))
                self.assertEqual(self.stage(t)[0], Stage.PROVISIONAL)

    def test_qa_specialist_stays_excluded_and_hardware_not_added(self):
        s, r = self.stage("Quality Assurance Specialist, Nuclear", self.EVID)
        self.assertEqual(reason_code(r), "TITLE_EXCLUDED")
        for t in ("FPGA Design Engineer New Grad", "VLSI Physical Design", "ASIC Verification"):
            c = real()
            for word in ("fpga", "asic", "vlsi", "rtl"):
                self.assertNotIn(word, [x.lower() for x in c.title_include + c.title_weak + c.title_strong])

    def test_excluded_title_is_labelled_excluded_not_not_included(self):
        s, r = self.stage("Senior Account Representative")
        self.assertEqual(reason_code(r), "TITLE_EXCLUDED")
        s, r = self.stage("Warehouse Associate")
        self.assertEqual(reason_code(r), "TITLE_NOT_INCLUDED")
