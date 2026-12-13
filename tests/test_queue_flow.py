"""Apply-queue flow: unattended never prompts, one failure never kills the batch, retry cap, review reuse.

No browser, no network, no LLM: run_application and aa.prepare are replaced by fakes."""

from __future__ import annotations

import builtins
import contextlib
import dataclasses
import io
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from job_applier import autoapply as aa
from job_applier import cli
from job_applier.apply.browser import BrowserResult, Summary
from job_applier.config import Settings
from job_applier.db import Database
from job_applier.models import Company, Job, Profile, QueueReason, QueueStatus, Stage, Tier


def _job(n: int) -> Job:
    return Job(job_id=f"acme:x:{n}", company_id="acme", source="x", source_job_id=str(n),
               title=f"Engineer {n}", url=f"https://example.invalid/{n}", apply_url=f"https://example.invalid/{n}",
               description_text="build things")


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.db = Database(":memory:")
        self.addCleanup(self.db.close)
        self.settings = Settings(root=self.tmp)
        self.db.upsert_company(Company(company_id="acme", name="Acme"))
        self.jobs = [_job(i) for i in (1, 2, 3)]
        self.db.upsert_seen_jobs(self.jobs)
        self.prepare_calls: list[str] = []

    def state(self, n: int):
        return dataclasses.replace(self.db.get_job(f"acme:x:{n}"), match_pct=0.9)

    def ctx(self, **args):
        a = SimpleNamespace(no_critique=True, headless=True, prepare_only=False, list=False, requeue=None,
                            regenerate=False, refs=[], min_match=None, limit=None, unattended=False)
        for k, v in args.items():
            setattr(a, k, v)
        return SimpleNamespace(db=self.db, settings=self.settings, args=a, profile=lambda: Profile(name="Test Person"),
                               criteria=lambda: None, llm=lambda task: None,
                               require_job=lambda ref: self.db.get_job(ref) or self._by_ref(ref))

    def _by_ref(self, ref):
        for s in self.db.list_jobs(open_only=False):
            if cli.job_ref(s.job.job_id) == ref:
                return s
        raise ValueError(ref)

    def fake_prepare(self, db, llm, state, *a, **k):
        self.prepare_calls.append(state.job.job_id)
        return aa.Prepared(self.tmp, str(self.tmp / "resume.pdf"))

    def run_quiet(self, fn, *a, **k):
        with contextlib.redirect_stdout(io.StringIO()) as out:
            r = fn(*a, **k)
        return r, out.getvalue()

    def patches(self, run_application):
        return (mock.patch.object(aa, "prepare", self.fake_prepare),
                mock.patch("job_applier.apply.browser.run_application", run_application),
                mock.patch.object(cli, "_drop_closed", lambda ctx, states: states))


def _result(status, reason="", notes=()):
    return BrowserResult(status, Summary(url="u", notes=list(notes)), reason=reason)


class UnattendedNeverPromptsTests(Base):
    def test_held_result_parks_as_stuck_without_input(self):
        ctx = self.ctx(unattended=True)
        seen = {}

        def run(*a, **k):
            seen.update(k)
            return _result("held", notes=["odd"])

        p1, p2, p3 = self.patches(run)
        with p1, p2, p3, mock.patch.object(builtins, "input", side_effect=AssertionError("prompted")):
            self.run_quiet(cli._apply_one, ctx, self.state(1), 1, 1, unattended=True, llm=None, apply_llm=None)
        row = self.db.get_queue("acme:x:1")
        self.assertEqual((row["status"], row["reason"]), (QueueStatus.NEEDS_HUMAN, QueueReason.STUCK))
        # the callbacks handed to the browser are inert: no input, and approve can never say submit
        self.assertEqual(seen["approve"](None), "skip")
        with mock.patch.object(builtins, "input", side_effect=AssertionError("prompted")):
            seen["hold"]()
            seen["assist"]("msg")

    def test_submit_unconfirmed_unattended_never_asks(self):
        p1, p2, p3 = self.patches(lambda *a, **k: _result("submit_unconfirmed"))
        with p1, p2, p3, mock.patch.object(builtins, "input", side_effect=AssertionError("prompted")):
            self.run_quiet(cli._apply_one, self.ctx(), self.state(1), 1, 1, unattended=True, llm=None, apply_llm=None)
        self.assertEqual(self.db.get_queue("acme:x:1")["reason"], QueueReason.STUCK)


