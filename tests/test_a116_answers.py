"""A116: a hand-off whose step is still incomplete after Continue parks again on the same page; the open questions are
exposed as structured fields; answers from the app are filled into the real page; remembering; resume skips complete
steps; the heartbeat; the minimized launch. Local fixture pages and a real headless Chromium, no network."""

from __future__ import annotations

import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from job_applier import browser_launch
from job_applier.apply import answer_bank as bank
from job_applier.apply import handoff as h
from job_applier.apply.fields import FillPlan
from job_applier.config import Settings
from job_applier.web import answers as ans

try:
    import playwright.sync_api  # noqa: F401
    from job_applier.apply import browser
    HAVE_PW = True
except ImportError:
    HAVE_PW = False

FIX = Path(__file__).parent / "fixtures"
URL = "https://acme.example.test/job"
T0 = datetime(2026, 1, 5, 12, 0, tzinfo=timezone.utc)


class _Clock:
    def __init__(self):
        self.t = T0

    def now(self):
        return self.t

    def sleep(self, s):
        self.t += timedelta(seconds=s)


class _Proc:
    def terminate(self):
        pass

    def wait(self, timeout=None):
        return 0

    def kill(self):
        pass


class _Ctx:
    def __init__(self, real, name, holder):
        self._real, self.closed = real, False
        holder.append(self)
        real.route("**/*", lambda route: route.fulfill(status=200, content_type="text/html", body=(FIX / name).read_text()))

    def close(self):
        self.closed = True
        self._real.close()

    def __getattr__(self, n):
        return getattr(self._real, n)


class _FakePW:
    def __init__(self, name, holder):
        self._name, self._holder = name, holder

    def __enter__(self):
        self._cm = browser._real_sync_playwright()()
        pw = self._cm.__enter__()
        name, holder = self._name, self._holder
        return SimpleNamespace(chromium=SimpleNamespace(
            launch_persistent_context=lambda *a, **k: _Ctx(pw.chromium.launch_persistent_context(*a, **k), name, holder)))

    def __exit__(self, *e):
        return self._cm.__exit__(*e)


def _by_label(fields, text):
    return next(f for f in fields if text in f["label"])


