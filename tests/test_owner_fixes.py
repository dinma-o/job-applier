"""Owner decisions A80-A91: ack identity with the value, fail-closed submit, guard on checkboxes and files, refresh and
re-check, device ageing, forced Maybe picks, enrich backoff, filter details, fetch order, stacked Review rows.
Fakes only: no browser, no network."""

from __future__ import annotations

import dataclasses
import io
import tempfile
import unittest
from contextlib import redirect_stdout
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from job_applier import cli
from job_applier.apply import session
from job_applier.apply.fields import FieldFill, FillPlan, FormField, FormSnapshot
from job_applier.config import WebSettings
from job_applier.db import Database
from job_applier.fetchers.browser import BrowserFallbackFetcher
from job_applier.models import AtsType, Company, Job, Stage
from job_applier.pipeline import ingest, tailor_queue
from job_applier.pipeline.filter import is_level_ii
from job_applier.web import auth, board, guard, review, views

from .test_accuracy import CRIT, NOW, crit, job, stage_of
from .test_web_review import ReviewBase
from .webtest_util import FakeParked, wait_for

ROOT = Path(__file__).resolve().parents[1]


# ------------------------------------------------------------------------------------- 1 + 2: ack identity


class AckIdentity(unittest.TestCase):
    def test_the_value_is_part_of_the_id(self):
        a = FieldFill("#h", "text", "Hybrid days", "3", "llm", needs_review=True)
        b = dataclasses.replace(a, value="5")
        self.assertNotEqual(review.field_id(a), review.field_id(b))
        self.assertEqual(review.field_id(a), review.field_id(dataclasses.replace(a)))

    def test_a_tick_for_the_old_value_does_not_cover_the_new_one(self):
        with tempfile.TemporaryDirectory() as t:
            settings = SimpleNamespace(data_dir=Path(t))
            f = FieldFill("#h", "text", "Hybrid days", "3", "llm", needs_review=True)
            old = review.ack_items(FillPlan("j", fills=[f]))[0]["id"]
            plan = FillPlan("j", fills=[dataclasses.replace(f, value="5")])
            with mock.patch.object(session, "load_plan", return_value=plan):
                self.assertEqual(review.unacknowledged(settings, "j", [old]), ["Hybrid days"])

    def test_plan_hash_changes_with_any_answer_or_manual_row(self):
        p = FillPlan("j", fills=[FieldFill("#a", "text", "A", "1", "profile")], manual=[FieldFill("#g", "text", "GPA", "", "manual")])
        q = FillPlan("j", fills=[FieldFill("#a", "text", "A", "2", "profile")], manual=p.manual)
        r = FillPlan("j", fills=p.fills, manual=[])
        self.assertEqual(review.plan_hash(p), review.plan_hash(FillPlan("j", fills=p.fills, manual=p.manual)))
        self.assertNotEqual(review.plan_hash(p), review.plan_hash(q))
        self.assertNotEqual(review.plan_hash(p), review.plan_hash(r))


class FailClosed(ReviewBase):
    required: dict = {}
    parkedobjs: dict = {}

    def test_missing_plan_page_disables_submit_and_says_why(self):
        j = self.add_job()
        self.run_jobs(j)
        page = self.request("GET", f"/review/{board.job_ref(j.job_id)}", cookie=self.token)[2].decode()
        self.assertIn("could not be read", page)
        self.assertRegex(page, r'id="submitbtn"[^>]*disabled')

    def test_a_missing_plan_hash_is_refused(self):
        j = self.add_job()
        self.packet(j)
        self.run_jobs(j)
        st, out = self.submit(j, {"confirm": "submit", "plan": ""})
        self.assertEqual(st, 409)
        self.assertIn("answers changed", out["message"])
        self.assertEqual(self.backend.submitted, [])

    def test_the_page_carries_the_plan_hash(self):
        j = self.add_job()
        self.packet(j)
        self.run_jobs(j)
        page = self.request("GET", f"/review/{board.job_ref(j.job_id)}", cookie=self.token)[2].decode()
        self.assertIn(f'data-plan="{self.plan_token(j)}"', page)
        self.assertIn("plan: root.dataset.plan", (ROOT / "src/job_applier/web/static/review.js").read_text())

    def test_cli_review_refuses_when_the_plan_cannot_be_read(self):
        settings = SimpleNamespace(data_dir=Path("/nonexistent-dir-for-test"))
        with mock.patch.object(session, "load_plan", side_effect=FileNotFoundError("none")):
            with redirect_stdout(io.StringIO()) as out:
                self.assertFalse(cli._acknowledge_risky(settings, "j", ask=lambda q: "y"))
        self.assertIn("could not be read", out.getvalue())


