"""Tests for the application autofill subsystem (no network, no browser)."""

from __future__ import annotations

import csv
import json
import shutil
import subprocess
import tempfile
import tomllib
import unittest
from pathlib import Path

from job_applier.apply import answer_bank as ab
from job_applier.apply.extract_js import extract_script
from job_applier.apply.fields import (
    Confidence,
    DraftAnswer,
    FieldFill,
    FillPlan,
    FormField,
    FormSnapshot,
    parse_snapshot,
)
from job_applier.apply.fill_js import fill_script, js_json
from job_applier.apply.mapper import build_plan, pick_option
from job_applier.apply.session import learn_from_plan, load_plan, plan_path, review_table, save_plan
from job_applier.config import Settings
from job_applier.llm.base import LLMError
from job_applier.models import Company, Job, Profile
from job_applier.validation import ValidationError, from_dict

ROOT = Path(__file__).resolve().parents[1]
NODE = shutil.which("node")


def _profile() -> Profile:
    with (ROOT / "config" / "profile.example.toml").open("rb") as f:
        return from_dict(Profile, tomllib.load(f))


def _job() -> Job:
    return Job(job_id="acme:greenhouse:1", company_id="acme", source="greenhouse",
               source_job_id="1", title="Backend Intern", description_text="Build APIs.")


def _field(label: str, kind: str = "text", **kw) -> FormField:
    return FormField(selector=kw.pop("selector", "#" + label.replace(" ", "_")), kind=kind,
                     label=label, **kw)


class StubLLM:
    model_label = "stub"

    def __init__(self, answer: DraftAnswer | None = None, error: Exception | None = None):
        self.answer = answer or DraftAnswer("I built rate limiting.", ["northwind-1"], Confidence.HIGH)
        self.error = error
        self.calls: list[dict] = []

    def call_json(self, **kw):
        self.calls.append(kw)
        if self.error:
            raise self.error
        return self.answer

    def call_text(self, **kw):  # pragma: no cover - unused
        raise NotImplementedError


def _plan(fields: list[FormField], llm=None, bank=None, **kw) -> FillPlan:
    return build_plan(FormSnapshot("https://x.test/apply", "Apply", fields), job=_job(),
                      company=Company("acme", "Acme", why_interested="its mission"),
                      profile=_profile(), bank=bank or [], llm=llm, **kw)


def _by_label(plan: FillPlan, label: str) -> FieldFill:
    for f in plan.fills + plan.manual:
        if f.label == label:
            return f
    raise AssertionError(f"{label!r} not in plan")


# ------------------------------------------------------------------------ snapshot


class ParseSnapshotTests(unittest.TestCase):
    def test_valid(self):
        snap = parse_snapshot(json.dumps({"page_url": "u", "fields": [
            {"selector": "#a", "kind": "TEXT", "label": " Name * ", "max_length": -1}]}))
        self.assertEqual(snap.fields[0].kind, "text")
        self.assertEqual(snap.fields[0].max_length, 0)

    def test_oversize(self):
        with self.assertRaises(ValidationError):
            parse_snapshot(" " * 1_000_001)

    def test_too_many_fields(self):
        fields = [{"selector": f"#f{i}", "kind": "text", "label": "x"} for i in range(301)]
        with self.assertRaises(ValidationError):
            parse_snapshot(json.dumps({"fields": fields}))

    def test_long_labels_truncated_and_controls_stripped(self):
        snap = parse_snapshot(json.dumps({"fields": [{
            "selector": "#a", "kind": "select", "label": "L" * 900 + "\x1b[31m",
            "options": ["o" * 900, "a‮b"]}]}))
        f = snap.fields[0]
        self.assertEqual(len(f.label), 500)
        self.assertEqual(len(f.options[0]), 500)
        self.assertNotIn("‮", f.options[1])

    def test_invalid_json(self):
        for text in ("not json", "[1]", "[" * 100000):
            with self.assertRaises(ValidationError):
                parse_snapshot(text)


# ------------------------------------------------------------------------ answer bank


