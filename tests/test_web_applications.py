"""Applications page (UI reorg P1c): the progress Board, the List view with the Sent list, the Add form, card actions."""

from __future__ import annotations

import re
import unittest
from datetime import date, timedelta

from job_applier.models import Application, AppStatus
from job_applier.web import board, outcomes

from .webtest_util import WebBase


def _app(i, status, company=None, days=3):
    d = (date.today() - timedelta(days=days)).isoformat()
    return Application(application_id=f"app-{i}", job_id=f"job-{i}", company=company or f"Company {i}", role=f"Role {i}",
                       url=f"https://example.com/j{i}", status=status, date_applied=d, next_action_date="")


class AppsBase(WebBase):
    def setUp(self):
        super().setUp()
        self.token, self.csrf = self.pair()

    def get(self, path):
        st, _, body = self.request("GET", path, cookie=self.token)
        return st, body.decode()

    def put(self, *specs):
        for i, (status, kw) in enumerate(specs):
            self.db.upsert_application(_app(i, status, **kw))

    def pick(self, status):
        j = self.add_job()
        self.db.select_job(j.job_id)
        if status != "selected":
            self.db.set_selection(j.job_id, status, "")
        return j


class BoardTests(AppsBase):
    def test_board_is_default_and_has_the_five_columns(self):
        self.put((AppStatus.APPLIED, {}))
        html = self.get("/applications")[1]
        self.assertIn('id="appsroot" data-view="board"', html)
        for col in ("picked", "filling", "needs", "ready", "sent"):
            self.assertIn(f'data-col="{col}"', html)
        self.assertNotIn('data-col="interview"', html)
        self.assertIn('<title>Applications</title>', html)
        self.assertIn('aria-pressed="true">Board', html)

    def test_shared_status_words_and_classes_in_column_headers(self):
        self.pick("ready_to_review")
        html = self.get("/applications")[1]
        for st in ("selected", "filling", "needs_you", "ready_to_review", "submitted"):
            self.assertIn(f'<span class="st st-{st}">{board.label(st)}</span>', html)

    def test_ready_column_is_labelled_re_open_and_check_only_when_every_card_needs_it(self):
        rows = [{"status": "ready_to_review", "needs_reopen": True}, {"status": "ready_to_review", "needs_reopen": True}]
        self.assertEqual(board.ready_label(rows), "Re-open and check")
        self.assertEqual(board.ready_label(rows + [{"status": "ready_to_review", "needs_reopen": False}]), "Ready to check")
        self.assertEqual(board.ready_label([]), "Ready to check")
        self.pick("ready_to_review")
        html = self.get("/applications?fragment=1")[1]
        col = re.search(r'<section class="bcol bk-ready".*?</section>', html, re.S).group(0)
        self.assertIn(">ready to check</span>", col)
        self.assertNotIn("re-open and check", col)

    def test_cards_have_one_primary_action_and_move_between_columns(self):
        self.pick("ready_to_review")
        self.pick("selected")
        self.put((AppStatus.INTERVIEW, {}))
        html = self.get("/applications?fragment=1")[1]
        ready = re.search(r'<section class="bcol bk-ready".*?</section>', html, re.S).group(0)
        self.assertRegex(ready, r'class="btn primary bprimary" href="/review/[0-9a-f]{8}\?back=applications">Check and send')
        picked = re.search(r'<section class="bcol bk-picked".*?</section>', html, re.S).group(0)
        self.assertIn("js-startnow", picked)
        self.assertIn("js-cancel", picked)
        sent = re.search(r'<section class="bcol bk-sent".*?</section>', html, re.S).group(0)
        self.assertRegex(sent, r'href="/applications\?tab=sent#app-[0-9a-f]{8}">View')
        self.assertIn('<span class="otag o-interview">Interview</span>', sent)

    def test_selection_only_and_queue_only_ready_items_land_in_ready_to_check(self):
        j1 = self.pick("ready_to_review")  # a pick row only
        j2 = self.add_job()  # a queue row only
        self.db.set_queue(j2.job_id, "ready_to_review")
        html = self.get("/applications?fragment=1")[1]
        ready = re.search(r'<section class="bcol bk-ready".*?</section>', html, re.S).group(0)
        self.assertEqual(ready.count('<li class="bcard bc-ready"'), 2)
        self.assertIn('<span class="bn">2</span>', ready)
        self.assertEqual(len(board.review_rows(self.db)), 2)  # the Home / Needs you number
        self.assertEqual(board.counts(self.db, 0)["queue"], 2)  # the nav badge counts the same in-progress items
        self.assertEqual(j1.job_id in {r["job_id"] for r in board.queue_rows(self.db)}, True)

    def test_fragment_returns_board_and_list_body_only(self):
        self.put((AppStatus.INTERVIEW, {}))
        frag = self.get("/applications?fragment=1")[1]
        self.assertNotIn("<html", frag)
        self.assertIn('class="kview"', frag)
        self.assertIn('class="lview"', frag)
        self.assertIn("After you apply", frag)
        self.assertIn('href="/applications?tab=sent', frag)
        self.assertNotIn('id="sentsec"', frag)  # the polled body never wipes the Sent list's search or stage controls

    def test_closed_row_under_the_board(self):
        self.put((AppStatus.APPLIED, {}), (AppStatus.REJECTED, {}), (AppStatus.WITHDRAWN, {}))
        html = self.get("/applications")[1]
        self.assertIn('<details class="bclosed">', html)
        self.assertIn("Employer said no 1 · Withdrawn 1", html)

    def test_sent_column_caps_at_four_cards(self):
        for i in range(7):
            self.db.upsert_application(_app(i, AppStatus.APPLIED, days=i + 1))
        col = re.search(r'<section class="bcol bk-sent".*?</section>', self.get("/applications")[1], re.S).group(0)
        self.assertEqual(col.count('<li class="bcard bc-sent"'), 4)
        self.assertEqual(col.count('<li hidden class="bcard xtra bc-sent"'), 3)
        self.assertIn("+ 3 more", col)

    def test_manual_tag_and_email_marks(self):
        self.put((AppStatus.APPLIED, {}))
        self.db.conn.execute("UPDATE applications SET source='manual'")
        self.db.conn.commit()
        self.assertIn('<span class="mtag">Manual</span>', self.get("/applications")[1])
        rows = outcomes.list_applications(self.db)
        rows[0]["confirmed_by_email"] = True
        from job_applier.web import pages_apps
        self.assertIn("Confirmed by email", pages_apps.kanban([], [], rows, {}))
        self.assertNotIn("Confirmed by email", self.get("/applications")[1])
        self.assertNotIn("No confirmation yet", self.get("/applications")[1])

    def test_day_one(self):
        html = self.get("/applications")[1]
        self.assertIn("Nothing in progress yet", html)
        self.assertIn("Nothing sent yet", html)
        self.assertNotIn('data-col=', html)
        self.assertNotIn("heard back", html)

    def test_toggle_markup_and_storage_key(self):
        html = self.get("/applications")[1]
        self.assertIn('data-view="list"', html)
        self.assertIn("apps.js", html)
        js = self.request("GET", "/static/apps.js")[2].decode()
        self.assertIn("ja.appsView", js)