# ------------------------------------------------------------------------------------- 3: guard on checkbox / files


class GuardStates(unittest.TestCase):
    def parked(self):
        snap = FormSnapshot(fields=[FormField("#c", "checkbox", "Agree to terms"), FormField("#f", "file", "Resume"),
                                    FormField("#n", "text", "Phone")])
        page = SimpleNamespace(url="https://x.test/a", title=lambda: "Apply")
        return SimpleNamespace(page=page, frame=object(), snapshot=snap)

    def test_checkbox_flip_refuses_by_label(self):
        p, vals, states = self.parked(), {"#n": "111"}, {"#c": "0", "#f": "resume.pdf"}
        rd, sd = (lambda f, s: dict(vals)), (lambda f, s: dict(states))
        base = guard.capture(p, now=1.0, reader=rd, state_reader=sd)
        self.assertEqual(guard.verify(p, base, now=2.0, reader=rd, state_reader=sd), [])
        states["#c"] = "1"
        msgs = guard.verify(p, base, now=2.0, reader=rd, state_reader=sd)
        self.assertEqual(len(msgs), 1)
        self.assertIn("Agree to terms", msgs[0])
        self.assertNotIn("1", msgs[0].replace("Refresh and re-check", ""))

    def test_file_removed_or_replaced_refuses(self):
        p, states = self.parked(), {"#c": "1", "#f": "resume.pdf"}
        rd, sd = (lambda f, s: {"#n": "1"}), (lambda f, s: dict(states))
        base = guard.capture(p, now=1.0, reader=rd, state_reader=sd)
        for new in ("", "other.pdf"):
            states["#f"] = new
            self.assertIn("Resume", " ".join(guard.verify(p, base, now=2.0, reader=rd, state_reader=sd)))

    def test_unreadable_states_refuse(self):
        p = self.parked()
        rd = lambda f, s: {"#n": "1"}  # noqa: E731
        base = guard.capture(p, now=1.0, reader=rd, state_reader=lambda f, s: {})
        self.assertFalse(base.readable)
        self.assertIn("could not be read", " ".join(guard.verify(p, base, now=2.0, reader=rd, state_reader=lambda f, s: {})))

    def test_real_state_reader_script_is_wired(self):
        from job_applier.apply import combobox

        class Frame:
            def evaluate(self, js, specs):
                assert [s["kind"] for s in specs] == ["checkbox", "file"]
                return {"#c": "10", "#f": "cv.pdf"}

        snap = self.parked().snapshot
        self.assertEqual(combobox.read_states(Frame(), snap), {"#c": "10", "#f": "cv.pdf"})
        self.assertEqual(combobox.read_states(SimpleNamespace(evaluate=lambda *a: 1 / 0), snap), {})


# ------------------------------------------------------------------------------------- 4: refresh and re-check


