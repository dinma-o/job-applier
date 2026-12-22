"""Tests for the LaTeX resume: escaping, template checks, rendering, compiling.

Compiling is tested with a fake runner, so these pass on a machine with no LaTeX.
``RealEngineTests`` runs only when an engine is installed (it is your laptop's
check that the default template really compiles).
"""

from __future__ import annotations

import dataclasses
import json
import os
import random
import re
import shutil
import subprocess
import tempfile
import time
import tomllib
import unittest
from pathlib import Path

from job_applier.config import ResumeSettings, Settings
from job_applier.models import Profile
from job_applier.packet import latex
from job_applier.packet.latex import LatexError, latex_escape
from job_applier.packet.models import BulletRewrite, BulletRewrites, CoverAndPoints, FaithfulnessResult, InterviewPrep, Packet
from job_applier.validation import from_dict, to_jsonable

ROOT = Path(__file__).resolve().parents[1]
TEMPLATE = (ROOT / "config" / "resume_template.tex").read_text(encoding="utf-8")
# a template written before the richer layout existed: only the required macros
LEGACY_TEMPLATE = r"""\documentclass{article}
\newcommand{\JAname}[1]{#1}\newcommand{\JAcontact}[1]{#1}\newcommand{\JAsep}{ | }\newcommand{\JAlink}[2]{#2}
\newcommand{\JAsection}[1]{#1}\newcommand{\JAsummary}[1]{#1}\newcommand{\JAskill}[2]{#1 #2}
\newcommand{\JArole}[3]{#1 #2 #3}\newenvironment{JAbullets}{\begin{itemize}}{\end{itemize}}\newcommand{\JAbullet}[1]{\item #1}
\begin{document}
%%JA_BODY%%
\end{document}
"""


def example_profile() -> Profile:
    with open(ROOT / "config" / "profile.example.toml", "rb") as f:
        return from_dict(Profile, tomllib.load(f))


def fake_runner(*, rc: int = 0, pages: int = 1, log_extra: str = "", write_pdf: bool = True):
    """Stands in for subprocess.run; records calls and writes the files a real engine would."""
    calls: list[tuple[list[str], dict]] = []

    def run(cmd, **kwargs):
        calls.append((cmd, kwargs))
        cwd = Path(kwargs["cwd"])
        if write_pdf and rc == 0:
            (cwd / "resume.pdf").write_bytes(b"%PDF-1.4 fake")
        plural = "s" if pages != 1 else ""
        (cwd / "resume.log").write_text(f"Output written on resume.pdf ({pages} page{plural}, 100 bytes).\n{log_extra}")
        (cwd / "resume.aux").write_text("aux")
        return subprocess.CompletedProcess(cmd, rc, stdout="", stderr="")

    run.calls = calls  # type: ignore[attr-defined]
    return run


def which_only(*names: str):
    return lambda name: f"/fake/bin/{name}" if name in names else None


class EscapeTests(unittest.TestCase):
    def test_specials(self):
        self.assertEqual(latex_escape(r"a\b{c}$&#_%~^<>|"),
                         r"a\textbackslash{}b\{c\}\$\&\#\_\%$\sim$\textasciicircum{}"
                         r"\textless{}\textgreater{}\textbar{}")

    def test_injection_attempts_become_literal_text(self):
        for hostile in (r"\input{/etc/passwd}", r"\immediate\write18{touch /tmp/x}", r"\openout3=x",
                        r"}\end{JAbullets}\begin{document}", "^^5cinput{/etc/passwd}", "%\n\\end{document}"):
            out = latex_escape(hostile)
            # Every backslash is now part of an escape sequence, so no TeX command can start.
            self.assertNotRegex(out, r"\\(?!textbackslash\{\}|[{}$&#_%]|textasciitilde\{\}|textasciicircum\{\}"
                                     r"|textless\{\}|textgreater\{\}|textbar\{\})", hostile)
            self.assertNotIn("^^", out)

    def test_whitespace_and_controls(self):
        self.assertEqual(latex_escape("a\n\nb\tc\r\nd\u00a0e  f"), "a b c d e f")
        self.assertEqual(latex_escape("zero\u200bwidth\u202ebidi\x00nul"), "zerowidthbidinul")
        self.assertEqual(latex_escape("rocket \U0001f680 launch"), "rocket launch")

    def test_unicode_mapping_and_accents(self):
        self.assertEqual(latex_escape("caf\u00e9 \u2014 \u201cq\u201d \u2013 5\u00d7"),
                         r"café --- ``q'' -- 5$\times$")
        self.assertEqual(latex_escape("a\u2026"), r"a\ldots{}")

    def test_fuzz_leaves_no_raw_special_characters(self):
        """After removing the known safe sequences, no TeX-special character may remain."""
        tokens = sorted(set(latex._REPLACEMENTS.values()), key=len, reverse=True)
        pool = list(r"\{}$&#_%~^<>|") + list("ab 1\n\t\u00e9\u2014\u2026\u200b") + ["\U0001f680", "^^5c", r"\input"]
        rng = random.Random(1234)
        for _ in range(500):
            text = "".join(rng.choice(pool) for _ in range(rng.randint(0, 40)))
            rest = latex_escape(text)
            for t in tokens:
                rest = rest.replace(t, "")
            self.assertIsNone(re.search(r"[\\{}$&#_%~^<>|]", rest), (text, latex_escape(text)))

    def test_no_raw_newlines_in_any_output(self):
        self.assertNotIn("\n", latex_escape("line1\nline2\r\n\r\nline3"))