@unittest.skipUnless(HAVE_PW, "playwright not installed")
class OwnerStepTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.ctxs: list = []
        self.clock = _Clock()
        browser._real_sync_playwright = browser._sync_playwright
        p = mock.patch.object(browser, "_sync_playwright", lambda: (lambda: _FakePW("a116_questions.html", self.ctxs)))
        p.start()
        self.addCleanup(p.stop)
        self.plans = 0

    def _run(self, owner, url=URL, skip_complete=False):
        """``owner(hand, n)`` is called once per wait (n = 1, 2...) and may set hand.answers and signal a resume."""
        waits: list = []
        state = {"last": None}

        def sleep(s):
            self.clock.sleep(s)
            hand = state["hand"]
            if hand.page is not None and hand.fields is not state["last"]:
                state["last"] = hand.fields
                waits.append({"fields": [dict(f) for f in hand.fields], "open": not self.ctxs[0].closed})
                owner(hand, len(waits))

        hand = h.Handoff(data_dir=self.root / "data", wait_minutes=5, company="Acme", job_id="acme:1", now=self.clock.now,
                         sleep=sleep, runner=lambda *a, **k: _Proc())
        state["hand"] = hand

        def make_plan(snap):
            self.plans += 1
            return FillPlan(job_id="x", page_url=snap.page_url)

        res = browser.run_application(url, self.root / "prof", make_plan, resume_pdf="", screenshot_path=self.root / "s.png",
                                      approve=lambda s: "skip", hold=lambda: None, headless=True, unattended=True,
                                      handoff=hand, skip_complete=skip_complete)
        return res, waits

    def test_parks_with_structured_fields_and_reparks_after_an_empty_continue(self):
        def owner(hand, n):
            if n == 1:  # Continue pressed with nothing answered: the same page must park again, not close
                h.signal_resume("acme:1", self.root / "data")
            else:
                byid = {f["label"]: f["id"] for f in hand.fields}
                sal = _by_label(hand.fields, "salary")
                hand.answers = {sal["id"]: sal["options"][0], _by_label(hand.fields, "background")["id"]: True}
                h.signal_resume("acme:1", self.root / "data")
                self.assertTrue(byid)
        res, waits = self._run(owner)
        self.assertEqual(res.status, "ready_to_review", res.summary.notes)
        self.assertGreaterEqual(len(waits), 2)
        self.assertTrue(all(w["open"] for w in waits), "the page was closed while it waited for the owner")
        w = waits[0]["fields"]
        self.assertEqual({f["kind"] for f in w}, {"select", "checkbox"})
        sal = _by_label(w, "salary")
        self.assertEqual(sal["options"], ["$60,000 - $70,000", "$70,000 - $80,000"])
        bg = _by_label(w, "background")
        self.assertTrue(bg["consent"])
        self.assertFalse(bg["remember"])  # a consent tick is not remembered by default
        self.assertTrue(sal["remember"])
        self.assertNotIn("selector", sal)

    def test_answers_are_filled_into_the_real_page_then_it_continues(self):
        def owner(hand, n):
            hand.answers = {_by_label(hand.fields, "salary")["id"]: "$70,000 - $80,000",
                            _by_label(hand.fields, "background")["id"]: True}
            h.signal_resume("acme:1", self.root / "data")
        res, waits = self._run(owner)
        self.assertEqual(res.status, "ready_to_review", res.summary.notes)
        self.assertEqual(len(waits), 1)  # filled by the same code, Next accepted, no second park
        self.assertTrue(self.ctxs[0].closed)

    def test_never_ends_while_a_handoff_is_possible(self):
        n_waits = []

        def owner(hand, n):
            n_waits.append(n)
            if n >= browser.MAX_ASSISTS + 3:  # more parks than MAX_ASSISTS: still waiting, never "held"
                hand.answers = {_by_label(hand.fields, "salary")["id"]: "$60,000 - $70,000",
                                _by_label(hand.fields, "background")["id"]: True}
            h.signal_resume("acme:1", self.root / "data")
        res, _ = self._run(owner)
        self.assertEqual(res.status, "ready_to_review", res.summary.notes)
        self.assertGreater(len(n_waits), browser.MAX_ASSISTS)

    def test_resume_skips_complete_steps_without_refilling(self):
        res, waits = self._run(lambda hand, n: None, url=URL + "?done=1", skip_complete=True)
        self.assertEqual(res.status, "ready_to_review", res.summary.notes)
        self.assertEqual(waits, [])
        self.assertEqual(self.plans, 1)  # only the last step was planned; the complete one was skipped
        self.assertTrue(any("already complete was skipped" in n for n in res.summary.notes))

    def test_without_skip_the_complete_step_is_planned_as_before(self):
        res, _ = self._run(lambda hand, n: None, url=URL + "?done=1", skip_complete=False)
        self.assertEqual(res.status, "ready_to_review", res.summary.notes)
        self.assertEqual(self.plans, 2)

    def test_step_log_saved_without_values(self):
        self._run(lambda hand, n: None, url=URL + "?done=1", skip_complete=True)
        doc = h.load_steps("acme:1", self.root / "data")
        self.assertTrue(doc["steps"])
        self.assertNotIn("60,000", str(doc))


class AnswerRulesTests(unittest.TestCase):
    FIELDS = [
        {"id": "q1", "label": "What is your target salary range?", "kind": "select", "options": ["A", "B"], "required": True,
         "consent": False, "remember": True, "searchable": False},
        {"id": "q2", "label": "Would you consent to a background check?", "kind": "checkbox", "options": [], "required": True,
         "consent": True, "remember": False, "searchable": False},
        {"id": "q3", "label": "Preferred name", "kind": "text", "options": [], "required": False, "consent": False,
         "remember": True, "searchable": False},
        {"id": "q4", "label": "Open to relocation?", "kind": "radio", "options": ["Yes", "No"], "required": True,
         "consent": False, "remember": True, "searchable": False},
    ]

    def test_validate_checks_options_and_ids(self):
        ok, keep, err = ans.validate(self.FIELDS, {"answers": {"q1": "A", "q2": True, "q3": " Sam "}, "remember": {"q1": True, "q9": True}})
        self.assertEqual((err, ok, keep), ("", {"q1": "A", "q2": True, "q3": "Sam"}, {"q1"}))
        self.assertTrue(ans.validate(self.FIELDS, {"answers": {"q1": "C"}})[2])  # not one of the page's own options
        self.assertTrue(ans.validate(self.FIELDS, {"answers": {"q9": "x"}})[2])
        self.assertTrue(ans.validate(self.FIELDS, {"answers": {}})[2])
        self.assertTrue(ans.validate(self.FIELDS, {"answers": {"q4": "Maybe"}})[2])

    def test_remember_on_and_off(self):
        with tempfile.TemporaryDirectory() as d:
            s = Settings(root=Path(d))
            path = s.path(s.paths.answer_bank)
            answers = {"q1": "A", "q2": True, "q3": "Sam"}
            n = ans.remember(s, "Acme Inc", "acme:1", self.FIELDS, answers, {"q1", "q3"})
            rows = bank.load_bank(path)
            self.assertEqual(n, len(rows))
            pats = {r.question_pattern: r for r in rows}
            self.assertEqual(pats["What is your target salary range?"].answer, "A")
            self.assertEqual(pats["What is your target salary range?"].scope, "acme inc")  # dropdown: this company only
            self.assertEqual(pats["Preferred name"].scope, "")
            self.assertIn("salary range", pats)  # the profile-level salary preference, in the answer bank
            self.assertNotIn("Would you consent to a background check?", pats)  # consent: off
            before = len(rows)
            self.assertEqual(ans.remember(s, "Acme Inc", "acme:1", self.FIELDS, answers, set()), 0)  # remember off
            self.assertEqual(len(bank.load_bank(path)), before)

    def test_public_fields_have_no_selectors(self):
        f = dict(self.FIELDS[0], selector="#x", ftype="combobox")
        self.assertNotIn("selector", ans.public_fields([f])[0])
        self.assertNotIn("ftype", ans.public_fields([f])[0])

    def test_progress_line(self):
        p = ans.progress({"steps": [{"name": "My Information", "state": "done"}, {"name": "Questions", "state": "current"},
                                    {"name": "Review", "state": "todo"}]})
        self.assertEqual(p["line"], "Step 2 of 3: Questions. 1 done.")
        self.assertEqual(ans.progress({}), {})