class AnswerBankTests(unittest.TestCase):
    def setUp(self):
        self.bank = [
            ab.BankEntry("why do you want to work here", "A {company}", approved=True),
            ab.BankEntry("hidden secret question", "never", approved=False),
            ab.BankEntry("how did you hear about this role", "Careers page", approved=True),
        ]

    def test_exact_and_containment(self):
        self.assertEqual(ab.match(self.bank, "Why do you want to work here? *").answer, "A {company}")
        self.assertIsNotNone(ab.match(self.bank, "Please tell us: why do you want to work here at Acme (200 words)"))

    def test_fuzzy_threshold(self):
        self.assertIsNotNone(ab.match(self.bank, "How did you hear about the role"))
        self.assertIsNone(ab.match(self.bank, "How did you hear about the role", threshold=0.99))
        self.assertIsNone(ab.match(self.bank, "Favourite colour"))

    def test_approved_only(self):
        self.assertIsNone(ab.match(self.bank, "hidden secret question"))

    def test_render_substitutes_only_known_placeholders(self):
        e = ab.BankEntry("p", "{company} {role} {why_interested} {0.__class__} {other}", approved=True)
        out = ab.render_answer(e, company="Acme", role="Dev", why_interested="mission")
        self.assertEqual(out, "Acme Dev mission {0.__class__} {other}")

    def test_append_escapes_and_keeps_rows(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "bank.csv"
            p.write_text("question_pattern,answer,category,approved,last_used,source_job\nq1,a1,c,yes,,", encoding="utf-8")
            ab.append_entries(p, [ab.BankEntry("=HYPERLINK(\"http://evil\")", "+cmd", "x", False, "", "j")])
            with p.open(encoding="utf-8") as fh:
                rows = list(csv.reader(fh))
            self.assertEqual(rows[1][:2], ["q1", "a1"])
            self.assertEqual(rows[2][0][0], "'")
            self.assertEqual(rows[2][1], "'+cmd")
            self.assertEqual(rows[2][3], "no")
            loaded = ab.load_bank(p)
            self.assertEqual(loaded[1].answer, "+cmd")  # unescaped on read


# --------------------------------------------------------------------------- mapper


class MapperTests(unittest.TestCase):
    def test_identity_fields(self):
        plan = _plan([
            _field("First Name"), _field("Last Name"), _field("Email", "email"),
            _field("Phone", "tel"), _field("LinkedIn Profile", "url"), _field("GitHub", "url"),
            _field("Website", "url"), _field("Current Company"), _field("University"),
        ])
        self.assertEqual(plan.manual, [])
        v = {f.label: f.value for f in plan.fills}
        self.assertEqual(v["First Name"], "Alex")
        self.assertEqual(v["Last Name"], "Rivera")
        self.assertEqual(v["Email"], "alex.rivera@example.com")
        self.assertEqual(v["Phone"], "+1-555-0100")
        self.assertIn("linkedin.com", v["LinkedIn Profile"])
        self.assertIn("github.com", v["GitHub"])
        self.assertEqual(v["Website"], "https://example.com")
        self.assertEqual(v["Current Company"], "Northwind Telematics")
        self.assertEqual(v["University"], "Example University")

    def test_name_split_on_last_space(self):
        prof = _profile()
        prof.name = "Mary Ann Smith"
        plan = build_plan(FormSnapshot(fields=[_field("First Name"), _field("Last Name")]),
                          job=_job(), company=None, profile=prof, bank=[], llm=None)
        self.assertEqual([f.value for f in plan.fills], ["Mary Ann", "Smith"])

    def test_eeo_uses_fixed_answers_only_and_never_llm(self):
        llm = StubLLM()
        prof = _profile()
        prof.fixed_answers["race_ethnicity"] = ""
        fields = [
            _field("What is your gender identity?", "textarea"),
            _field("Race / ethnicity", "textarea"),  # empty fixed answer -> manual
            _field("Do you have a disability? Describe", "textarea"),
            _field("What is your sexual orientation?", "textarea"),  # no key at all
            _field("Are you a protected veteran?", "select", options=["Yes", "No", "I prefer not to answer"]),
        ]
        plan = build_plan(FormSnapshot(fields=fields), job=_job(), company=None, profile=prof,
                          bank=[ab.BankEntry("sexual orientation", "x", approved=True)], llm=llm)
        self.assertEqual(llm.calls, [])
        self.assertEqual(_by_label(plan, "What is your gender identity?").value, "Prefer not to say")
        self.assertEqual(_by_label(plan, "Race / ethnicity").source, "manual")
        self.assertEqual(_by_label(plan, "What is your sexual orientation?").source, "manual")
        self.assertEqual(_by_label(plan, "Are you a protected veteran?").value, "I prefer not to answer")

    def test_sponsorship_select_normalization(self):
        plan = _plan([_field("Will you require sponsorship?", "select",
                             options=["Yes, I will require sponsorship", "No, I do not require sponsorship"])])
        self.assertEqual(plan.fills[0].value, "No, I do not require sponsorship")
        self.assertEqual(pick_option("No", ["Yes", "No"]), "No")

    def test_no_matching_option_goes_manual(self):
        plan = _plan([_field("Are you legally authorized to work in the US?", "radio",
                             options=["Yes", "No"])])
        self.assertEqual(plan.fills, [])
        self.assertIn("Authorized to work in Canada", plan.manual[0].note)
        self.assertIsNone(pick_option("Blue", ["Red", "Green"]))

    def test_file_goes_manual_with_resume_path(self):
        plan = _plan([_field("Resume", "file")], resume_path="/tmp/cv.pdf")
        self.assertEqual(plan.manual[0].note, "upload your resume: /tmp/cv.pdf")

    def test_date_field_requires_iso(self):
        plan = _plan([_field("Start date", "date")])
        self.assertEqual(plan.fills, [])
        self.assertIn("YYYY-MM-DD", plan.manual[0].note)

    def test_bank_answer_rendered(self):
        bank = [ab.BankEntry("why do you want to work here", "I like {company} for {why_interested}.", approved=True)]
        plan = _plan([_field("Why do you want to work here?", "textarea")], bank=bank)
        f = plan.fills[0]
        self.assertEqual((f.source, f.value), ("answer_bank", "I like Acme for its mission."))
        self.assertFalse(f.needs_review)

    def test_llm_draft_flagged_and_bad_ids_dropped(self):
        llm = StubLLM(DraftAnswer("Fake cite.", ["made-up"], Confidence.LOW))
        plan = _plan([_field("Describe a project you are proud of", "textarea")], llm=llm)
        f = plan.fills[0]
        self.assertTrue(f.needs_review)
        self.assertEqual(f.source, "llm")
        self.assertIn("no evidence cited", f.note)
        self.assertEqual(llm.calls[0]["task"], "apply.answer")
        self.assertEqual(llm.calls[0]["prompt_version"], "apply-answer-v1")
        self.assertIn("<question>", llm.calls[0]["user"])

    def test_llm_valid_ids_kept_and_truncated(self):
        llm = StubLLM(DraftAnswer("word " * 100, ["northwind-1", "bogus"], Confidence.HIGH))
        plan = _plan([_field("Tell us about yourself", "textarea", max_length=50)], llm=llm)
        f = plan.fills[0]
        self.assertLessEqual(len(f.value), 50)
        self.assertTrue(f.needs_review)
        self.assertIn("northwind-1", f.note)
        self.assertNotIn("bogus,", f.note)
        self.assertIn("truncated", f.note)

    def test_llm_error_goes_manual_without_message(self):
        llm = StubLLM(error=LLMError("secret details"))
        plan = _plan([_field("Why us?", "textarea")], llm=llm)
        self.assertEqual(plan.fills, [])
        self.assertIn("LLMError", plan.manual[0].note)
        self.assertNotIn("secret", plan.manual[0].note)

    def test_max_llm_fields_cap(self):
        llm = StubLLM()
        fields = [_field(f"Question number {i}", "textarea") for i in range(5)]
        plan = _plan(fields, llm=llm, max_llm_fields=2)
        self.assertEqual(len(llm.calls), 2)
        self.assertEqual(len(plan.fills), 2)
        self.assertEqual(len(plan.manual), 3)

    def test_no_llm_free_text_manual(self):
        plan = _plan([_field("Why us?", "textarea")], llm=None)
        self.assertEqual(plan.manual[0].source, "manual")


# -------------------------------------------------------------------------- fill js


def _sample_plan() -> FillPlan:
    return FillPlan(
        job_id="j", page_url="u",
        fills=[
            FieldFill("#a", "text", "Name", "Alex </script><script>alert(1) x", "profile"),
            FieldFill("#s", "select", "Sel", "No", "profile"),
            FieldFill("input[type=radio][name=\"r\"]", "radio", "Radio", "Yes", "llm", True, "n"),
            FieldFill("#c", "checkbox", "Check", "true", "profile"),
        ],
        manual=[FieldFill("#f", "file", "Resume", "", "manual", True, "upload")],
    )


FORBIDDEN = ["submit(", "requestSubmit", "fetch(", "XMLHttpRequest", "sendBeacon", "localStorage",
             "sessionStorage", "document.cookie", "location.href =", "keydown", "keypress",
             "WebSocket", "import(", "eval(", "new Function"]


class FillJsTests(unittest.TestCase):
    def test_json_embedding_escapes(self):
        out = js_json(["</script>", "a b c", "<!--"])
        self.assertNotIn("</", out)
        self.assertNotIn("<!--", out)
        self.assertNotIn(" ", out)
        self.assertEqual(json.loads(out), ["</script>", "a\u2028b\u2029c", "<!--"])
        script = fill_script(_sample_plan())
        self.assertNotIn("</script>", script)
        self.assertNotIn(" ", script)

    def test_forbidden_tokens_absent(self):
        for script in (fill_script(_sample_plan()), extract_script()):
            for token in FORBIDDEN:
                self.assertNotIn(token, script, token)

    def test_single_click_in_radio_branch(self):
        script = fill_script(_sample_plan())
        self.assertEqual(script.count(".click()"), 1)
        start = script.index("function fillRadio")
        end = script.index("function apply(")
        self.assertTrue(start < script.index(".click()") < end)
        self.assertNotIn(".click()", extract_script())

    def test_manual_fills_not_applied(self):
        script = fill_script(_sample_plan())
        self.assertIn('"field": "Resume"', script)  # listed for the user only
        self.assertEqual(script.count('"selector": "#f"'), 0)

    def test_placeholder_text_in_data_is_not_reexpanded(self):
        plan = FillPlan("j", fills=[FieldFill("#a", "text", "__MANUAL__", "__FILLS__", "profile")])
        script = fill_script(plan)
        self.assertEqual(script.count('"__FILLS__"'), 1)

    def _node_check(self, source: str):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "s.js"
            p.write_text(source, encoding="utf-8")
            r = subprocess.run([NODE, "--check", str(p)], capture_output=True, text=True, timeout=60)
            self.assertEqual(r.returncode, 0, r.stderr)

    @unittest.skipUnless(NODE, "node not installed")
    def test_node_check_fill(self):
        self._node_check(fill_script(_sample_plan()))

    @unittest.skipUnless(NODE, "node not installed")
    def test_node_check_extract(self):
        self._node_check(extract_script())


# --------------------------------------------------------------------------- session


class SessionTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        (self.root / "config").mkdir()
        self.settings = Settings(root=self.root)

    def tearDown(self):
        self._tmp.cleanup()

    def test_round_trip(self):
        plan = _sample_plan()
        path = save_plan(plan, self.settings)
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        self.assertEqual(load_plan(self.settings, plan.job_id), plan)

    def test_path_stays_inside(self):
        base = (self.settings.data_dir / "apply").resolve()
        for job_id in ("../../etc", "/etc/passwd", "a/../../b"):
            self.assertTrue(plan_path(self.settings, job_id).is_relative_to(base), job_id)

    def test_load_missing_and_invalid(self):
        with self.assertRaises(FileNotFoundError):
            load_plan(self.settings, "nope")
        p = plan_path(self.settings, "bad")
        p.parent.mkdir(parents=True)
        p.write_text("{not json")
        with self.assertRaises(ValidationError):
            load_plan(self.settings, "bad")

    def test_review_table(self):
        plan = _sample_plan()
        plan.fills[0].value = "x|y" + "z" * 200
        table = review_table(plan)
        self.assertIn("| Field | Value | Source | Needs review | Note |", table)
        self.assertIn("You must do:", table)
        self.assertIn("- Resume: upload", table)
        self.assertIn("x\\|y", table)
        self.assertNotIn("z" * 100, table)

    def test_learn_appends_unapproved_and_skips_duplicates(self):
        bank = self.settings.path(self.settings.paths.answer_bank)
        bank.write_text("question_pattern,answer,category,approved,last_used,source_job\n"
                        "why us,old,motivation,yes,,\n", encoding="utf-8")
        plan = FillPlan("job-1", fills=[
            FieldFill("#a", "textarea", "Why us?", "dup", "llm", True),
            FieldFill("#b", "textarea", "Describe a project", "=SUM(1)", "llm", True),
            FieldFill("#c", "text", "Name", "Alex", "profile"),
        ])
        self.assertEqual(learn_from_plan(plan, self.settings), 1)
        self.assertEqual(learn_from_plan(plan, self.settings), 0)  # now a duplicate
        rows = ab.load_bank(bank)
        self.assertEqual(len(rows), 2)
        self.assertFalse(rows[1].approved)
        self.assertEqual((rows[1].source_job, rows[1].answer), ("job-1", "=SUM(1)"))
        self.assertIn("'=SUM(1)", bank.read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