class TemplateTests(unittest.TestCase):
    def test_default_template_is_valid(self):
        latex.check_template(TEMPLATE)

    def test_marker_must_appear_exactly_once_on_its_own_line(self):
        with self.assertRaisesRegex(LatexError, "found 0"):
            latex.check_template(TEMPLATE.replace("\n%%JA_BODY%%\n", "\n"))
        with self.assertRaisesRegex(LatexError, "found 2"):
            latex.check_template(TEMPLATE.replace("%%JA_BODY%%\n\\end", "%%JA_BODY%%\n%%JA_BODY%%\n\\end"))

    def test_missing_macro_is_named(self):
        broken = TEMPLATE.replace(r"\newcommand{\JArole}[3]", r"\newcommand{\Other}[3]")
        with self.assertRaisesRegex(LatexError, r"\\JArole"):
            latex.check_template(broken)

    def test_macro_defined_only_in_a_comment_does_not_count(self):
        broken = TEMPLATE.replace(r"\newcommand{\JAskill}[2]", r"% \newcommand{\JAskill}[2]")
        with self.assertRaisesRegex(LatexError, r"\\JAskill"):
            latex.check_template(broken)

    def test_prefix_names_are_not_confused(self):
        # \JAbullet must be defined on its own; defining only \JAbullets (env) is not enough.
        broken = TEMPLATE.replace(r"\newcommand{\JAbullet}[1]", r"\newcommand{\JAbulletX}[1]")
        with self.assertRaisesRegex(LatexError, r"\\JAbullet\b"):
            latex.check_template(broken)

    def test_missing_environment(self):
        broken = TEMPLATE.replace(r"\newenvironment{JAbullets}", r"\newenvironment{Other}")
        with self.assertRaisesRegex(LatexError, "JAbullets"):
            latex.check_template(broken)

    def test_missing_file(self):
        with self.assertRaisesRegex(LatexError, "not found"):
            latex.load_template(Path("/no/such/template.tex"))