class OneFailureTests(Base):
    def test_exception_in_second_job_does_not_stop_the_batch(self):
        def run(url, *a, **k):
            if url.endswith("/2"):
                raise RuntimeError("boom " + "x" * 1000)
            return _result("ready_to_review")

        p1, p2, p3 = self.patches(run)
        states = [self.state(i) for i in (1, 2, 3)]
        with p1, p2, p3, mock.patch.object(cli, "_print_queue_counts", lambda c: None):
            self.run_quiet(cli._apply_all, self.ctx(), states, unattended=True)
        q = {i: self.db.get_queue(f"acme:x:{i}") for i in (1, 2, 3)}
        self.assertEqual(q[1]["status"], QueueStatus.READY_TO_REVIEW)
        self.assertEqual(q[3]["status"], QueueStatus.READY_TO_REVIEW)
        self.assertEqual((q[2]["status"], q[2]["reason"]), (QueueStatus.FAILED, QueueReason.BROWSER_ERROR))
        self.assertTrue(q[2]["detail"].startswith("RuntimeError: boom"))
        self.assertLess(len(q[2]["detail"]), 260)

    def test_failed_result_uses_its_reason_and_continues(self):
        p1, p2, p3 = self.patches(lambda *a, **k: _result("failed", reason="site_error", notes=["could not open"]))
        with p1, p2, p3:
            self.run_quiet(cli._apply_one, self.ctx(), self.state(1), 1, 1, unattended=True, llm=None, apply_llm=None)
        row = self.db.get_queue("acme:x:1")
        self.assertEqual((row["status"], row["reason"], row["detail"]), ("failed", "site_error", "could not open"))

    def test_apply_all_guards_an_unexpected_error_in_apply_one(self):
        calls = []

        def one(ctx, state, *a, **k):
            calls.append(state.job.job_id)
            if state.job.job_id.endswith("1"):
                raise OSError("disk")

        states = [self.state(1), self.state(2)]
        with mock.patch.object(cli, "_apply_one", one), mock.patch.object(cli, "_drop_closed", lambda c, s: s):
            self.run_quiet(cli._apply_all, self.ctx(), states, unattended=False)
        self.assertEqual(len(calls), 2)
        self.assertEqual(self.db.get_queue("acme:x:1")["reason"], QueueReason.BROWSER_ERROR)

    def test_keyboard_interrupt_is_not_swallowed(self):
        p1, p2, p3 = self.patches(mock.Mock(side_effect=KeyboardInterrupt))
        with p1, p2, p3, self.assertRaises(KeyboardInterrupt):
            self.run_quiet(cli._apply_one, self.ctx(), self.state(1), 1, 1, unattended=True, llm=None, apply_llm=None)


class RetryCapTests(Base):
    def _select(self):
        states = [self.state(i) for i in (1, 2, 3)]
        ctx = self.ctx(unattended=True)
        with mock.patch.object(aa, "select_jobs", lambda *a, **k: states):
            return self.run_quiet(cli._select_for_apply, ctx)

    def test_failed_jobs_at_the_cap_are_skipped_and_counted(self):
        for _ in range(3):
            self.db.set_queue("acme:x:1", QueueStatus.FAILED, reason=QueueReason.BROWSER_ERROR)
        for _ in range(2):
            self.db.set_queue("acme:x:2", QueueStatus.FAILED, reason=QueueReason.BROWSER_ERROR)
        picked, out = self._select()
        self.assertEqual([s.job.job_id for s in picked], ["acme:x:2", "acme:x:3"])
        self.assertIn("1 failed job(s) skipped", out)

    def test_cap_is_configurable(self):
        self.settings.auto.max_attempts = 1
        self.db.set_queue("acme:x:2", QueueStatus.FAILED)
        picked, _ = self._select()
        self.assertEqual([s.job.job_id for s in picked], ["acme:x:1", "acme:x:3"])

    def test_requeue_resets_the_row(self):
        for _ in range(3):
            self.db.set_queue("acme:x:1", QueueStatus.FAILED)
        ref = cli.job_ref("acme:x:1")
        rc, _ = self.run_quiet(cli.cmd_review, self.ctx(requeue=[ref]))
        self.assertEqual(rc, 0)
        self.assertIsNone(self.db.get_queue("acme:x:1"))
        picked, _ = self._select()
        self.assertIn("acme:x:1", [s.job.job_id for s in picked])

    def test_reset_queue_unknown_job_is_harmless(self):
        self.db.reset_queue("nope")


