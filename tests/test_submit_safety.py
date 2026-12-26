"""Submit gate (per-field acknowledgement, live re-check, staleness, closed posting), outcomes and CLI helpers.
Fakes only: no browser, no network, temp databases."""

from __future__ import annotations

import io
import tempfile
import unittest
from contextlib import redirect_stdout
from datetime import date
from pathlib import Path
from types import SimpleNamespace

from job_applier import cli
from job_applier.apply import session
from job_applier.apply.fields import FieldFill, FillPlan, FormField, FormSnapshot
from job_applier.config import WebSettings
from job_applier.db import Database
from job_applier.models import AppStatus, Company, Job
from job_applier.tracker import mark_applied
from job_applier.web import guard, outcomes, review

from .test_web_review import ReviewBase
from .webtest_util import FakePage, FakeParked, wait_for


def fills():
    return [FieldFill("#n", "text", "Full name", "Pat Example", "profile"),
            FieldFill("#a", "text", "Bank answer", "x", "answer_bank"),
            FieldFill("#h", "text", "Hybrid days", "3", "llm", needs_review=True, note="guessed"),
            FieldFill("#o", "radio", "On-site", "Yes", "profile", note="default: commute [src:default]"),
            FieldFill("#pw", "password", "Create password", "hunter2-xyz", "llm", note="[src:model]")]


class AckRules(unittest.TestCase):
    def test_which_rows_need_a_tick(self):
        flagged = [review.needs_ack(f) for f in fills()]
        self.assertEqual(flagged, [False, False, True, True, True])
        items = review.ack_items(FillPlan("j", fills=fills()))
        self.assertEqual(len(items), 3)
        self.assertEqual([i["value"] for i in items][-1], "(hidden)")  # secrets never shown
        self.assertEqual(len({i["id"] for i in items}), 3)

    def test_generated_resume_is_trusted_but_flags_and_defaults_are_not(self):
        ok = FieldFill("#r", "file", "Resume", "resume.pdf", "resume")
        flagged = FieldFill("#r2", "file", "Resume", "resume.pdf", "resume", needs_review=True)
        dflt = FieldFill("#r3", "text", "Other", "x", "default")
        self.assertEqual([review.needs_ack(f) for f in (ok, flagged, dflt)], [False, True, True])

    def test_plain_source_words_no_snake_case(self):
        for src, want in (("profile", "Your profile"), ("answer_bank", "Your saved answers"), ("resume", "Tailored resume"),
                          ("default", "Default"), ("llm", "Suggested by the app"), ("model", "Suggested by the app")):
            self.assertEqual(review.source_label(src), want)
        self.assertEqual(review.source_label("profile", "x; [src:answer_bank]"), "Your saved answers")
        self.assertNotIn("_", review.plain_note("pick one; needs_model; [src:answer_bank]"))
        self.assertNotIn("[src", review.plain_note("pick one; [src:model]"))

    def test_short_dates(self):
        self.assertEqual(outcomes.short_date("2026-12-23", date(2026, 12, 25)), "Dec 23")
        self.assertEqual(outcomes.short_date("2025-12-23", date(2026, 12, 25)), "Dec 23, 2025")

    def test_panel_has_one_box_per_risky_field_and_escapes(self):
        f = FieldFill("#x", "text", "<b>GPA</b>", "N/A", "profile", note="[src:default]")
        html = review.ack_panel(review.ack_items(FillPlan("j", fills=[f])))
        self.assertEqual(html.count("data-ackid"), 1)
        self.assertNotIn("<b>GPA</b>", html)
        self.assertEqual(review.ack_panel([]), "")