class ListAndSentTests(AppsBase):
    def setUp(self):
        super().setUp()
        self.put((AppStatus.APPLIED, {"company": "Acme"}), (AppStatus.ASSESSMENT, {}), (AppStatus.INTERVIEW, {}),
                 (AppStatus.OFFER, {}), (AppStatus.REJECTED, {}), (AppStatus.WITHDRAWN, {}))
        self.db.conn.execute("UPDATE applications SET next_action_date='2000-01-01' WHERE application_id='app-0'")
        self.db.conn.execute("UPDATE applications SET source='manual' WHERE application_id='app-1'")
        self.db.conn.commit()

    def test_tab_sent_is_a_deep_link_to_the_list(self):
        html = self.get("/applications?tab=sent")[1]
        self.assertIn('id="appsroot" data-view="list" data-force="1"', html)
        self.assertIn('id="sentsec"', html)
        self.assertIn('id="app-', html)  # rows can be linked to (#app-<ref>)
        self.assertIn('data-view="list" data-force', self.get("/applications?stage=offer")[1])

    def test_old_sent_features_kept(self):
        h = self.get("/applications?tab=sent")[1]
        for needle in ('id="hsearch"', 'data-hstage="interview"', 'class="stagesel st-interview"', 'aria-label="Stage for Acme"',
                       "applied.js", 'data-hstage="rejected"', 'data-due="1"'):
            self.assertIn(needle, h)

    def test_filter_chips_and_manual_tag(self):
        h = self.get("/applications?tab=sent")[1]
        self.assertRegex(h, r'data-hflt="due"[^>]*>Needs follow-up <span class="n" data-hn="due">1</span>')
        self.assertNotIn("From email", h)
        self.assertIn('<span class="mtag">Manual</span>', h)

    def test_from_email_chip_when_present(self):
        rows = outcomes.list_applications(self.db)
        rows[0]["confirmed_by_email"] = True
        h = outcomes.sent_section(rows)
        self.assertIn("From email", h)
        self.assertIn("Confirmed by email", h)

    def test_no_percent_under_thirty(self):
        h = self.get("/applications?tab=sent")[1]
        self.assertNotRegex(h, r"<b>\d+%</b>")
        self.assertNotIn("heard back", h)
        for i in range(10, 40):
            self.db.upsert_application(_app(i, AppStatus.INTERVIEW if i % 2 else AppStatus.APPLIED))
        self.assertIn("heard back", self.get("/applications?tab=sent")[1])

    def test_add_form_markup_and_path(self):
        h = self.get("/applications")[1]
        part = h.split('id="addpanel"')[1].split("</form>")[0]
        for name in ("company", "title", "url", "date"):
            self.assertIn(f'name="{name}"', part)
        self.assertEqual(part.count("<label>"), 4)
        self.assertIn(f'value="{date.today().isoformat()}"', part)
        self.assertIn("/api/applications/add", self.request("GET", "/static/applied.js")[2].decode())

    def test_packet_file_links(self):
        from job_applier.web import review
        job = self.add_job()
        self.db.upsert_application(Application(application_id="app-z", job_id=job.job_id, company="Zed", role="Dev",
                                               status=AppStatus.APPLIED, date_applied=date.today().isoformat()))
        folder = review.packet_folder(self.settings, self.db.get_job(job.job_id), "Zed")
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "resume.pdf").write_bytes(b"%PDF-1.4 demo")
        self.assertRegex(self.get("/applications?tab=sent")[1], r'href="/review/[0-9a-f]{8}/file/resume\.pdf"')