class RefreshAndRecheck(ReviewBase):
    required: dict = {}
    parkedobjs: dict = {}

    def test_changed_field_loses_its_tick_and_the_page_highlights_it(self):
        from job_applier.apply import combobox
        j = self.add_job()
        self.packet(j)
        self.run_jobs(j)
        parked = self.w.parked[j.job_id]
        parked.snapshot = FormSnapshot(fields=[FormField("#h", "text", "Hybrid days"), FormField("#n", "text", "Full name")])
        parked.frame = object()
        vals = {"#h": "3", "#n": "Pat Example"}
        for name, fn in (("read_values", lambda f, s: dict(vals)), ("read_states", lambda f, s: {})):
            p = mock.patch.object(combobox, name, fn)
            p.start()
            self.addCleanup(p.stop)
        self.w.baselines[j.job_id] = guard.capture(parked)
        before = self.ticks(j)
        vals["#h"] = "5"  # the owner edited it in the live view
        out = self.w.request("recheck", j.job_id)
        self.assertTrue(out["ok"])
        self.assertEqual(out["changed"], ["Hybrid days"])
        self.assertIn("Hybrid days", out["message"])
        after = self.ticks(j)
        self.assertNotEqual(before, after)  # the old tick id no longer matches the row
        res = self.w.request("submit", j.job_id, wait=4.0, ack=False, acks=before, plan=self.plan_token(j))
        self.assertFalse(res["ok"])
        self.assertIn("I checked this", res["message"])
        self.assertEqual(self.backend.submitted, [])
        plan = session.load_plan(self.settings, j.job_id)
        row = next(f for f in plan.fills if f.selector == "#h")
        self.assertEqual((row.value, row.source, row.needs_review), ("5", "manual", True))
        page = self.request("GET", f"/review/{board.job_ref(j.job_id)}", cookie=self.token)[2].decode()
        self.assertRegex(page, r'<tr class="[^"]*chg[^"]*"><td data-th="Field">Hybrid days')
        self.assertIn("Changed since you reviewed it", page)
        # with the new tick it goes through
        self.assertTrue(self.w.request("submit", j.job_id, wait=4.0, ack=False, acks=after, plan=self.plan_token(j))["ok"])

    def test_nothing_changed_keeps_ticks(self):
        j = self.add_job()
        self.packet(j)
        self.run_jobs(j)
        ticks = self.ticks(j)
        out = self.w.request("recheck", j.job_id)
        self.assertTrue(out["ok"])
        self.assertEqual(self.ticks(j), ticks)
        self.assertEqual(out.get("changed"), [])

    def test_js_reloads_the_page_after_a_recheck(self):
        self.assertIn("window.location.reload", (ROOT / "src/job_applier/web/static/review.js").read_text())


# ------------------------------------------------------------------------------------- 5: devices


class DeviceAgeing(unittest.TestCase):
    def test_a_device_without_created_at_is_stamped_once_and_then_capped(self):
        import json
        with tempfile.TemporaryDirectory() as d:
            clock = [datetime(2026, 12, 20, 12, 0, tzinfo=timezone.utc)]
            store = auth.DeviceStore(d, now=lambda: clock[0])
            _, token = store.add("old phone")
            data = json.loads(store.path.read_text())
            del data["devices"][0]["created_at"]
            store.path.write_text(json.dumps(data))
            self.assertIsNotNone(store.lookup(token))
            stamped = json.loads(store.path.read_text())["devices"][0]["created_at"]
            self.assertTrue(stamped.startswith("2026-12-20"))
            for day in range(10, 90, 10):  # in regular use, the stamp is not moved
                clock[0] = datetime(2026, 12, 20, 12, 0, tzinfo=timezone.utc) + timedelta(days=day)
                store._last_write.clear()
                self.assertIsNotNone(store.lookup(token), day)
            self.assertEqual(json.loads(store.path.read_text())["devices"][0]["created_at"], stamped)
            clock[0] = datetime(2026, 12, 20, 12, 0, tzinfo=timezone.utc) + timedelta(days=91)
            self.assertIsNone(store.lookup(token))

    def test_revoke_all_also_clears_a_pending_pairing_code(self):
        with tempfile.TemporaryDirectory() as d:
            store, pairing = auth.DeviceStore(d), auth.Pairing(d)
            store.add("phone")
            code = pairing.new_code()
            self.assertEqual(store.revoke_all(), 1)
            self.assertFalse(pairing.consume(code))
            code = pairing.new_code()
            auth.revoke_all_devices(d)
            self.assertFalse(pairing.consume(code))