class RenderTests(unittest.TestCase):
    @staticmethod
    def body(tex: str) -> str:
        """The generated part only (the template's header comments mention macro names)."""
        return tex.split(r"\begin{document}", 1)[1]

    def render(self, profile=None, rewrites=None, faithfulness=None) -> str:
        return latex.render_resume_latex(profile or example_profile(), rewrites or [], faithfulness or {},
                                         template=TEMPLATE)

    def test_marker_replaced_and_structure(self):
        tex = self.render()
        self.assertEqual(self.body(tex).count(latex.BODY_MARKER), 0)  # the marker line itself is replaced
        self.assertIn(r"\JAname{Alex Rivera}", tex)
        self.assertLess(tex.index("Experience"), tex.index("Education"))  # education last
        self.assertEqual(tex.count(r"\begin{JAbullets}"), tex.count(r"\end{JAbullets}"))
        self.assertIn(r"\JAjob{Software Developer Co-op}{}{May 2026 -- Dec. 2026}{Northwind Telematics}{Toronto, ON}", tex)

    def test_only_passing_rewrites_are_used(self):
        good = BulletRewrite("northwind-1", "Built rate limiting for a C# service at 40k requests per minute.", "")
        bad = BulletRewrite("northwind-2", "Built Kubernetes dashboards for 900 databases.", "")
        tex = self.render(rewrites=[good, bad], faithfulness={
            "northwind-1": FaithfulnessResult(True, []),
            "northwind-2": FaithfulnessResult(False, ["number 900 not in source bullet"]),
        })
        self.assertIn("Built rate limiting for a C\\# service", tex)
        self.assertNotIn("Kubernetes", tex)
        self.assertIn("Wrote BigQuery dashboards tracking API error rates", tex)  # original kept

    def test_hostile_profile_text_never_reaches_tex_raw(self):
        p = example_profile()
        p = dataclasses.replace(p, name=r"Eve \input{/etc/passwd}", summary="}\\end{document}%",
                                links={"site": "javascript:alert(1)", "me": "https://x.test/a_b?c=1&d=2"})
        tex = self.render(profile=p)
        self.assertNotIn(r"\input{/etc/passwd}", tex)
        self.assertEqual(tex.count(r"\end{document}"), 1)  # only the template's own
        self.assertNotIn(r"\JAlink{javascript", tex)
        self.assertNotIn(r"\JAlink{https://x.test/a_b", tex)  # unsafe URL is text, not \href

    def test_links(self):
        tex = self.render()
        self.assertIn(r"\JAlink{https://github.com/example}{\JAicon{github}\JAul{example}}", tex)
        self.assertIn(r"\JAlink{https://www.linkedin.com/in/example}{\JAicon{linkedin}\JAul{example}}", tex)
        self.assertIn(r"\JAlink{mailto:alex.rivera@example.com}", tex)

    def test_rich_layout_sections_icons_tech_and_expected_date(self):
        p = example_profile()
        exps = [dataclasses.replace(e, tech=["C#", "SQL"]) if e.kind == "work" else e for e in p.experiences]
        exps.append(latex.Experience(id="proj", kind="project", title="Poker", org="Team", tech=["Rust"],
                                     url="https://github.com/example/poker"))
        tex = self.render(profile=dataclasses.replace(p, experiences=exps))
        self.assertIn(r"\JAlocation{Toronto, ON, Canada}", tex)
        self.assertIn(r"\JAsection{Technical Skills}", tex)
        self.assertIn(r"\JAskill{Languages}", tex)  # category is capitalised
        self.assertIn(r"\JAjob{Software Developer Co-op}{C\#, SQL}", tex)
        self.assertIn(r"\JAsection{Projects}", tex)
        self.assertIn(r"\JAproject{\JAlink{https://github.com/example/poker}{\textbf{Poker}}}{Rust}", tex)
        self.assertLess(tex.index(r"\JAsection{Experience}"), tex.index(r"\JAsection{Projects}"))
        self.assertLess(tex.index(r"\JAsection{Projects}"), tex.index(r"\JAsection{Education}"))
        self.assertRegex(tex, r"\\JAschool\{Example University\}\{BSc Computer Science \(Co-op\)\}\{(Expected Apr\. 2027|Sept\. 2023 -- Apr\. 2027|[^}]*Apr\. 2027)\}")

    def test_a_template_without_the_new_macros_keeps_the_old_layout(self):
        tex = latex.render_resume_latex(example_profile(), [], {}, template=LEGACY_TEMPLATE)
        self.assertIn(r"\JArole{Software Developer Co-op}{Northwind Telematics, Toronto, ON}{2026-05 - 2026-12}", tex)
        self.assertNotIn(r"\JAjob", self.body(tex))
        self.assertNotIn(r"\JAicon", self.body(tex))

    def test_date_labels(self):
        e = latex.Experience(id="e", kind="work", title="t", org="o", start="2025-09", end="2026-03")
        self.assertEqual(latex._latex_span(e, today=(2024, 1)), "Sept. 2025 -- Mar. 2026")
        e = dataclasses.replace(e, kind="education", start="2020-09", end="2024-05")
        self.assertEqual(latex._latex_span(e, today=(2024, 1)), "Expected May 2024")
        self.assertEqual(latex._latex_span(e, today=(2024, 6)), "Sept. 2020 -- May 2024")
        odd = dataclasses.replace(e, kind="work", start="Summer", end="")
        self.assertEqual(latex._latex_span(odd), "Summer")

    def test_unsafe_url_shown_as_plain_escaped_text(self):
        p = dataclasses.replace(example_profile(), links={"github": "https://x.test/a_b?c=1&d=2"})
        tex = self.render(profile=p)
        self.assertIn(r"c=1\&d=2", tex)  # escaped, never a raw link target
        self.assertNotIn(r"\JAlink{https://x.test", tex)

    def test_header_has_only_phone_email_linkedin_github_as_links(self):
        p = dataclasses.replace(example_profile(), phone="155-010-0100",
                                links={"portfolio": "https://example.com/me", "github": "https://github.com/example",
                                       "linkedin": "https://www.linkedin.com/in/example"})
        body = self.body(self.render(profile=p))
        self.assertNotIn("example.com/me", body)
        self.assertIn(r"\JAlink{tel:1550100100}", body)
        self.assertLess(body.index("linkedin.com"), body.index("github.com"))

    def test_empty_fields_do_not_break_structure(self):
        p = dataclasses.replace(example_profile(), summary="", skills={}, links={}, email="", phone="", location="")
        tex = self.render(profile=p)
        body = self.body(tex)
        self.assertNotIn(r"\JAcontact", body)
        self.assertNotIn("Summary", body)


class FilesTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        (self.root / "config").mkdir()
        shutil.copyfile(ROOT / "config" / "resume_template.tex", self.root / "config" / "resume_template.tex")
        self.settings = Settings(root=self.root, resume=ResumeSettings(latex=True))
        self.folder = self.root / "packet"
        self.folder.mkdir()
        self.profile = example_profile()

    def test_write_creates_and_is_idempotent(self):
        path = latex.write_resume_tex(self.settings, self.folder, self.profile, [], {})
        self.assertTrue(path.is_file())
        before = path.stat().st_mtime_ns
        latex.write_resume_tex(self.settings, self.folder, self.profile, [], {})
        self.assertEqual(path.stat().st_mtime_ns, before)
        self.assertFalse((self.folder / "resume.prev.tex").exists())

    def test_hand_edits_are_backed_up_not_lost(self):
        path = latex.write_resume_tex(self.settings, self.folder, self.profile, [], {})
        path.write_text(path.read_text() + "% my manual tweak\n")
        with self.assertLogs("job_applier.packet.latex", level="WARNING"):
            latex.write_resume_tex(self.settings, self.folder, dataclasses.replace(self.profile, name="Changed"), [], {})
        self.assertIn("my manual tweak", (self.folder / "resume.prev.tex").read_text())
        self.assertIn("Changed", path.read_text())

    def test_missing_template_raises_clear_error(self):
        (self.root / "config" / "resume_template.tex").unlink()
        with self.assertRaisesRegex(LatexError, "template not found"):
            latex.write_resume_tex(self.settings, self.folder, self.profile, [], {})

    def test_regenerate_rechecks_against_the_current_profile(self):
        rewrite = BulletRewrite("northwind-1", "Built rate limiting for a C# service at 40k requests per minute.", "")
        packet = Packet(
            job_id="j", bullets=BulletRewrites([rewrite]), cover=CoverAndPoints("", []),
            prep=InterviewPrep([], [], []), faithfulness={"northwind-1": FaithfulnessResult(True, [])},
            generated_at="now", model="fake:fake-1")
        (self.folder / "packet.json").write_text(json.dumps(to_jsonable(packet)))
        tex = latex.regenerate_tex(self.settings, self.folder, self.profile).read_text()
        self.assertIn("Built rate limiting for a C\\# service", tex)

        # The user edits the profile bullet so the stored rewrite is no longer supported.
        changed = dataclasses.replace(self.profile, experiences=[
            dataclasses.replace(e, bullets=[dataclasses.replace(b, text="Totally different work.", tags=[], metrics=[])
                                            if b.id == "northwind-1" else b for b in e.bullets])
            for e in self.profile.experiences])
        with self.assertLogs("job_applier.packet.latex", level="WARNING"):  # the old file is backed up
            tex = latex.regenerate_tex(self.settings, self.folder, changed).read_text()
        self.assertNotIn("Built rate limiting for a C\\# service", tex)
        self.assertIn("Totally different work.", tex)

    def test_regenerate_without_packet_json(self):
        with self.assertRaisesRegex(LatexError, "cannot read"):
            latex.regenerate_tex(self.settings, self.folder, self.profile)