class ReviewReuseTests(Base):
    def _packet(self, n=1, pdf=True):
        folder = self.tmp / f"packet{n}"
        folder.mkdir()
        (folder / "packet.json").write_text("{}")
        if pdf:
            (folder / "resume.pdf").write_bytes(b"%PDF")
        self.db.set_packet_path(f"acme:x:{n}", str(folder / "packet.json"))
        return folder

    def test_load_prepared_returns_existing_folder_without_llm(self):
        folder = self._packet()
        with mock.patch.object(aa, "generate_packet", side_effect=AssertionError("llm")):
            prep = aa.load_prepared(self.db, self.state(1), self.settings, Profile(name="Test Person"))
        self.assertEqual((prep.folder, prep.pdf), (folder, str(folder / "resume.pdf")))

    def test_load_prepared_uses_exported_names_when_present(self):
        self._packet()
        out = self.settings.path(self.settings.auto.resume_dir)
        out.mkdir(parents=True)
        named = out / "Test-Person_Acme_Engineer-1.pdf"
        named.write_bytes(b"%PDF")
        prep = aa.load_prepared(self.db, self.state(1), self.settings, Profile(name="Test Person"))
        self.assertEqual(prep.exported["pdf"], named)
        self.assertEqual(prep.pdf, str(named))

    def test_load_prepared_none_when_nothing_usable(self):
        self.assertIsNone(aa.load_prepared(self.db, self.state(1), self.settings))
        self._packet(2, pdf=False)
        self.assertIsNone(aa.load_prepared(self.db, self.state(2), self.settings))

    def _review(self, **args):
        self.db.set_queue("acme:x:1", QueueStatus.READY_TO_REVIEW)
        p1, p2, p3 = self.patches(lambda *a, **k: _result("ready_to_review"))
        with p1, p2, p3:
            _, out = self.run_quiet(cli.cmd_review, self.ctx(**args))

    def test_review_does_not_prepare_when_folder_exists(self):
        self._packet()
        self._review()
        self.assertEqual(self.prepare_calls, [])

    def test_review_prepares_when_nothing_exists(self):
        self._review()
        self.assertEqual(self.prepare_calls, ["acme:x:1"])

    def test_regenerate_flag_prepares_even_when_folder_exists(self):
        self._packet()
        self._review(regenerate=True)
        self.assertEqual(self.prepare_calls, ["acme:x:1"])

    def test_job_already_in_applications_is_marked_submitted_not_opened(self):
        from job_applier.tracker import mark_applied

        mark_applied(self.db, "acme:x:1", resume_version="", notes="")
        opened = []
        p1, p2, p3 = self.patches(lambda *a, **k: opened.append(1) or _result("ready_to_review"))
        with p1, p2, p3:
            self.run_quiet(cli._apply_one, self.ctx(), self.state(1), 1, 1, unattended=False, llm=None, apply_llm=None)
        self.assertEqual((opened, self.prepare_calls), ([], []))
        self.assertEqual(self.db.get_queue("acme:x:1")["status"], QueueStatus.SUBMITTED)


class HeldListedTests(Base):
    def test_review_includes_held_after_ready_and_list_shows_attempts(self):
        self.db.set_queue("acme:x:1", QueueStatus.HELD)
        self.db.set_queue("acme:x:2", QueueStatus.READY_TO_REVIEW)
        seen = []
        with mock.patch.object(cli, "_apply_all", lambda ctx, states, **k: seen.extend(s.job.job_id for s in states) or 0):
            self.run_quiet(cli.cmd_review, self.ctx())
        self.assertEqual(seen, ["acme:x:2", "acme:x:1"])
        self.db.set_queue("acme:x:1", QueueStatus.HELD)
        _, out = self.run_quiet(cli.cmd_review, self.ctx(list=True))
        self.assertIn("tries=2", out)


if __name__ == "__main__":
    unittest.main()
