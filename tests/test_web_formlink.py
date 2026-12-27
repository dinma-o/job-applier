"""A114: "No form found" rows. Give the form link, Open the posting, Mark as applied and Dismiss on every surface;
the link is validated, saved per job, used by the apply flow, and the job is queued again. Fake worker and browser,
local server only: nothing is submitted and nothing leaves the machine."""

from __future__ import annotations

import json
import unittest
from unittest import mock

from job_applier import autoapply as aa
from job_applier import cli, checks
from job_applier.db import Database
from job_applier.models import Company, Job
from job_applier.web import board, formlink, pages_apps, pages_board, staticfiles, views

from .test_queue_flow import Base as FlowBase, _result
from .test_web_review import ReviewBase
from .webtest_util import wait_for

EVIL = '"><script>alert(1)</script><img src=x onerror=alert(2)>'
GOOD = "https://job-boards.greenhouse.io/acme/jobs/123?gh_src=abc"
FOUR = ("Give the form link", "Open the posting", "Mark as applied", "Dismiss")


def noform_row(**kw):
    return {"ref": "abcd1234", "company": "Acme", "title": "Dev", "text": "We couldn't find the application form on this page.",
            "lost": True, "kind": "noform", "url": "https://example.com/j1", "waited": 3, **kw}


class ValidationTests(unittest.TestCase):
    job = Job("acme:g:1", "acme", "greenhouse", "1", "Dev", url="https://acme.com/jobs/1")
    co = Company(company_id="acme", name="Acme", careers_url="https://careers.acme.com/")

    def setUp(self):
        p = mock.patch.object(checks, "resolves_public", lambda u: True)
        p.start()
        self.addCleanup(p.stop)

    def check(self, raw):
        return formlink.check(raw, self.job, self.co)

    def test_accepts_the_company_site_and_known_ats_hosts(self):
        for u in ("https://acme.com/apply/1", "https://jobs.acme.com/x", GOOD, "https://jobs.lever.co/acme/1",
                  "https://acme.wd3.myworkdayjobs.com/en-US/x", "https://jobs.ashbyhq.com/acme/1", "https://careers.acme.com/a"):
            self.assertEqual(self.check(u)[0], u, u)
        self.assertEqual(self.check("jobs.lever.co/acme/1")[0], "https://jobs.lever.co/acme/1")  # a bare address gets https

    def test_rejects_http_private_and_script_links(self):
        for u in ("http://acme.com/apply", "http://job-boards.greenhouse.io/acme/1", "javascript:alert(1)", "JaVaScript://x.greenhouse.io/%0aalert(1)",
                  "https://localhost/apply", "https://127.0.0.1/apply", "https://10.0.0.5/x", "https://192.168.1.2/x", "https://[::1]/x",
                  "https://" + "21307" + "06433/x", "https://printer.local/x", "https://user:pw" + "@acme.com/x", "ftp://acme.com/x", "data:text/html,hi", "",
                  "   ", "https://acme.com/a b"):
            url, why = self.check(u)
            self.assertIsNone(url, u)
            self.assertTrue(why, u)

    def test_rejects_other_sites_and_lookalikes(self):
        for u in ("https://evil.example.org/acme", "https://acme.com.evil.org/x", "https://notgreenhouse.io/x", "https://greenhouse.io.evil.org/x"):
            self.assertIsNone(self.check(u)[0], u)

    def test_a_name_that_resolves_to_a_private_address_is_refused(self):
        with mock.patch.object(checks, "resolves_public", lambda u: False):
            self.assertIsNone(self.check("https://acme.com/apply")[0])

    def test_https_message_is_specific(self):
        self.assertEqual(self.check("http://acme.com/x")[1], formlink.NOT_HTTPS)