class EngineTests(unittest.TestCase):
    def test_auto_prefers_first_installed_in_order(self):
        self.assertEqual(latex.find_engine("auto", which=which_only("tectonic", "xelatex")),
                         ("xelatex", "/fake/bin/xelatex"))
        self.assertEqual(latex.find_engine("auto", which=which_only("pdflatex", "xelatex"))[0], "pdflatex")

    def test_explicit_and_missing(self):
        self.assertEqual(latex.find_engine("tectonic", which=which_only("tectonic"))[0], "tectonic")
        self.assertIsNone(latex.find_engine("xelatex", which=which_only("pdflatex")))
        self.assertIsNone(latex.find_engine("auto", which=which_only()))

    def test_unknown_engine_name_is_rejected(self):
        with self.assertRaisesRegex(LatexError, "unknown"):
            latex.find_engine("rm -rf /", which=which_only("rm"))

    def test_commands_disable_shell_escape(self):
        cmd = latex.engine_command("pdflatex", "/x/pdflatex", "resume.tex")
        self.assertEqual(cmd[0], "/x/pdflatex")
        self.assertIn("-no-shell-escape", cmd)
        self.assertIn("-halt-on-error", cmd)
        self.assertEqual(cmd[-1], "resume.tex")
        self.assertIn("--untrusted", latex.engine_command("tectonic", "/x/tectonic", "resume.tex"))


class CompileTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.folder = Path(self.tmp.name)
        self.tex = self.folder / "resume.tex"
        self.tex.write_text("x")
        self.cfg = ResumeSettings(latex=True, engine="auto", page_limit=1, timeout=5)

    def compile(self, runner, which=None):
        return latex.compile_tex(self.tex, self.cfg, which=which or which_only("pdflatex"), runner=runner)

    def test_success(self):
        runner = fake_runner(pages=1)
        res = self.compile(runner)
        self.assertTrue(res.ok, res.message)
        self.assertEqual((res.engine, res.pages, res.warnings), ("pdflatex", 1, []))
        self.assertEqual(res.pdf_path, self.folder / "resume.pdf")
        cmd, kwargs = runner.calls[0]
        self.assertEqual(kwargs["cwd"], self.folder)
        self.assertIs(kwargs["stdin"], subprocess.DEVNULL)
        self.assertEqual(kwargs["timeout"], 5)
        self.assertNotIn("shell", kwargs)  # never a shell
        self.assertFalse((self.folder / "resume.aux").exists())  # aux cleaned
        self.assertTrue((self.folder / "resume.log").exists())  # log kept

    def test_page_limit_warning(self):
        res = self.compile(fake_runner(pages=2))
        self.assertTrue(res.ok)
        self.assertEqual(res.pages, 2)
        self.assertIn("2 pages", res.warnings[0])
        self.cfg = dataclasses.replace(self.cfg, page_limit=0)
        self.assertEqual(self.compile(fake_runner(pages=3)).warnings, [])

    def test_failure_reports_first_error_and_missing_package_hint(self):
        log = "This is pdfTeX\n! LaTeX Error: File `enumitem.sty' not found.\nmore\n"
        res = self.compile(fake_runner(rc=1, log_extra=log))
        self.assertFalse(res.ok)
        self.assertIn("File `enumitem.sty' not found", res.message)
        self.assertIn("tlmgr install enumitem", res.message)
        self.assertIn("resume.log", res.message)

    def test_unicode_error_suggests_xelatex(self):
        res = self.compile(fake_runner(rc=1, log_extra="! Package inputenc Error: Unicode character \u4e2d not set up.\n"))
        self.assertIn("xelatex", res.message)

    def test_stale_pdf_is_not_mistaken_for_success(self):
        pdf = self.folder / "resume.pdf"
        pdf.write_bytes(b"old")
        old = time.time() - 3600
        os.utime(pdf, (old, old))
        res = self.compile(fake_runner(rc=0, write_pdf=False))
        self.assertFalse(res.ok)

    def test_timeout_and_os_error(self):
        def boom_timeout(cmd, **kw):
            raise subprocess.TimeoutExpired(cmd, kw["timeout"])

        def boom_os(cmd, **kw):
            raise FileNotFoundError("gone")

        self.assertIn("timed out", self.compile(boom_timeout).message)
        self.assertIn("could not run", self.compile(boom_os).message)

    def test_no_engine(self):
        res = self.compile(fake_runner(), which=which_only())
        self.assertFalse(res.ok)
        self.assertEqual(res.message, latex.NO_ENGINE_HELP)

    def test_tectonic_has_no_page_count(self):
        runner = fake_runner(pages=1)
        self.cfg = dataclasses.replace(self.cfg, engine="tectonic")
        res = latex.compile_tex(self.tex, self.cfg, which=which_only("tectonic"), runner=runner)
        self.assertTrue(res.ok)
        self.assertIn("--untrusted", runner.calls[0][0])

    def test_compile_resume_guards(self):
        settings = Settings(root=self.folder, resume=self.cfg)
        self.tex.unlink()
        with self.assertRaisesRegex(LatexError, "not found"):
            latex.compile_resume(settings, self.folder)
        self.tex.write_text("x")
        settings.resume = dataclasses.replace(self.cfg, compile=False)
        res = latex.compile_resume(settings, self.folder)
        self.assertFalse(res.ok)
        self.assertIn("disabled", res.message)