class CardActionTests(unittest.TestCase):
    def test_every_status_and_reason_maps_to_a_label_and_a_target(self):
        rows = [{"ref": "abcd1234", "status": s} for s in ("selected", "tailoring", "filling", "ready_to_review", "submitted")]
        rows += [{"ref": "abcd1234", "status": "needs_you", "text": "x", "needs_kind": nk} for nk in
                 ("sign_in_needed", "sign_in_failed", "create_account_confirm", "email_code", "consent_boxes")]
        rows += [{"ref": "abcd1234", "status": "needs_you", "text": t, "reason": rs} for t, rs in
                 (("2 questions only you can answer", "needs_input"), ("x", "captcha"), ("x", "consent"), ("x", "verify"),
                  ("Sign in to Acme", "login"), ("x", ""))]
        rows += [{"ref": "abcd1234", "status": "needs_you", "text": "x", "lost": True, "kind": k} for k in ("noform", "")]
        rows += [{"ref": "abcd1234", "status": "filling", "needs_reopen": True}, {"ref": "abcd1234", "status": "ready_to_review", "needs_reopen": True}]
        for r in rows:
            ca = board.card_action(r)
            self.assertTrue(ca["label"], r)
            self.assertTrue(bool(ca["href"]) != bool(ca["act"]), r)  # exactly one of a link or a button hook
        self.assertEqual(board.card_action({"ref": "a", "status": "selected", "ahead": 2})["note"], "Starts after 2 others")
        self.assertEqual(board.card_action({"ref": "a", "text": "x", "reason": "captcha"})["label"], "Solve on the Mac")
        self.assertEqual(board.card_action({"ref": "a", "text": "x", "lost": True, "kind": "noform"})["secondary"][0]["label"], "Dismiss")
        self.assertTrue(board.card_action({"ref": "a", "status": "submitted"}, "sent")["href"].endswith("#app-a"))
        self.assertEqual(board.card_action({"ref": "a", "status": "submitted", "email_suggestion": "interview invite"}, "sent")["label"],
                         "Confirm: interview invite")
        self.assertEqual(board.card_action({"ref": "a", "email_configured": True, "no_confirmation": True}, "sent")["label"], "Add confirmation")


if __name__ == "__main__":
    unittest.main()


class BackParamTests(unittest.TestCase):
    def test_back_param_is_a_fixed_list_and_rewrites_the_backlink(self):
        from pathlib import Path
        from job_applier.web import board
        js = (Path(board.__file__).parent / "static" / "ui.js").read_text()
        self.assertIn('applications: ["/applications", "Back to Applications"]', js)
        self.assertIn('home: ["/", "Back to Home"]', js)
        self.assertIn('a.backlink', js)
        self.assertIn("?back=applications", board.card_action({"ref": "abcd1234", "status": "ready_to_review"})["href"])