class RenderTests(unittest.TestCase):
    def test_all_four_on_every_surface(self):
        r = noform_row()
        surfaces = {"board": pages_board.needs_block([r], 0, None), "apps": pages_apps.body([], [r], []),
                    "needs": pages_apps.needs_page([r], csrf="t"), "row_full": pages_board.needs_row(r, full=True),
                    "handoff": views._again_block("abcd1234", "x", kind="noform", url=r["url"])}
        for name, h in surfaces.items():
            for t in FOUR:
                self.assertIn(t, h, f"{name}: {t}")
            self.assertIn("js-formlink", h, name)
            self.assertIn('href="https://example.com/j1" target="_blank" rel="noopener noreferrer"', h, name)
        for name in ("board", "apps"):
            self.assertIn("<summary>More</summary>", surfaces[name])
            self.assertLess(surfaces[name].index("More"), surfaces[name].index("Dismiss"))
            self.assertLess(surfaces[name].index("More"), surfaces[name].index("Mark as applied"))
        self.assertNotIn("<summary>", surfaces["needs"])  # the full page shows everything

    def test_primary_is_give_the_form_link(self):
        h = pages_board.needs_row(noform_row(), full=False)
        self.assertEqual(h.count('class="primary js-formlink"'), 1)
        self.assertNotIn('class="btn primary"', h)

    def test_no_posting_url_offers_try_again_instead_of_a_dead_link(self):
        h = pages_board.needs_row(noform_row(url=""), full=True)
        self.assertIn("Give the form link", h)
        self.assertIn("Try again", h)
        self.assertNotIn('href=""', h)

    def test_escaping(self):
        h = pages_board.needs_row(noform_row(url='https://x.example/"><script>alert(1)</script>', ref="ab12"), full=True)
        self.assertNotIn("<script>", h)
        h = pages_apps.body([], [noform_row(company=EVIL, title=EVIL, text=EVIL)], [])
        self.assertNotIn("<script>", h)
        self.assertNotIn("<img", h)

    def test_script_shape(self):
        js = (staticfiles.STATIC_DIR / "formlink.js").read_text()
        for bad in ("innerHTML", "localStorage", "console.", "eval("):
            self.assertNotIn(bad, js)
        self.assertIn("Paste the link to the application form (where the Apply button takes you)", js)
        self.assertIn("Trying again from your link", js)
        self.assertIn("JA.post", js)


