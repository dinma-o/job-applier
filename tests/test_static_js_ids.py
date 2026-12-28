"""Every element a page script wires up without a null check must exist in some page the server renders.

Discover's script called addEventListener on a filter select that no page rendered ("f-src"). The error stopped the
script at load, so rows, Pick and sorting all did nothing. This guards against the same slip in any page script."""
import re
import unittest
from pathlib import Path

from .webtest_util import WebBase

WEB = Path(__file__).resolve().parents[1] / "src" / "job_applier" / "web"
UNGUARDED = re.compile(r'\$\("([A-Za-z0-9_-]+)"\)\.addEventListener\(')


class StaticJsIdTests(unittest.TestCase):
    def test_unguarded_listeners_target_rendered_ids(self):
        py = "\n".join(p.read_text(encoding="utf-8") for p in WEB.rglob("*.py"))
        html = py + "\n".join(p.read_text(encoding="utf-8") for p in WEB.rglob("*.html"))
        missing = []
        for js in sorted((WEB / "static").glob("*.js")):
            for el_id in sorted(set(UNGUARDED.findall(js.read_text(encoding="utf-8")))):
                if not re.search(r'id=\\?["\']' + re.escape(el_id) + r'\\?["\']', html):
                    missing.append(f"{js.name}: {el_id}")
        self.assertEqual(missing, [], "page scripts wire up ids that no page renders")


class PagesLoadWithoutScriptErrors(WebBase):
    """A real browser loads every page and Discover's Pick toggles: a script error at load would leave them dead."""

    PAGES = ("/", "/discover", "/applications", "/needs", "/insights", "/profile", "/settings")

    def test_pages_have_no_script_errors_and_pick_works(self):
        try:
            from playwright.sync_api import sync_playwright
        except ImportError:
            self.skipTest("playwright not installed")
        for t in ("Software Engineer", "Backend Engineer", "Data Engineer"):
            self.add_job(t)
        token, _ = self.pair()
        errors = []
        try:
            with sync_playwright() as p:
                br = p.chromium.launch()
                ctx = br.new_context()
                ctx.add_cookies([{"name": "ja_session", "value": token, "url": f"http://127.0.0.1:{self.port}"}])
                pg = ctx.new_page()
                pg.on("pageerror", lambda e, where=None: errors.append(f"{pg.url}: {e}"))
                for path in self.PAGES:
                    pg.goto(f"http://127.0.0.1:{self.port}{path}", wait_until="load")
                    pg.wait_for_timeout(200)
                pg.goto(f"http://127.0.0.1:{self.port}/discover", wait_until="load")
                pick = pg.locator("li.job .dpick").first
                pick.click()
                pressed = pick.get_attribute("aria-pressed")
                br.close()
        except Exception as e:  # noqa: BLE001 - no browser installed
            if "Executable doesn't exist" in str(e) or "playwright install" in str(e):
                self.skipTest("no browser installed")
            raise
        self.assertEqual(errors, [])
        self.assertEqual(pressed, "true")


if __name__ == "__main__":
    unittest.main()
