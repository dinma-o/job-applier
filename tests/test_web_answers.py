"""A116: the hand-off page shows the open questions as real controls (escaped), the answers route validates and hands them
to the waiting flow, remembers on request, /api/needs exposes the fields, and the heartbeat keeps the wait open."""

from __future__ import annotations

import json
import unittest

from job_applier.apply import answer_bank as bank
from job_applier.apply import handoff
from job_applier.web import board

from .test_web_live import LiveBase
from .webtest_util import wait_for

FIELDS = [
    {"id": "q1", "label": "What is your target salary range?", "kind": "select", "ftype": "combobox", "searchable": False,
     "options": ["$60,000 - $70,000", "$70,000 - $80,000"], "required": True, "consent": False, "remember": True, "selector": "#sal"},
    {"id": "q2", "label": "Open to relocation?", "kind": "radio", "ftype": "radio", "searchable": False, "options": ["Yes", "No"],
     "required": True, "consent": False, "remember": True, "selector": "input[name=r]"},
    {"id": "q3", "label": "May we run a <b>background</b> check?", "kind": "checkbox", "ftype": "checkbox", "searchable": False,
     "options": [], "required": True, "consent": True, "remember": False, "selector": "#bg"},
    {"id": "q4", "label": "Preferred name", "kind": "text", "ftype": "text", "searchable": False, "options": [],
     "required": False, "consent": False, "remember": True, "selector": "#pn"},
    {"id": "q5", "label": "Anything else?", "kind": "textarea", "ftype": "textarea", "searchable": False, "options": [],
     "required": False, "consent": False, "remember": True, "selector": "#t"},
]


class AnswerRoutes(LiveBase):
    def script(self, job_id, report, hooks):
        hand = hooks.handoff
        hand.poll = 0.05
        hand.page, hand.message = self.page, "This step still needs you: A, B. Complete it in the browser window."
        hand.fields = [dict(f) for f in FIELDS]
        got = hand.wait("needs_input", lambda: False, page_kind="")
        self.got = (got, hand.answers)
        hand.page = None
        return ("ready_to_review", "")

    def _ref_path(self, suffix):
        return f"/api/needs/{self.ref}/{suffix}"

    def test_page_renders_each_kind_escaped_with_remember_defaults(self):
        self.go()
        st, _, body = self.request("GET", f"/live/{self.ref}", cookie=self.token)
        html = body.decode()
        self.assertEqual(st, 200)
        self.assertIn("Acme needs 5 answers", html)
        self.assertIn("<select", html)
        self.assertIn('<option value="$70,000 - $80,000">', html)
        self.assertIn('type="radio"', html)
        self.assertIn('type="checkbox" data-q="q3"', html)
        self.assertIn("<textarea", html)
        self.assertIn('type="text" data-q="q4"', html)
        self.assertNotIn("<b>background</b>", html)  # the label is escaped
        self.assertIn("&lt;b&gt;background&lt;/b&gt;", html)
        self.assertIn('<details class="seepage"', html)  # the live view is an optional disclosure
        self.assertIn('data-rem="q1" checked', html)  # salary / preference: remember on
        self.assertIn('data-rem="q3">', html)  # consent: remember off
        self.assertIn("Nothing is pre-selected", html)
        self.assertNotIn("#sal", html)  # no selectors in the page
        self.post(f"/api/continue", {"ref": self.ref})

    def test_api_needs_exposes_fields_without_selectors(self):
        self.go()
        st, _, body = self.request("GET", "/api/needs", cookie=self.token)
        row = json.loads(body)["rows"][0]
        self.assertEqual([f["label"] for f in row["fields"]][:1], ["What is your target salary range?"])
        self.assertEqual(row["fields"][0]["options"], ["$60,000 - $70,000", "$70,000 - $80,000"])
        self.assertEqual({f["kind"] for f in row["fields"]}, {"select", "radio", "checkbox", "text", "textarea"})
        self.assertNotIn("selector", json.dumps(row))
        self.assertEqual(row["text"], "5 questions only you can answer")
        self.post("/api/continue", {"ref": self.ref})

    def test_post_answers_hands_them_to_the_flow_and_remembers_only_what_is_asked(self):
        self.go()
        st, out = self.post(self._ref_path("answers"), {
            "answers": {"q1": "$70,000 - $80,000", "q2": "No", "q3": True, "q4": "Sam"},
            "remember": {"q1": True, "q4": True}})
        self.assertEqual((st, out["ok"]), (200, True), out)
        self.assertTrue(wait_for(lambda: hasattr(self, "got")))
        got, answers = self.got
        self.assertEqual(got, "resumed")
        self.assertEqual(answers, {"q1": "$70,000 - $80,000", "q2": "No", "q3": True, "q4": "Sam"})
        rows = {r.question_pattern: r for r in bank.load_bank(self.settings.path(self.settings.paths.answer_bank))}
        self.assertEqual(rows["What is your target salary range?"].answer, "$70,000 - $80,000")
        self.assertIn("salary range", rows)
        self.assertEqual(rows["Preferred name"].answer, "Sam")
        self.assertNotIn("Open to relocation?", rows)  # not ticked "remember"
        self.assertFalse([k for k in rows if "background" in k])  # consent never remembered unless asked
        audit = (self.data / "web_audit.log").read_text()
        self.assertIn(" answers ", audit)
        self.assertNotIn("Sam", audit)

    def test_post_rejects_bad_answers_and_unauthenticated(self):
        self.go()
        st, out = self.post(self._ref_path("answers"), {"answers": {"q1": "$1 - $2"}})
        self.assertEqual(st, 400)
        st, out = self.post(self._ref_path("answers"), {"answers": {"q9": "x"}})
        self.assertEqual(st, 400)
        st, _ = self.post(self._ref_path("answers"), {"answers": {"q4": "x"}}, csrf=False)
        self.assertEqual(st, 403)
        st, _, _ = self.request("POST", self._ref_path("answers"), json_body={"answers": {"q4": "x"}}, csrf=self.csrf)
        self.assertIn(st, (401, 403, 303))  # no cookie
        self.assertFalse(hasattr(self, "got"))
        self.post("/api/continue", {"ref": self.ref})

    def test_heartbeat_extends_the_wait(self):
        self.go()
        jid = self.job.job_id

        def left():
            return next(w["minutes_left"] for w in handoff.list_waiting(self.data) if w["id"] == jid)
        before = left()
        st, out = self.post(self._ref_path("heartbeat"))
        self.assertEqual((st, out["waiting"]), (200, True))
        self.assertGreaterEqual(left(), before)
        self.post("/api/continue", {"ref": self.ref})


class NoFieldsKeepsOldPage(LiveBase):
    def test_no_fields_no_form_and_no_disclosure(self):
        self.go()
        st, _, body = self.request("GET", f"/live/{self.ref}", cookie=self.token)
        html = body.decode()
        self.assertNotIn("answers", html.split("<main")[1].split("</main>")[0].replace("answers.js", ""))
        self.assertNotIn("seepage", html)
        self.assertIn('id="live"', html)
        self.post("/api/continue", {"ref": self.ref})


if __name__ == "__main__":
    unittest.main()