class GateTests(ReviewBase):
    auto_ack = False

    def setUp(self):
        super().setUp()
        self.required = {}
        self.parkedobjs = {}
        self.settings.web = WebSettings(max_open_reviews=1, max_review_age_hours=2.0)

    def ready(self):
        j = self.add_job()
        self.packet(j)
        self.run_jobs(j)
        self.assertIn(j.job_id, self.w.parked)
        return j

    def ids(self, j):
        return [i["id"] for i in review.ack_items(session.load_plan(self.settings, j.job_id))]

    def send(self, j, acks):
        return self.w.request("submit", j.job_id, wait=4.0, ack=False, acks=acks, plan=self.plan_token(j))

    def test_server_side_refuses_without_every_tick(self):
        j = self.ready()
        ids = self.ids(j)
        self.assertEqual(len(ids), 1)  # only the guessed 'Hybrid days' row is risky in the shared packet
        for acks in ([], ["bogus"]):
            res = self.send(j, acks)
            self.assertFalse(res["ok"])
            self.assertIn("I checked this", res["message"])
        self.assertEqual(self.backend.submitted, [])
        self.assertTrue(self.send(j, ids)["ok"])
        self.assertEqual(len(self.backend.submitted), 1)

    def test_acks_cannot_be_skipped_by_omitting_them(self):
        j = self.ready()
        res = self.w.request("submit", j.job_id, wait=4.0, ack=True)  # the old client: no acks key
        self.assertFalse(res["ok"])
        self.assertEqual(self.backend.submitted, [])

    def test_closed_posting_is_refused(self):
        j = self.ready()
        self.db.conn.execute("UPDATE jobs SET is_open = 0 WHERE job_id = ?", (j.job_id,))
        self.db.conn.commit()
        res = self.send(j, self.ids(j))
        self.assertFalse(res["ok"])
        self.assertIn("no longer open", res["message"])
        self.assertEqual(self.backend.submitted, [])

    def test_changed_url_title_and_stale_page_are_refused_then_refreshed(self):
        j = self.ready()
        page = self.w.parked[j.job_id].page
        ids = self.ids(j)
        page.url, page.title = "https://example.com/form", (lambda: "Apply")
        self.w.baselines[j.job_id] = guard.capture(self.w.parked[j.job_id])
        # URL changed
        page.url = "https://example.com/other"
        res = self.send(j, ids)
        self.assertFalse(res["ok"])
        self.assertIn("address changed", res["message"])
        self.assertIn("Refresh and re-check", res["message"])
        self.assertEqual(self.backend.submitted, [])
        # a moved page cannot be refreshed into trust
        self.assertFalse(self.w.request("recheck", j.job_id)["ok"])
        page.url = "https://example.com/form"
        # stale
        self.w.baselines[j.job_id].at -= 3 * 3600
        res = self.send(j, ids)
        self.assertFalse(res["ok"])
        self.assertIn("minutes ago", res["message"])
        out = self.w.request("recheck", j.job_id)
        self.assertTrue(out["ok"])
        self.assertTrue(self.send(j, ids)["ok"])
        self.assertEqual(len(self.backend.submitted), 1)

    def test_reopen_path_also_needs_acks(self):
        jobs = [self.add_job(f"Engineer {i}") for i in range(2)]
        for j in jobs:
            self.packet(j)
        self.run_jobs(*jobs)
        closed = jobs[1]
        self.assertNotIn(closed.job_id, self.w.parked)
        res = self.send(closed, [])
        self.assertFalse(res["ok"])  # refused before anything reopens
        self.assertEqual(self.reopened, [])
        self.assertTrue(self.send(closed, self.ids(closed))["ok"])
        self.assertTrue(wait_for(lambda: closed.job_id in self.w.parked and self.w.idle.is_set()))
        self.assertEqual(self.backend.submitted, [])  # reopening never submits (A80)
        self.assertTrue(self.send(closed, self.ids(closed))["ok"])  # the owner reviews again and submits again
        self.assertEqual(len(self.backend.submitted), 1)


class GuardUnit(unittest.TestCase):
    def parked(self, values):
        snap = FormSnapshot(fields=[FormField("#a", "text", "Phone"), FormField("#b", "text", "City")])
        page = SimpleNamespace(url="https://x.test/a", title=lambda: "Apply")
        return SimpleNamespace(page=page, frame=object(), snapshot=snap), (lambda frame, snapshot: dict(values))

    def test_value_change_is_reported_by_label_without_values(self):
        vals = {"#a": "111", "#b": "Toronto"}
        p, reader = self.parked(vals)
        base = guard.capture(p, now=1000.0, reader=reader)
        self.assertEqual(guard.verify(p, base, now=1100.0, reader=reader), [])
        vals["#b"] = "Secretville"
        msgs = guard.verify(p, base, now=1100.0, reader=reader)
        self.assertEqual(len(msgs), 1)
        self.assertIn("City", msgs[0])
        self.assertNotIn("Secretville", msgs[0])
        self.assertIn("Refresh and re-check", msgs[0])

    def test_unreadable_form_and_missing_baseline_refuse(self):
        p, _ = self.parked({})
        self.assertIn("could not be read", " ".join(guard.verify(p, guard.capture(p, reader=lambda f, s: {}), reader=lambda f, s: {})))
        self.assertTrue(guard.verify(p, None))

    def test_age_limit_is_configurable(self):
        p, reader = self.parked({"#a": "1", "#b": "2"})
        base = guard.capture(p, now=0.0, reader=reader)
        self.assertEqual(guard.verify(p, base, now=5000.0, max_age_hours=2.0, reader=reader), [])
        self.assertTrue(guard.verify(p, base, now=8000.0, max_age_hours=2.0, reader=reader))
        self.assertEqual(guard.verify(p, base, now=8000.0, max_age_hours=3.0, reader=reader), [])


class OutcomeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db = Database(Path(self.tmp.name) / "t.db")
        self.addCleanup(self.db.close)
        self.db.upsert_company(Company(company_id="acme", name="Acme"))
        j = Job(Job.make_id("acme", "greenhouse", "1"), "acme", "greenhouse", "1", "Engineer", url="https://example.com/1")
        self.db.upsert_seen_jobs([j])
        self.job = j

    def test_submit_record_has_follow_up_and_stage(self):
        mark_applied(self.db, self.job.job_id, date="2026-12-01", followup_days=7)
        (row,) = outcomes.list_applications(self.db, today="2026-12-10")
        self.assertEqual((row["stage"], row["company"], row["title"], row["submitted_at"]), ("Applied", "Acme", "Engineer", "2026-12-01"))
        self.assertEqual(row["next_follow_up"], "2026-12-08")
        self.assertTrue(row["due"])
        self.assertFalse(outcomes.list_applications(self.db, today="2026-12-02")[0]["due"])

    def test_configurable_follow_up(self):
        mark_applied(self.db, self.job.job_id, date="2026-12-01", followup_days=3)
        self.assertEqual(outcomes.list_applications(self.db)[0]["next_follow_up"], "2026-12-04")

    def test_stage_changes(self):
        mark_applied(self.db, self.job.job_id, date="2026-12-01")
        ref = outcomes.app_ref(self.job.job_id)
        for text, label in (("online assessment", "Online assessment"), ("Interview", "Interview"), ("offer", "Offer")):
            outcomes.update_stage(self.db, ref, text)
            self.assertEqual(outcomes.list_applications(self.db)[0]["stage"], label)
        self.assertEqual(outcomes.list_applications(self.db)[0]["next_follow_up"], "")  # an offer ends the nudge
        outcomes.update_stage(self.db, self.job.job_id, "Applied", today="2026-12-20")
        row = outcomes.list_applications(self.db)[0]
        self.assertEqual((row["stage"], row["next_follow_up"]), ("Applied", "2026-12-27"))
        with self.assertRaises(outcomes.OutcomeError):
            outcomes.update_stage(self.db, ref, "Hired!")
        with self.assertRaises(outcomes.OutcomeError):
            outcomes.update_stage(self.db, "zzzz", "Offer")

    def test_post_helper_and_fragment(self):
        mark_applied(self.db, self.job.job_id, date="2026-12-01")
        ref = outcomes.app_ref(self.job.job_id)
        self.assertEqual(outcomes.handle_stage_post(self.db, ref, {"stage": "Rejected"})[0], 200)
        self.assertEqual(outcomes.handle_stage_post(self.db, ref, {"stage": "nope"})[0], 400)
        self.assertEqual(outcomes.handle_stage_post(self.db, "nothing", {"stage": "Offer"})[0], 400)
        html = outcomes.applied_fragment(outcomes.list_applications(self.db))
        self.assertIn(f'data-ref="{ref}"', html)
        self.assertIn("Employer said no</option>", html)
        self.assertIn("stagesel st-rejected", html)
        self.assertIn("Nothing sent yet", outcomes.applied_fragment([]))

    def test_migration_free_on_existing_schema(self):
        cols = {r["name"] for r in self.db.conn.execute("PRAGMA table_info(applications)")}
        self.assertTrue({"job_id", "company", "role", "date_applied", "status", "next_action_date"} <= cols)

    def test_cli_commands(self):
        mark_applied(self.db, self.job.job_id, date="2026-12-01")
        ref = outcomes.app_ref(self.job.job_id)
        ctx = SimpleNamespace(db=self.db, settings=SimpleNamespace(web=WebSettings()), args=SimpleNamespace(ref=ref, stage="Interview"))
        buf = io.StringIO()
        with redirect_stdout(buf):
            self.assertEqual(cli.cmd_stage(ctx), 0)
            self.assertEqual(cli.cmd_applications(ctx), 0)
            ctx.args.stage = "bogus"
            self.assertEqual(cli.cmd_stage(ctx), 1)
        text = buf.getvalue()
        self.assertIn("Interview", text)
        self.assertIn(ref, text)

    def test_cli_review_acknowledgement(self):
        settings = SimpleNamespace(data_dir=Path(self.tmp.name))
        original = session.load_plan
        session.load_plan = lambda s, jid: FillPlan(jid, fills=fills())
        self.addCleanup(setattr, session, "load_plan", original)
        asked = []
        self.assertTrue(cli._acknowledge_risky(settings, "j", ask=lambda q: asked.append(q) or "y"))
        self.assertEqual(len(asked), 3)
        self.assertFalse(cli._acknowledge_risky(settings, "j", ask=lambda q: "n"))


class ConfigTests(unittest.TestCase):
    def test_account_default_is_10(self):
        from job_applier.config import AccountsSettings
        self.assertEqual(AccountsSettings().max_new_per_day, 10)
        import tomllib
        root = Path(__file__).resolve().parent.parent
        raw = tomllib.loads((root / "config" / "settings.toml").read_text())
        self.assertEqual(raw["accounts"]["max_new_per_day"], 10)
        self.assertEqual(WebSettings().followup_days, 7)
        self.assertEqual(WebSettings().max_review_age_hours, 2.0)


if __name__ == "__main__":
    unittest.main()
