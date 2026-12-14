"""Trimming bullets to fit a page: fair, deterministic, never empties an entry."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest import mock

from job_applier.config import ResumeSettings, Settings
from job_applier.models import Bullet, Experience, Profile
from job_applier.packet import latex
from job_applier.packet.latex import _kept_bullet_ids, _render_body, min_trim_bullets


def profile() -> Profile:
    def mk(p, n):
        return [Bullet(id=f"{p}-{i}", text=f"{p} bullet {i}") for i in range(1, n + 1)]
    return Profile(name="Alex Rivera", experiences=[
        Experience("a", "work", "Dev", "Org A", bullets=mk("a", 4)),
        Experience("b", "work", "Dev", "Org B", bullets=mk("b", 4)),
        Experience("p", "project", "Tool", "", bullets=mk("p", 3)),
        Experience("e", "education", "BSc", "Example University", bullets=mk("e", 1)),
    ])


class KeepTests(unittest.TestCase):
    def test_every_entry_keeps_one_even_below_floor(self):
        p = profile()
        self.assertEqual(min_trim_bullets(p), 3)
        for n in (0, 1, 2, 3):
            keep = _kept_bullet_ids(p, {}, n)
            self.assertEqual(keep, {"a-1", "b-1", "p-1"})

    def test_cuts_are_spread_not_taken_from_the_tail(self):
        keep = _kept_bullet_ids(profile(), {}, 6)
        self.assertEqual(keep, {"a-1", "b-1", "p-1", "a-2", "b-2", "p-2"})
        keep = _kept_bullet_ids(profile(), {}, 10)  # drops only the deepest of the oldest entries
        self.assertEqual(len(keep), 10)
        self.assertNotIn("b-4", keep)  # the last round drops the oldest entries first
        self.assertIn("a-4", keep)
        self.assertIn("p-3", keep)

    def test_tailored_bullets_rank_first_within_an_entry(self):
        keep = _kept_bullet_ids(profile(), {"a-3": "x"}, 3)
        self.assertEqual(keep, {"a-3", "b-1", "p-1"})

    def test_none_keeps_everything_and_is_deterministic(self):
        self.assertIsNone(_kept_bullet_ids(profile(), {}, None))
        self.assertEqual(_kept_bullet_ids(profile(), {}, 7), _kept_bullet_ids(profile(), {}, 7))

    def test_render_keeps_headings_education_and_skills(self):
        p = profile()
        p.skills = {"languages": ["Python"]}
        full = _render_body(p, [], {})
        body = _render_body(p, [], {}, max_bullets=0)
        for org in ("Org A", "Org B", "Example University"):
            self.assertIn(org, body)
        self.assertIn("e bullet 1", body)
        self.assertNotIn("a bullet 2", body)
        self.assertEqual([l for l in full.splitlines() if "Python" in l], [l for l in body.splitlines() if "Python" in l])
        self.assertEqual([l for l in full.splitlines() if "section" in l], [l for l in body.splitlines() if "section" in l])


class FitTests(unittest.TestCase):
    def run_fit(self, fits_at):
        """fits_at(keep) -> pages; drives fit_to_page with a fake compile."""
        p = profile()
        with tempfile.TemporaryDirectory() as d:
            folder = Path(d)
            (folder / "packet.json").write_text("{}")
            settings = Settings(root=folder, resume=ResumeSettings(latex=True, page_limit=1))
            seen = []

            def fake_write(s, f, prof, rw, faith, max_bullets=None):
                seen.append(max_bullets)

            def fake_compile(s, f, **kw):
                n = seen[-1] if seen else None
                return latex.CompileResult(True, "ok", "pdflatex", None, 2 if n is None else fits_at(n), [])

            with mock.patch.object(latex, "compile_resume", fake_compile), \
                 mock.patch.object(latex, "write_resume_tex", fake_write), \
                 mock.patch.object(latex, "from_dict", lambda cls, d: mock.Mock(bullets=mock.Mock(rewrites=[]))), \
                 mock.patch.object(latex, "recheck_rewrites", lambda rw, prof: {}):
                res = latex.fit_to_page(settings, folder, p)
            return res, seen

    def test_stops_at_first_fit(self):
        res, seen = self.run_fit(lambda n: 1 if n <= 8 else 2)
        self.assertEqual(seen[-1], 8)
        self.assertIn("trimmed to 8 of 11 bullets", res.warnings[-1])

    def test_never_goes_below_one_per_entry_and_says_so(self):
        res, seen = self.run_fit(lambda n: 2)
        self.assertEqual(min(seen), 3)
        self.assertTrue(res.ok)
        self.assertIn("does not fit 1 page with one bullet per entry", res.warnings[-1])


if __name__ == "__main__":
    unittest.main()
