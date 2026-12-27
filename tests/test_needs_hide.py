"""Board 'Needs you' hide control: the block renders the control and refs, and the pure decide() logic (run in node)."""
import json
import shutil
import subprocess
import unittest
from pathlib import Path

from job_applier.web import pages_board

JS = Path(pages_board.__file__).parent / "static" / "needs-hide.js"
ROW = {"ref": "r1", "company": "Acme", "title": "Dev", "text": "Question", "status": "needs_you", "waited": 3}


class RenderTests(unittest.TestCase):
    def test_needs_page_has_toggle(self):
        from job_applier.web import pages_apps
        html = pages_apps.needs_page([dict(ROW)], csrf="x")
        self.assertIn('id="needsboardtoggle"', html)
        self.assertIn("needs-hide.js", html)

    def test_control_and_refs_rendered(self):
        try:
            html = pages_board.needs_block([dict(ROW, ref=f"r{i}") for i in range(5)], 1, None)
        except Exception as e:  # row shape drift: fall back to a clear failure
            self.fail(str(e))
        self.assertIn('aria-label="Hide Needs you"', html)
        self.assertIn('data-refs="r0 r1 r2 r3 r4 co0"', html)
        self.assertIn("needs-hide.js", html)
        self.assertNotIn("Show</button>", html)  # nothing to show on the Board itself

    def test_empty_has_no_control(self):
        self.assertNotIn("Hide Needs you", pages_board.needs_block([], 0, None))


@unittest.skipUnless(shutil.which("node"), "node not installed")
class DecideTests(unittest.TestCase):
    def run_decide(self, stored):
        code = f"console.log(JSON.stringify(require({json.dumps(str(JS))}).decide({json.dumps(stored)})))"
        return json.loads(subprocess.run(["node", "-e", code], capture_output=True, text=True, check=True).stdout)

    def test_nothing_stored_shows(self):
        self.assertFalse(self.run_decide(None)["hidden"])

    def test_stored_choice_hides_whatever_appears_later(self):
        self.assertTrue(self.run_decide({"refs": ["a", "b"]})["hidden"])

    def test_junk_storage_shows(self):
        self.assertFalse(self.run_decide({"x": 1})["hidden"])


if __name__ == "__main__":
    unittest.main()
