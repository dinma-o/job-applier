"""A long question is shown in the app cut to 300 characters; the owner's answer must still reach the page's
field (BDO's AI-consent question was re-asked forever because the cut label never matched the full one)."""
import unittest
from unittest import mock

from job_applier.apply import browser
from job_applier.apply.fields import FormField, FormSnapshot

LONG = ("Example Co may use artificial intelligence enabled tools to support certain aspects of the recruitment "
        "process. While these tools assist our teams, our use of AI does not replace human decision making, and all "
        "employment-related outcomes are made by Example Co personnel. The use of AI is not required for your "
        "application to be considered. Do you consent to the use of these tools?")


class _Frame:
    def __init__(self):
        self.scripts = []

    def evaluate(self, script):
        self.scripts.append(script)
        return []  # nothing reported NOT FOUND: every fill landed


class LongLabelTests(unittest.TestCase):
    def setUp(self):
        p = mock.patch.object(browser.combobox, "fill_comboboxes", lambda *a, **k: (None, []))
        p.start()
        self.addCleanup(p.stop)

    def _snap(self, *labels):
        return FormSnapshot(page_url="https://x.test/apply",
                            fields=[FormField(f"#q{i}", "radio", lab, options=["Yes", "No"], required=True)
                                    for i, lab in enumerate(labels)])

    def test_label_cut_to_300_still_fills(self):
        self.assertGreater(len(LONG), 300)
        failed = browser.fill_owner_answers(None, _Frame(), self._snap(LONG, "What is your preferred language?"),
                                            [(LONG[:300], "Yes")])
        self.assertEqual(failed, [])

    def test_an_ambiguous_prefix_is_not_guessed(self):
        a, b = LONG + " Option A", LONG + " Option B"
        failed = browser.fill_owner_answers(None, _Frame(), self._snap(a, b), [(LONG[:300], "Yes")])
        self.assertEqual(failed, [LONG[:300]])

    def test_short_unknown_label_is_reported(self):
        failed = browser.fill_owner_answers(None, _Frame(), self._snap(LONG), [("Unknown", "Yes")])
        self.assertEqual(failed, ["Unknown"])


if __name__ == "__main__":
    unittest.main()
