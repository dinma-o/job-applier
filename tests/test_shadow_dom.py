"""Extraction and filling inside OPEN shadow roots (closed roots are unsupported: scripts cannot see them).
Offline synthetic page."""

from __future__ import annotations

import json
import unittest
from pathlib import Path

from job_applier.apply.extract_js import extract_script
from job_applier.apply.fields import FieldFill, FillPlan, parse_snapshot
from job_applier.apply.fill_js import fill_script

try:
    import playwright.sync_api  # noqa: F401
    HAVE_PW = True
except ImportError:
    HAVE_PW = False

PAGE = Path(__file__).parent / "fixtures" / "shadow_form.html"


@unittest.skipUnless(HAVE_PW, "playwright not installed")
class ShadowDomTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from playwright.sync_api import sync_playwright
        cls.pw = sync_playwright().start()
        cls.browser = cls.pw.chromium.launch()

    @classmethod
    def tearDownClass(cls):
        cls.browser.close()
        cls.pw.stop()

    def setUp(self):
        self.page = self.browser.new_page()
        self.page.goto(PAGE.as_uri())
        self.snap = parse_snapshot(json.dumps(self.page.evaluate(extract_script())))
        self.by_name = {f.name: f for f in self.snap.fields}

    def tearDown(self):
        self.page.close()

    def test_fields_and_labels(self):
        b = self.by_name
        self.assertEqual(b["note"].label, "Light note")  # light DOM sibling still works
        self.assertEqual(b["full_name"].label, "Full name")
        self.assertTrue(b["full_name"].required)
        self.assertEqual((b["email"].label, b["email"].kind, b["email"].required), ("Email address", "email", True))
        # the same id ("note") exists in both trees: for= resolves inside the control's own root
        self.assertEqual((b["city"].label, b["city"].kind, b["city"].options), ("Where are you based?", "select", ["Toronto", "Ottawa"]))
        self.assertEqual(b["resume"].kind, "file")
        self.assertEqual(b["resume"].label, "Resume")
        self.assertEqual(sorted(f.label for f in self.snap.fields if not f.name), ["Nickname", "Pronouns"])

    def test_selectors_work_in_playwright(self):
        for f in self.snap.fields:
            self.assertEqual(self.page.locator(f.selector).count(), 1, f.selector)
        self.assertEqual(self.by_name["email"].selector, "#em")

    def test_file_input_reachable_for_upload(self):
        loc = self.page.locator(self.by_name["resume"].selector)
        self.assertEqual(loc.get_attribute("type"), "file")

    def test_fill_inside_shadow_root(self):
        b = self.by_name
        plan = FillPlan(job_id="j", fills=[
            FieldFill(b["full_name"].selector, "text", "Full name", "Alex Rivera", "profile"),
            FieldFill(b["email"].selector, "email", "Email address", "alex@example.com", "profile"),
            FieldFill(b["city"].selector, "select", "Where are you based?", "Toronto", "profile"),
            FieldFill(b["note"].selector, "text", "Light note", "hello", "profile"),
        ])
        self.page.evaluate(fill_script(plan, alert=False))
        vals = self.page.evaluate("""() => { const r = document.querySelector('apply-widget').shadowRoot;
            return [r.querySelector('[name=full_name]').value, r.querySelector('#em').value,
                    r.querySelector('select').value, document.querySelector('#note').value]; }""")
        self.assertEqual(vals, ["Alex Rivera", "alex@example.com", "Toronto", "hello"])


if __name__ == "__main__":
    unittest.main()
