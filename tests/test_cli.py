"""Offline end-to-end test of the CLI with the fake model provider.

Builds a throwaway project folder (copied config), inserts jobs directly (the
fetch step needs the network and is covered by fixture tests elsewhere), then
drives the real commands: score -> sync -> shortlist via the workbook -> packet
-> applied -> status -> digest.
"""

from __future__ import annotations

import contextlib
import io
import os
import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from job_applier import cli
from job_applier.db import Database
from job_applier.llm import factory
from job_applier.models import AppStatus, AtsType, Company, Job, Stage
from job_applier.packet import latex
from job_applier.sheets.xlsx import read_xlsx, write_xlsx

ROOT = Path(__file__).resolve().parents[1]


class CliEndToEnd(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name)
        shutil.copytree(ROOT / "config", self.home / "config")
        # tests must not depend on the owner's real writing preferences
        (self.home / "config" / "writing_guidance.md").write_text("<!-- empty template -->\n")
        # This test is explicitly offline: force the fake model provider.
        settings_path = self.home / "config" / "settings.toml"
        text = settings_path.read_text()
        for old in ('provider = "openai_compat"', 'provider = "gemini"'):
            text = text.replace(old, 'provider = "fake"', 1)
        text = text.replace("allow_cloud_providers = true", "allow_cloud_providers = false", 1)
        # The shipped template ships two placeholder guide links; your real ones must not leak in.
        text = re.sub(r"urls = \[.*?\]", 'urls = ["https://PLACEHOLDER/a", "https://PLACEHOLDER/b"]', text, count=1, flags=re.S)
        settings_path.write_text(text)
        (self.home / "config" / "profile.toml").unlink(missing_ok=True)
        self.env = mock.patch.dict(os.environ, {"JOB_APPLIER_HOME": str(self.home)})
        self.env.start()
        factory.reset_shared_state()
        # Never run a real LaTeX engine from these tests: pretend pdflatex exists and fake its output.
        self.engine_calls: list[list[str]] = []
        real_run = subprocess.run

        def fake_run(cmd, **kwargs):
            if not (isinstance(cmd, list) and cmd and cmd[0] == "/fake/bin/pdflatex"):
                return real_run(cmd, **kwargs)
            self.engine_calls.append(cmd)
            cwd = Path(kwargs["cwd"])
            (cwd / "resume.pdf").write_bytes(b"%PDF-1.4 fake resume")
            (cwd / "resume.log").write_text("Output written on resume.pdf (1 page, 100 bytes).\n")
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

        self.which = mock.patch("job_applier.packet.latex.shutil.which",
                                side_effect=lambda n: "/fake/bin/pdflatex" if n == "pdflatex" else None)
        self.runner = mock.patch("job_applier.packet.latex.subprocess.run", side_effect=fake_run)
        self.which_mock = self.which.start()
        self.runner.start()
        self.addCleanup(self.which.stop)
        self.addCleanup(self.runner.stop)
        self.run_cli("init")
        db = Database(self.home / "data" / "jobs.db")
        db.upsert_company(Company("acme", "Acme", ats_type=AtsType.GREENHOUSE, ats_config={"token": "acme"},
                                  why_interested="their developer platform"))
        self.jobs = [
            Job(Job.make_id("acme", "greenhouse", str(n)), "acme", "greenhouse", str(n), title,
                location="Toronto, ON", description_text="Build APIs in Python and C#.")
            for n, title in ((1, "Software Engineer"), (2, "Backend Developer"))
        ]
        db.upsert_seen_jobs(self.jobs)
        for j in self.jobs:
            db.set_stage(j.job_id, Stage.PASSED_FILTER)
        db.close()

    def tearDown(self):
        self.env.stop()
        factory.reset_shared_state()
        self.tmp.cleanup()

    def run_cli(self, *argv: str) -> str:
        out = io.StringIO()
        with contextlib.redirect_stdout(out), self.assertNoLogs("job_applier", level="ERROR"):
            code = cli.main(list(argv))
        self.assertEqual(code, 0, out.getvalue())
        return out.getvalue()

    def db(self) -> Database:
        return Database(self.home / "data" / "jobs.db")

    def shortlist(self, job: Job) -> str:
        """Score, then act like the user: type "shortlist" in the Jobs tab. Returns the short job ref."""
        self.assertIn("Scored 2 jobs", self.run_cli("score"))
        self.run_cli("sync")
        workbook = self.home / "data" / "workbook.xlsx"
        # The user types "shortlist" in the decision column of the Jobs tab.
        sheets = read_xlsx(workbook)
        rows = [[c.value for c in r] for r in sheets["Jobs"]]
        header = rows[0]
        target = next(r for r in rows[1:] if r[header.index("job_id")] == job.job_id)
        target[header.index("decision")] = "shortlist"
        write_xlsx(workbook, {name: ([[c.value for c in r] for r in sheet] if name != "Jobs" else rows)
                              for name, sheet in sheets.items()})
        self.assertIn("1 shortlisted", self.run_cli("sync"))
        return cli.job_ref(job.job_id)

    def test_full_flow(self):
        ref = self.shortlist(self.jobs[0])
        out = self.run_cli("packet", ref)  # short ref accepted
        packet = Path(out.split("Packet written: ")[1].splitlines()[0])
        self.assertTrue(packet.is_file())
        self.assertIn("PLACEHOLDER OUTPUT", packet.read_text())  # fake provider is labelled
        self.assertTrue((packet.parent / "resume.html").is_file())

        self.run_cli("applied", ref)
        self.run_cli("status", ref, "interview", "--next-action", "Prep", "--next-date", "2026-12-10")
        db = self.db()
        self.assertEqual(db.get_application(self.jobs[0].job_id).status, AppStatus.INTERVIEW)
        self.assertEqual(db.get_job(self.jobs[0].job_id).stage, Stage.APPLIED)
        db.close()

        self.assertIn("Digest written", self.run_cli("digest"))
        self.assertIn(ref, self.run_cli("list", "--all"))

    # ---- LaTeX resume ---------------------------------------------------------

    def packet_folder(self, ref: str) -> Path:
        out = self.run_cli("packet", ref)
        return Path(out.split("Packet written: ")[1].splitlines()[0]).parent

    def test_packet_writes_and_compiles_latex_resume(self):
        ref = self.shortlist(self.jobs[0])
        out = self.run_cli("packet", ref)
        folder = Path(out.split("Packet written: ")[1].splitlines()[0]).parent
        self.assertTrue((folder / "resume.tex").is_file())
        self.assertTrue((folder / "resume.pdf").is_file())
        self.assertIn("OK: built resume.pdf with pdflatex", out)
        self.assertEqual(len(self.engine_calls), 1)
        self.assertIn("-no-shell-escape", self.engine_calls[0])
        checklist = (folder / "packet.md").read_text()
        self.assertIn("resume.pdf (built from resume.tex)", checklist)
        self.assertNotIn("Print, Save as PDF", checklist)

    def test_packet_without_engine_still_writes_tex(self):
        self.which_mock.side_effect = lambda n: None
        ref = self.shortlist(self.jobs[0])
        out = self.run_cli("packet", ref)
        folder = Path(out.split("Packet written: ")[1].splitlines()[0]).parent
        self.assertTrue((folder / "resume.tex").is_file())
        self.assertFalse((folder / "resume.pdf").exists())
        self.assertIn("NOT BUILT", out)
        self.assertIn("No LaTeX engine found", out)

    def test_latex_disabled_writes_no_tex(self):
        settings = self.home / "config" / "settings.toml"
        settings.write_text(settings.read_text().replace("latex = true", "latex = false", 1))
        ref = self.shortlist(self.jobs[0])
        folder = self.packet_folder(ref)
        self.assertTrue((folder / "resume.html").is_file())
        self.assertFalse((folder / "resume.tex").exists())
        self.assertEqual(self.engine_calls, [])
        self.assertIn("Print, Save as PDF", (folder / "packet.md").read_text())

    def test_resume_command_regenerates_and_keeps_hand_edits(self):
        ref = self.shortlist(self.jobs[0])
        folder = self.packet_folder(ref)
        tex = folder / "resume.tex"
        tex.write_text(tex.read_text() + "% my manual tweak\n")
        out = self.run_cli("resume", ref, "--regenerate")
        self.assertIn("Regenerated", out)
        self.assertIn("Upload this file:", out)
        self.assertIn("my manual tweak", (folder / "resume.prev.tex").read_text())
        self.assertNotIn("my manual tweak", tex.read_text())
        # Without --regenerate the hand-edited file is compiled as it is.
        tex.write_text(tex.read_text() + "% second tweak\n")
        self.run_cli("resume", ref)
        self.assertIn("second tweak", tex.read_text())

    def test_resume_command_fails_cleanly_without_engine(self):
        ref = self.shortlist(self.jobs[0])
        self.packet_folder(ref)
        self.which_mock.side_effect = lambda n: None
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(cli.main(["resume", ref]), 1)
        self.assertIn("NOT BUILT", out.getvalue())

    def test_resume_requires_a_packet(self):
        with self.assertLogs("job_applier", level="ERROR") as logs:
            self.assertEqual(cli.main(["resume", cli.job_ref(self.jobs[0].job_id)]), 1)
        self.assertIn("no packet", "\n".join(logs.output))

    def test_latex_check(self):
        out = self.run_cli("latex-check")
        self.assertIn("OK: built resume.pdf with pdflatex", out)
        probe = (self.home / "data" / "latex-check" / "resume.tex").read_text()
        self.assertIn(r"\textbackslash{}input\{/etc/passwd\}", probe)

    def test_latex_check_without_engine(self):
        self.which_mock.side_effect = lambda n: None
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(cli.main(["latex-check"]), 1)
        self.assertIn("no LaTeX engine found", out.getvalue())

    def test_latex_check_rejects_a_broken_template(self):
        (self.home / "config" / "resume_template.tex").write_text("\\documentclass{article}\n")
        with self.assertLogs("job_applier", level="ERROR") as logs:
            self.assertEqual(cli.main(["latex-check"]), 1)
        self.assertIn("JA_BODY", "\n".join(logs.output))

    def test_applied_records_which_pdf_was_submitted(self):
        ref = self.shortlist(self.jobs[0])
        folder = self.packet_folder(ref)
        self.run_cli("applied", ref)
        db = self.db()
        version = db.get_application(self.jobs[0].job_id).resume_version
        db.close()
        self.assertTrue(version.startswith(str(folder / "resume.pdf")), version)
        self.assertRegex(version, r"\(sha256 [0-9a-f]{8}\)$")

    def test_applied_resume_flag_overrides_the_default(self):
        ref = self.shortlist(self.jobs[0])
        self.packet_folder(ref)
        self.run_cli("applied", ref, "--resume", "custom-v2.pdf")
        db = self.db()
        self.assertEqual(db.get_application(self.jobs[0].job_id).resume_version, "custom-v2.pdf")
        db.close()

    def test_resume_upload_path_prefers_pdf_then_html(self):
        folder = self.home / "somepacket"
        folder.mkdir()
        self.assertEqual(cli.resume_upload_path(folder), "")
        self.assertEqual(cli.resume_upload_path(None), "")
        (folder / "resume.html").write_text("x")
        self.assertEqual(cli.resume_upload_path(folder), str(folder / "resume.html"))
        (folder / "resume.pdf").write_bytes(b"x")
        self.assertEqual(cli.resume_upload_path(folder), str(folder / "resume.pdf"))

    # ---- writing guidance -----------------------------------------------------

    def test_guidance_fetch_skips_placeholder_links_without_network(self):
        out = self.run_cli("guidance", "fetch")
        self.assertEqual(out.count("SKIPPED"), 2)
        self.assertIn("placeholder", out)

    def test_guidance_show_previews_what_the_model_sees(self):
        self.assertIn("no guidance yet", self.run_cli("guidance"))
        (self.home / "config" / "writing_guidance.md").write_text("<!-- ignored -->\n- Plain words only.\n")
        out = self.run_cli("guidance", "show", "--feedback", "stress testing")
        self.assertIn("PRIORITY 1", out)
        self.assertIn("Plain words only.", out)
        self.assertIn("PRIORITY 2", out)
        self.assertIn("stress testing", out)
        self.assertNotIn("ignored", out)

    def test_packet_feedback_is_recorded_in_the_packet(self):
        ref = self.shortlist(self.jobs[0])
        out = self.run_cli("packet", ref, "--feedback", "shorter bullets")
        folder = Path(out.split("Packet written: ")[1].splitlines()[0]).parent
        self.assertIn("style guidance used: feedback for this run", (folder / "packet.md").read_text())

    def test_doctor_reports_guidance_status(self):
        out = self.run_cli("doctor")
        self.assertIn("Writing guidance: preferences file is empty", out)
        self.assertIn("2 still a placeholder", out)

    def test_packet_requires_shortlist(self):
        self.run_cli("score")
        out = io.StringIO()
        with contextlib.redirect_stdout(out), self.assertLogs("job_applier", level="ERROR") as logs:
            code = cli.main(["packet", self.jobs[1].job_id])
        self.assertEqual(code, 1)
        self.assertIn("shortlist", "\n".join(logs.output))

    def test_unknown_ref_is_a_clean_error(self):
        with self.assertLogs("job_applier", level="ERROR") as logs:
            self.assertEqual(cli.main(["show", "deadbeef"]), 1)
        self.assertIn("no job with id or ref", "\n".join(logs.output))

    def test_cloud_provider_blocked_by_default(self):
        with self.assertLogs("job_applier", level="ERROR") as logs:
            self.assertEqual(cli.main(["score", "--provider", "anthropic"]), 1)
        text = "\n".join(logs.output)
        # Either the SDK is missing or the privacy gate refuses; both stop before any call.
        self.assertTrue("allow_cloud_providers" in text or "pip install anthropic" in text, text)

    def test_doctor(self):
        out = self.run_cli("doctor")
        self.assertIn("FAKE", out)
        self.assertIn("Profile:", out)


if __name__ == "__main__":
    unittest.main()