class HeartbeatTests(unittest.TestCase):
    def test_heartbeat_extends_expiry_and_wait_honours_it(self):
        with tempfile.TemporaryDirectory() as d:
            clock = _Clock()
            calls = []

            def sleep(s):
                clock.sleep(s)
                calls.append(1)
                if len(calls) == 1:  # the owner is on the page: push the expiry out by 5 minutes from now
                    self.assertTrue(h.heartbeat("j", d, minutes=5, now=clock.now()))
                if len(calls) == 400:
                    h.signal_resume("j", d)
            hand = h.Handoff(data_dir=Path(d), wait_minutes=1, job_id="j", now=clock.now, sleep=sleep, poll=1.0,
                             runner=lambda *a, **k: _Proc())
            got = hand.wait("needs_input", lambda: False)
            self.assertEqual(got, "expired")
            self.assertGreater(len(calls), 200)  # it ran well past the original minute

    def test_heartbeat_without_a_wait_and_cap(self):
        with tempfile.TemporaryDirectory() as d:
            self.assertFalse(h.heartbeat("none", d))
            clock = _Clock()
            hand = h.Handoff(data_dir=Path(d), wait_minutes=1, job_id="j", now=clock.now, sleep=lambda s: (_ for _ in ()).throw(KeyboardInterrupt),
                             runner=lambda *a, **k: _Proc())
            with self.assertRaises(KeyboardInterrupt):
                hand.wait("login", lambda: False)
            self.assertFalse(h.heartbeat("j", d))  # the row ended


class MinimizedLaunchTests(unittest.TestCase):
    def test_minimized_args_and_headed(self):
        kw = browser_launch.launch_kwargs(offscreen=True)
        self.assertFalse(kw["headless"])
        for a in ("--disable-renderer-backgrounding", "--disable-backgrounding-occluded-windows",
                  "--disable-background-timer-throttling"):
            self.assertIn(a, kw["args"])
        self.assertFalse(any("window-position" in a for a in kw["args"]))  # macOS clamps off-screen windows back
        self.assertTrue(browser_launch.needs_minimize(kw))
        self.assertFalse(browser_launch.needs_minimize(browser_launch.launch_kwargs()))
        self.assertEqual(browser_launch.launch_kwargs(mode="minimized")["headless"], False)

    def test_hide_window_minimizes_through_cdp_and_returns_focus(self):
        sent = []

        class Cdp:
            def send(self, name, params=None):
                sent.append((name, params))
                return {"windowId": 7}

            def detach(self):
                pass
        ctx = SimpleNamespace(pages=[object()], new_cdp_session=lambda pg: Cdp(), on=lambda *a: None)
        with mock.patch.object(browser_launch, "restore_front") as rf:
            browser_launch.hide_window(ctx, "Finder")
        self.assertIn(("Browser.setWindowBounds", {"windowId": 7, "bounds": {"windowState": "minimized"}}), sent)
        rf.assert_called_with("Finder")


if __name__ == "__main__":
    unittest.main()