class SelfTestTests(unittest.TestCase):
    def test_self_test_builds_probe_with_escaped_nasty_entry(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            (root / "config").mkdir()
            shutil.copyfile(ROOT / "config" / "resume_template.tex", root / "config" / "resume_template.tex")
            settings = Settings(root=root, resume=ResumeSettings(latex=True, page_limit=1))
            runner = fake_runner(pages=2)
            res = latex.self_test(settings, example_profile(), root / "out", which=which_only("xelatex"), runner=runner)
            self.assertTrue(res.ok, res.message)
            self.assertEqual(res.warnings, [])  # page limit is not applied to the probe
            tex = (root / "out" / "resume.tex").read_text()
            self.assertIn(r"\textbackslash{}input\{/etc/passwd\}", tex)
            self.assertNotIn(r"\input{/etc/passwd}", tex)
            self.assertIn("Alex Rivera", tex)  # the user's own profile is in the probe too


@unittest.skipUnless(any(shutil.which(e) for e in latex.ENGINES), "no LaTeX engine installed")
class RealEngineTests(unittest.TestCase):
    """Runs only where LaTeX is installed. Fails loudly if the default template does not compile."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        (self.root / "config").mkdir()
        shutil.copyfile(ROOT / "config" / "resume_template.tex", self.root / "config" / "resume_template.tex")
        self.settings = Settings(root=self.root, resume=ResumeSettings(latex=True, timeout=300))

    def test_default_template_compiles_with_the_probe_profile(self):
        res = latex.self_test(self.settings, example_profile(), self.root / "out")
        self.assertTrue(res.ok, res.message)
        self.assertTrue((self.root / "out" / "resume.pdf").stat().st_size > 1000)

    def test_example_resume_is_one_page(self):
        folder = self.root / "p"
        folder.mkdir()
        latex.write_resume_tex(self.settings, folder, example_profile(), [], {})
        res = latex.compile_resume(self.settings, folder)
        self.assertTrue(res.ok, res.message)
        if res.pages is not None:
            self.assertEqual(res.pages, 1)

    def test_shell_escape_attempt_in_profile_text_does_nothing(self):
        marker = self.root / "pwned.txt"
        evil = rf"\immediate\write18{{touch {marker}}}"
        profile = dataclasses.replace(example_profile(), summary=evil)
        folder = self.root / "p2"
        folder.mkdir()
        latex.write_resume_tex(self.settings, folder, profile, [], {})
        res = latex.compile_resume(self.settings, folder)
        self.assertTrue(res.ok, res.message)
        self.assertFalse(marker.exists())


if __name__ == "__main__":
    unittest.main()