class RouteTests(ReviewBase):
    def setUp(self):
        super().setUp()
        p = mock.patch.object(checks, "resolves_public", lambda u: True)
        p.start()
        self.addCleanup(p.stop)

    def noform(self, title="Money Management"):
        j = self.add_job(title)
        self.db.select_job(j.job_id)
        self.db.set_selection(j.job_id, "needs_you", "We couldn't find the application form on this page.")
        self.db.set_queue(j.job_id, "needs_human", reason="no_form", detail="I can't find the application form.")
        return j, board.job_ref(j.job_id)

    def audit(self):
        p = self.data / "web_audit.log"
        return p.read_text() if p.exists() else ""

    def test_every_page_offers_the_four_options(self):
        j, ref = self.noform()
        for path in ("/needs", "/applications", "/", f"/live/{ref}"):
            text = self.request("GET", path, cookie=self.token)[2].decode()
            for t in FOUR:
                self.assertIn(t, text, f"{path}: {t}")
            self.assertIn("formlink.js", text, path)

    def test_form_link_saves_requeues_and_audits_ref_only(self):
        j, ref = self.noform()
        st, out = self.api(f"/api/needs/{ref}/form-link", {"url": GOOD}, self.token, self.csrf)
        self.assertEqual((st, out["ok"]), (200, True), out)
        self.assertEqual(out["message"], "Trying again from your link…")
        self.assertEqual(self.db.get_apply_override(j.job_id), GOOD)
        self.assertTrue(wait_for(lambda: self.reopened == [j.job_id]))  # queued again through the reopen path
        log = self.audit()
        self.assertIn("form_link", log)
        self.assertIn(ref, log)
        self.assertNotIn("greenhouse", log)
        self.assertNotIn("gh_src", log)
        self.assertEqual(self.backend.submitted, [])

    def test_bad_links_are_refused_and_nothing_is_saved_or_queued(self):
        j, ref = self.noform()
        for u in ("http://job-boards.greenhouse.io/acme/1", "https://localhost/x", "javascript:alert(1)", "https://evil.example.org/x", "", 5):
            st, out = self.api(f"/api/needs/{ref}/form-link", {"url": u}, self.token, self.csrf)
            self.assertEqual(st, 400, u)
            self.assertFalse(out["ok"])
        self.assertEqual(self.db.get_apply_override(j.job_id), "")
        self.assertEqual(self.reopened, [])
        self.assertNotIn("form_link", self.audit())

    def test_needs_csrf_auth_and_a_waiting_job(self):
        j, ref = self.noform()
        st, _ = self.api(f"/api/needs/{ref}/form-link", {"url": GOOD}, self.token, "wrong")
        self.assertIn(st, (400, 403))
        st, _, _ = self.request("POST", f"/api/needs/{ref}/form-link", json_body={"url": GOOD})
        self.assertIn(st, (401, 403, 302, 303))
        st, _, _ = self.request("POST", f"/api/needs/{ref}/dismiss", cookie=self.token, json_body={}, headers={"Origin": "https://evil.example.org"})
        self.assertEqual(st, 403)
        self.assertEqual(self.db.get_apply_override(j.job_id), "")
        other = self.add_job("Not waiting")
        st, out = self.api(f"/api/needs/{board.job_ref(other.job_id)}/form-link", {"url": GOOD}, self.token, self.csrf)
        self.assertEqual(st, 409)

    def test_dismiss_then_undo(self):
        j, ref = self.noform()
        st, out = self.api(f"/api/needs/{ref}/dismiss", {}, self.token, self.csrf)
        self.assertEqual((st, out["ok"]), (200, True), out)
        self.assertEqual(self.db.get_selection(j.job_id)["status"], "skipped")
        self.assertNotIn("Money Management", self.request("GET", "/needs", cookie=self.token)[2].decode())
        st, out = self.api(f"/api/needs/{ref}/undismiss", {}, self.token, self.csrf)
        self.assertEqual((st, out["ok"]), (200, True), out)
        self.assertEqual(self.db.get_selection(j.job_id)["status"], "needs_you")
        self.assertIn("Money Management", self.request("GET", "/needs", cookie=self.token)[2].decode())
        for a in ("dismiss", "dismiss_undo"):
            self.assertIn(a, self.audit())
        st, _ = self.api(f"/api/needs/{ref}/undismiss", {}, self.token, self.csrf)
        self.assertEqual(st, 409)  # nothing left to undo

    def test_a_dismissed_job_that_was_skipped_by_hand_cannot_be_undone_into_needs_you(self):
        j = self.add_job("Skipped")
        self.db.select_job(j.job_id)
        self.db.set_selection(j.job_id, "skipped", "Skipped")
        st, _ = self.api(f"/api/needs/{board.job_ref(j.job_id)}/undismiss", {}, self.token, self.csrf)
        self.assertEqual(st, 409)

    def test_state_says_when_it_is_no_form_again(self):
        j, ref = self.noform()
        out = json.loads(self.request("GET", f"/api/needs/{ref}/state", cookie=self.token)[2])
        self.assertTrue(out["noform"])


class OverrideInApplyFlowTests(FlowBase):
    def test_apply_flow_opens_the_override_not_the_posting(self):
        opened = []

        def run(url, *a, **k):
            opened.append(url)
            return _result("ready_to_review")

        self.db.set_apply_override("acme:x:1", GOOD)
        p1, p2, p3 = self.patches(run)
        with p1, p2, p3:
            self.run_quiet(cli._apply_one, self.ctx(), self.state(1), 1, 1, unattended=True, llm=None, apply_llm=None)
            self.run_quiet(cli._apply_one, self.ctx(), self.state(2), 1, 1, unattended=True, llm=None, apply_llm=None)
        self.assertEqual(opened, [GOOD, "https://example.invalid/2"])  # only the job with an override changes

    def test_override_wins_in_application_url_and_the_table_is_migrated(self):
        j = self.state(1).job
        self.assertEqual(aa.application_url(j, None, GOOD), GOOD)
        self.assertEqual(aa.application_url(j, None), "https://example.invalid/1")
        import sqlite3, tempfile
        from pathlib import Path
        path = Path(tempfile.mkdtemp()) / "old.db"
        c = sqlite3.connect(path)
        c.execute("CREATE TABLE meta (k TEXT PRIMARY KEY, v TEXT NOT NULL DEFAULT '')")
        c.commit(); c.close()
        db = Database(path)  # an older database gains the table
        db.set_apply_override("j", "https://x.greenhouse.io/a")
        db.set_apply_override("j", GOOD)
        self.assertEqual(db.get_apply_override("j"), GOOD)
        self.assertEqual(db.get_apply_override("other"), "")
        db.close()


if __name__ == "__main__":
    unittest.main()