# ------------------------------------------------------------------------------------- 6: Maybe roles can be picked


class MaybePicks(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db = Database(Path(self.tmp.name) / "t.db")
        self.addCleanup(self.db.close)
        self.db.upsert_company(Company(company_id="acme", name="Acme", ats_type=AtsType.GREENHOUSE, ats_config={"board_token": "acme"}))
        self.maybe = self.add("Platform Engineer", Stage.PROVISIONAL, "location unconfirmed: no usable location on the posting", "Python, SQL, Git, Linux.")
        self.nodesc = self.add("Cloud Engineer", Stage.PROVISIONAL, "level II pending description: x", "")
        self.ok = self.add("Software Engineer", Stage.PASSED_FILTER, "", "Python.")
        self.settings = SimpleNamespace()

    def add(self, title, stage, reason, desc):
        j = Job(Job.make_id("acme", "greenhouse", title), "acme", "greenhouse", title, title, location="Toronto, ON",
                description_text=desc, url=f"https://example.com/{title.replace(' ', '-')}")
        self.db.upsert_seen_jobs([j])
        self.db.set_stage(j.job_id, stage, filter_reason=reason)
        return j

    def ref(self, j):
        return board.job_ref(j.job_id)

    def test_pick_asks_first_then_queues_with_the_override_recorded(self):
        acc, ref = board.select_refs(self.db, self.settings, CRIT, [self.ref(self.maybe)])
        self.assertEqual(acc, [])
        self.assertTrue(ref[0]["confirm"])
        self.assertIn("The rules couldn't confirm this yet (location not confirmed yet). Tailor and apply anyway?", ref[0]["message"])
        self.assertIsNone(self.db.get_selection(self.maybe.job_id))
        acc, ref = board.select_refs(self.db, self.settings, CRIT, [self.ref(self.maybe)], force=[self.ref(self.maybe)])
        self.assertEqual((acc, ref), ([self.ref(self.maybe)], []))
        row = self.db.get_selection(self.maybe.job_id)
        self.assertEqual(row["status"], "selected")
        self.assertEqual(row["forced_reason"], "Location not confirmed yet")

    def test_normal_picks_are_not_marked_forced_and_force_does_not_unlock_other_rules(self):
        board.select_refs(self.db, self.settings, CRIT, [self.ref(self.ok)], force=[self.ref(self.ok)])
        self.assertEqual(self.db.get_selection(self.ok.job_id)["forced_reason"], "")
        # a Maybe role with no description still cannot be tailored: the rules cannot be checked at all
        acc, ref = board.select_refs(self.db, self.settings, CRIT, [self.ref(self.nodesc)], force=[self.ref(self.nodesc)])
        self.assertEqual(acc, [])
        self.assertIn("no job description", ref[0]["message"])

    def test_the_queue_accepts_a_forced_pick_and_still_applies_the_other_rules(self):
        st = self.db.get_job(self.maybe.job_id)
        self.assertIn("anyway?", tailor_queue.selection_refusal(self.db, st, CRIT, 3))
        self.assertEqual(tailor_queue.selection_refusal(self.db, st, CRIT, 3, forced=True), "")
        stale = dataclasses.replace(self.maybe, description_text="You need 8+ years of experience.")
        self.db.upsert_seen_jobs([stale])
        self.assertIn("years", tailor_queue.selection_refusal(self.db, self.db.get_job(self.maybe.job_id), CRIT, 3, forced=True))
        self.db.conn.execute("UPDATE jobs SET is_open = 0 WHERE job_id = ?", (self.maybe.job_id,))
        self.assertIn("closed", tailor_queue.selection_refusal(self.db, self.db.get_job(self.maybe.job_id), CRIT, 3, forced=True))

    def test_selected_mode_runs_forced_picks_and_refuses_unforced_ones(self):
        board.select_refs(self.db, self.settings, CRIT, [self.ref(self.maybe)], force=[self.ref(self.maybe)])
        settings = SimpleNamespace(pace=SimpleNamespace(mode="selected", max_tailored_per_day=0, max_queued_unreviewed=0))
        sel = tailor_queue.select(self.db, settings, limit=5, criteria=CRIT, max_years=3)
        self.assertEqual([s.job.job_id for s in sel.jobs], [self.maybe.job_id])

    def test_maybe_stays_out_of_the_all_count_and_the_page_carries_the_confirm(self):
        rows, d = board.board_rows(self.db, CRIT)
        self.assertEqual([r["title"] for r in rows], ["Software Engineer"])
        html = views.board_page(rows, d, csrf="t", worker=True)
        self.assertIn('All <span class="n" data-n="all">1</span>', html)
        self.assertIn('data-maybewhy="Location not confirmed yet"', html)
        js = (ROOT / "src/job_applier/web/static/board.js").read_text()
        self.assertIn("Tailor and apply anyway?", js)
        self.assertIn("force: force", js)

    def test_old_database_gets_the_column(self):
        import sqlite3
        p = Path(self.tmp.name) / "old.db"
        con = sqlite3.connect(p)
        con.executescript("CREATE TABLE selections (job_id TEXT PRIMARY KEY, selected_at TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'selected',"
                          " message TEXT NOT NULL DEFAULT '', updated_at TEXT NOT NULL);")
        con.commit()
        con.close()
        db = Database(p)
        self.addCleanup(db.close)
        self.assertIn("forced_reason", {r["name"] for r in db.conn.execute("PRAGMA table_info(selections)")})


# ------------------------------------------------------------------------------------- 7: enrich backoff


class FakeBrowserFetcher(BrowserFallbackFetcher):
    def __init__(self, text="Python SQL Git"):
        self.ats_type = AtsType.NONE
        self.text, self.calls = text, []

    def enrich(self, j, company, http):
        self.calls.append(j.job_id)
        return dataclasses.replace(j, description_text=self.text) if self.text else j


class EnrichBackoff(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db = Database(Path(self.tmp.name) / "t.db")
        self.addCleanup(self.db.close)
        self.db.upsert_company(Company(company_id="acme", name="Acme", ats_type=AtsType.GREENHOUSE, ats_config={"board_token": "acme"}))
        patcher = mock.patch.object(ingest, "_sleep", lambda s: None)
        patcher.start()
        self.addCleanup(patcher.stop)

    def add(self, title, stage, reason="", *, source="browser", desc="", loc="Toronto, ON", seen="2026-12-10T00:00:00+00:00"):
        j = Job(Job.make_id("acme", source, title), "acme", source, title, title, location=loc, description_text=desc,
                url=f"https://acme.example/{title.replace(' ', '-')}")
        self.db.upsert_seen_jobs([j], now=seen)
        self.db.set_stage(j.job_id, stage, filter_reason=reason)
        return j

    def run_enrich(self, fetcher, now=NOW, **kw):
        with mock.patch.object(ingest, "get_fetcher", return_value=fetcher):
            return ingest.enrich_missing(self.db, object(), now=now, **kw)

    def test_a_provisional_role_that_stays_unresolved_waits_seven_days(self):
        p = self.add("Mystery Engineer", Stage.PROVISIONAL, "technical evidence pending: 'engineer'")
        f = FakeBrowserFetcher(text="")  # the page has no text
        self.run_enrich(f)
        self.assertEqual(f.calls, [p.job_id])
        self.assertEqual(self.db.enrich_attempts(p.job_id), 1)
        self.run_enrich(f, now=NOW + timedelta(days=3))
        self.assertEqual(f.calls, [p.job_id])  # skipped
        self.run_enrich(f, now=NOW + timedelta(days=8))
        self.assertEqual(f.calls, [p.job_id, p.job_id])  # tried again after 7 days
        self.assertEqual(self.db.enrich_attempts(p.job_id), 2)

    def test_a_resolved_role_is_not_held_back_and_normal_jobs_are_never_skipped(self):
        n = self.add("Plain Engineer", Stage.PASSED_FILTER)
        f = FakeBrowserFetcher(text="")
        self.run_enrich(f)
        self.run_enrich(f, now=NOW + timedelta(days=1))
        self.assertEqual(f.calls, [n.job_id, n.job_id])
        self.assertEqual(self.db.enrich_attempts(n.job_id), 0)  # only provisional roles are tracked

    def test_a_rate_limited_read_is_not_counted_against_the_role(self):
        p = self.add("Mystery Engineer", Stage.PROVISIONAL, "technical evidence pending: 'engineer'")

        class Limited(FakeBrowserFetcher):
            def enrich(self, j, company, http):
                raise RuntimeError("HTTP 429")

        self.run_enrich(Limited())
        self.assertEqual(self.db.enrich_attempts(p.job_id), 0)

    def test_location_only_cap_is_still_150_and_skips_recent_attempts(self):
        self.assertEqual(ingest.LOCATION_DETAIL_PER_RUN, 150)
        a = self.add("Cloud Engineer", Stage.PROVISIONAL, "location unconfirmed: no usable location", source="workday",
                     desc="Python, SQL.", loc="2 Locations")
        self.db.record_enrich_attempt(a.job_id, (NOW - timedelta(days=2)).isoformat())
        f = FakeBrowserFetcher(text="")
        self.assertEqual(self.run_enrich(f), (0, 0))
        self.assertEqual(f.calls, [])

    def test_the_normal_backlog_keeps_a_third_of_the_browser_reads(self):
        prov = [self.add(f"Prov Engineer {i}", Stage.PROVISIONAL, "location unconfirmed: no usable location", loc="") for i in range(12)]
        normal = [self.add(f"Plain Engineer {i}", Stage.PASSED_FILTER, seen="2026-12-01T00:00:00+00:00") for i in range(12)]
        f = FakeBrowserFetcher(text="")
        self.run_enrich(f, browser_limit=6)
        done = set(f.calls)
        self.assertEqual(len(done), 6)
        self.assertGreaterEqual(len(done & {j.job_id for j in normal}), 2)  # 6 // 3 reserved
        self.assertGreaterEqual(len(done & {j.job_id for j in prov}), 4)  # the provisional roles still go first
        # with no normal backlog the provisional roles use the whole budget
        self.db.conn.execute("UPDATE jobs SET stage = 'filtered_out' WHERE stage = 'passed_filter'")
        self.db.conn.execute("DELETE FROM enrich_attempts")
        self.db.conn.commit()
        f2 = FakeBrowserFetcher(text="")
        self.run_enrich(f2, browser_limit=6)
        self.assertEqual(len(set(f2.calls)), 6)


# ------------------------------------------------------------------------------------- 8: filter


class FilterDetails(unittest.TestCase):
    def test_hyphenated_level_ii_is_level_ii(self):
        for t in ("Software Engineer-II", "Software Engineer–II", "Software Engineer—II", "Developer-2", "Engineer - II"):
            self.assertTrue(is_level_ii(t), t)
        for t in ("Software Engineer-III", "Pre-2020 Engineer", "Engineer-IIoT", "Tier-2 Support Engineer", "Engineer 2.0"):
            self.assertFalse(is_level_ii(t), t)

    def test_hyphenated_level_ii_waits_for_the_description(self):
        st, reason = stage_of(job("Software Engineer-II"))
        self.assertEqual(st, Stage.PROVISIONAL)
        self.assertIn("level II pending", reason)
        self.assertEqual(stage_of(job("Software Engineer–II", desc="2 years of experience. Python."))[0], Stage.PASSED_FILTER)
        self.assertEqual(stage_of(job("Software Engineer-II", desc="6+ years of experience."))[0], Stage.FILTERED_OUT)

    def test_range_minimum_decides(self):
        for text, ok in (("2-5 years of experience", True), ("2 à 4 ans d'expérience", True), ("3-6 years of experience", True),
                         ("4-6 years of experience", False), ("2-5 years of experience. 5+ years of experience.", False)):
            j = job("Software Engineer", desc=f"{text} Python.")
            self.assertEqual(stage_of(j)[0] == Stage.PASSED_FILTER, ok, text)

    def test_french_disciplines_are_excluded_like_the_english_ones(self):
        c = crit()
        for t in ("Ingénieur mécanique", "Ingénieur industriel", "Ingenieur chimique", "Mechanical Engineer"):
            st, reason = stage_of(job(t, desc="Python, SQL, Git, Linux."), c)
            self.assertEqual(st, Stage.FILTERED_OUT, (t, reason))
        for t in ("Chef de projet logiciel", "Chef développeur"):
            self.assertEqual(stage_of(job(t, desc="Python, SQL, Git."), c)[0], Stage.FILTERED_OUT, t)  # seniority stays out
        self.assertEqual(stage_of(job("Développeur logiciel", desc="Python, SQL, Git."), c)[0], Stage.PASSED_FILTER)
        text = (ROOT / "config" / "criteria.toml").read_text()
        self.assertIn("MINIMUM", text)


# ------------------------------------------------------------------------------------- 9: fetch order


class FetchOrderNew(unittest.TestCase):
    def test_a_never_fetched_company_is_first_even_with_no_jobs(self):
        with tempfile.TemporaryDirectory() as t:
            db = Database(Path(t) / "t.db")
            self.addCleanup(db.close)
            cs = [Company(company_id=c, name=c.upper()) for c in ("good", "fresh", "old")]
            for c in cs:
                db.upsert_company(c)
            for cid in ("good", "old"):
                db.conn.execute("INSERT INTO fetch_runs (company_id, started_at, finished_at, ok, job_count, error) VALUES (?, 'x', 'x', 1, 1, '')", (cid,))
            j = Job(Job.make_id("good", "greenhouse", "1"), "good", "greenhouse", "1", "Engineer", location="Toronto, ON")
            db.upsert_seen_jobs([j])
            db.set_stage(j.job_id, Stage.SCORED)
            db.conn.commit()
            self.assertEqual([c.company_id for c in ingest.order_by_value(db, cs)], ["fresh", "good", "old"])
            self.assertEqual(ingest.value_ranks(db).get("fresh", (0, 0))[0], 0)


# ------------------------------------------------------------------------------------- 11: phone layout


class StackedRows(ReviewBase):
    required: dict = {}
    parkedobjs: dict = {}

    def test_rows_are_labelled_cells_and_the_css_stacks_them_on_a_phone(self):
        j = self.add_job()
        self.packet(j)
        self.run_jobs(j)
        page = self.request("GET", f"/review/{board.job_ref(j.job_id)}", cookie=self.token)[2].decode()
        self.assertIn('class="plan stackable"', page)
        for th in ("Field", "Value", "Source", "Why check"):
            self.assertIn(f'data-th="{th}"', page)
        css = (ROOT / "src/job_applier/web/static/app.css").read_text()
        phone = css[css.index("max-width:640px"):]
        for want in ("display:block", 'td[data-th="Why check"]', "overflow-wrap:anywhere"):
            self.assertIn(want, phone)


if __name__ == "__main__":
    unittest.main()
