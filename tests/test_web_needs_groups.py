"""UI reorg P1d: Needs you groups its rows (Answer questions, Sign-in, Form problems, Email asks you, Ready to check,
Other), and /live and /review carry a "Back to Needs you" link. Fake rows and fake worker only."""

from __future__ import annotations

import re
import unittest

from job_applier.web import board, pages_needs, views

from .test_web_review import ReviewBase

BASE = {"company": "Acme", "title": "Dev", "waited": 3, "text": "x", "host": "jobs.example.com"}


def app_row(ref, **kw):
    return {**BASE, "ref": ref, **kw}


QUESTION = app_row("aaaa0001", waiting=True, reason="needs_input", needs_kind="needs_input", text="2 questions only you can answer", fields=[{"id": "f1", "kind": "text", "label": "Expected salary"}])
SIGNIN = app_row("aaaa0002", waiting=True, reason="sign_in_needed", needs_kind="sign_in_needed")
CONFIRM = app_row("aaaa0003", waiting=True, reason="create_account_confirm", needs_kind="create_account_confirm")
CODE = app_row("aaaa0004", waiting=True, reason="email_code", needs_kind="email_code")
NOFORM = app_row("aaaa0005", lost=True, kind="noform", url="https://example.com/j")
STOPPED = app_row("aaaa0006", lost=True, kind="lost")
OTHER = app_row("aaaa0007", waiting=True, reason="captcha", needs_kind="captcha")
READY = [{"ref": "bbbb0001", "company": "Lumen", "title": "Analyst", "needs_reopen": False},
         {"ref": "bbbb0002", "company": "Redwood", "title": "Web", "needs_reopen": True}]
EMAIL = [{"ref": "cccc0001", "company": "Cobalt", "title": "Tester", "text": "Online test due Fri", "kind": "assessment", "message_id": "m1"},
         {"ref": "cccc0002", "company": "Fernway", "title": "Dev", "text": "Moved to interview?", "kind": "move", "message_id": "m2<x>"}]


def body(rows=(), ready=(), email=(), counts=None):
    return pages_needs.render_body(list(rows), list(ready), list(email), csrf="t", counts=counts)


def section(html, key):
    m = re.search(rf'<section class="ngrp" id="g-{key}".*?</section>', html, re.S)
    return m.group(0) if m else ""


class GroupTests(unittest.TestCase):
    def test_rows_land_in_the_right_group(self):
        h = body([QUESTION, SIGNIN, CONFIRM, CODE, NOFORM, STOPPED, OTHER])
        self.assertIn('data-ref="aaaa0001"', section(h, "questions"))
        for ref in ("aaaa0002", "aaaa0003", "aaaa0004"):
            self.assertIn(f'data-ref="{ref}"', section(h, "signin"), ref)
        self.assertIn("js-login", section(h, "signin"))
        for ref in ("aaaa0005", "aaaa0006"):
            self.assertIn(f'data-ref="{ref}"', section(h, "form"), ref)
        self.assertIn("Give the form link", section(h, "form"))
        self.assertIn("Resume", section(h, "form"))
        self.assertIn('data-ref="aaaa0007"', section(h, "other"))
        self.assertNotIn("aaaa0007", section(h, "form") + section(h, "signin") + section(h, "questions"))

    def test_ready_group_is_re_open_and_check_only_when_every_row_needs_a_reopen(self):
        both = [{**r, "needs_reopen": True} for r in READY]
        h = body(ready=both)
        self.assertRegex(section(h, "ready"), r'<h2>Re-open and check</h2><span class="nbadge">2</span>')
        self.assertIn('href="#g-ready">2 Re-open and check</a>', h)
        self.assertIn("Re-open", section(h, "ready"))
        self.assertRegex(section(body(ready=READY), "ready"), r'<h2>Ready to check</h2>')

    def test_group_order_and_counts(self):
        h = body([OTHER, NOFORM, SIGNIN, QUESTION], READY, EMAIL)
        order = [m.group(1) for m in re.finditer(r'<section class="ngrp" id="g-(\w+)"', h)]
        self.assertEqual(order, ["questions", "signin", "form", "email", "ready", "other"])
        self.assertRegex(section(h, "ready"), r'<h2>Ready to check</h2><span class="nbadge">2</span>')
        self.assertRegex(section(h, "email"), r'<span class="nbadge">2</span>')

    def test_empty_groups_hidden_and_empty_message(self):
        h = body([SIGNIN])
        self.assertIn('id="g-signin"', h)
        for key in ("questions", "form", "email", "ready", "other"):
            self.assertNotIn(f'id="g-{key}"', h)
        e = body()
        self.assertIn("Nothing needs you right now.", e)
        self.assertNotIn("<section", e)
        self.assertNotIn("Nothing needs you right now.", h)

    def test_email_group_renders_from_a_fake_list_and_escapes(self):
        h = section(body(email=EMAIL), "email")
        self.assertIn("Email asks you", h)
        self.assertIn("Online test due Fri", h)
        self.assertIn("Read the email", h)
        self.assertIn("Confirm move", h)
        self.assertIn("Not this", h)
        self.assertIn('data-message-id="m1"', h)
        self.assertIn('data-message-id="m2&lt;x&gt;"', h)
        self.assertNotIn("<x>", h)

    def test_ready_group_links_to_review(self):
        h = section(body(ready=READY), "ready")
        self.assertIn('href="/review/bbbb0001">Check and send<', h)
        self.assertIn('href="/review/bbbb0002">Re-open<', h)

    def test_kept_sections_and_hooks(self):
        counts = {"needs": 1, "needs_apps": 1, "needs_cos": 0, "suggestions": 2,
                  "checks": {"unread": 1, "link_n": 0, "state": "green", "today": True, "run_link_n": 0, "retry_n": 0, "wait_n": 0,
                             "need_link": [], "retry": [], "wait": [], "not_checked": [{"id": "c1", "name": "Zed Co", "reason": "timeout"}],
                             "read": 0, "of": 1, "running": False}}
        h = body([SIGNIN], counts=counts)
        for want in ("Add a company", "/suggestions", 'id="needsboardtoggle"', 'data-refs="aaaa0002"', 'id="msg"'):
            self.assertIn(want, h)


class HeroAndPreviewTests(unittest.TestCase):
    def test_hero_has_count_sentence_and_chip_links(self):
        h = body([QUESTION, SIGNIN], READY, EMAIL)
        self.assertIn('<span class=nbig>4</span>', h)  # blocked items (badge 2 + 2 email asks); ready is said apart
        self.assertIn("4 things are waiting on you. Do the top one first. 2 ready to check.", h)
        self.assertIn("<h1 class=\"ph\">Needs you", h)
        self.assertIn('<a class="gchip" href="#g-questions">1 Answer questions</a>', h)
        self.assertIn('<a class="gchip" href="#g-ready">2 Ready to check</a>', h)
        self.assertNotIn("nbig", body())

    def test_rows_are_cards_with_avatar_and_first_is_top(self):
        h = body([SIGNIN, NOFORM])
        self.assertEqual(h.count('class="ncard'), 2)
        self.assertEqual(h.count('class="ncard top"'), 1)
        self.assertIn('class="av c', h)
        self.assertIn("js-login", h)

    def test_preview_shows_answers_form_for_open_questions(self):
        h = body([QUESTION, SIGNIN])
        pv = re.search(r'<aside class="npreview".*?</aside>', h, re.S).group(0)
        self.assertIn('id="answers"', pv)
        self.assertIn("Expected salary", pv)
        self.assertIn('href="/live/aaaa0001">See the page<', pv)
        self.assertEqual(h.count('id="answers"'), 1)

    def test_preview_summary_for_other_items_and_none_when_empty(self):
        pv = re.search(r'<aside class="npreview".*?</aside>', body([SIGNIN]), re.S).group(0)
        self.assertIn("js-login", pv)
        self.assertIn("See the page", pv)
        self.assertIn("Check and send", re.search(r'<aside class="npreview".*?</aside>', body(ready=READY), re.S).group(0))
        self.assertNotIn("npreview", body())

    def test_add_company_moved_down_and_toggle_label(self):
        h = body([SIGNIN])
        self.assertLess(h.index('id="g-signin"'), h.index("Add a company"))
        self.assertIn("Hide Needs you on Home", h)


class LivePageBackLinks(unittest.TestCase):
    def check(self, html):
        self.assertEqual(html.count('<a class="backlink" href="/needs">Back to Needs you</a>'), 1)
        self.assertIn("/static/needs.css", html)

    def test_every_live_state(self):
        kw = dict(csrf="t", counts={})
        self.check(views.live_page("abcd1234", "Acme", "Dev", "", False, closed=True, **kw))
        self.check(views.live_page("abcd1234", "Acme", "Dev", "gone", False, lost=True, **kw))
        self.check(views.live_page("abcd1234", "Acme", "Dev", "gone", False, lost=True, viewonly=True, **kw))
        self.check(views.live_page("abcd1234", "Acme", "Dev", "", False, **kw))
        h = views.live_page("abcd1234", "Acme", "Dev", "a step", True, **kw)
        self.check(h)
        self.assertIn("pg-live", h)
        self.assertIn('<a href="/needs">Back</a>', h)  # the old bottom link stays

    def test_review_list_empty_and_full(self):
        self.check(views.review_page([], csrf="t"))
        self.check(views.review_page([{"ref": "r1", "company": "A", "title": "B"}], csrf="t"))


class RoutesTests(ReviewBase):
    def test_needs_review_and_detail_pages(self):
        j = self.add_job("Platform Engineer")
        self.run_jobs(j)
        ref = board.job_ref(j.job_id)
        needs = self.request("GET", "/needs", cookie=self.token)[2].decode()
        self.assertIn('id="g-ready"', needs)
        self.assertIn(f'href="/review/{ref}">Check and send<', needs)
        self.assertIn("Platform Engineer", needs)
        self.assertIn("/static/needs.css", needs)
        for path in ("/review", f"/review/{ref}", f"/live/{ref}"):
            h = self.request("GET", path, cookie=self.token)[2].decode()
            self.assertIn('class="backlink" href="/needs">Back to Needs you</a>', h, path)

    def test_nothing_needs_you_when_idle(self):
        needs = self.request("GET", "/needs", cookie=self.token)[2].decode()
        self.assertIn("Nothing needs you right now.", needs)
        self.assertNotIn('class="ngrp"', needs)


if __name__ == "__main__":
    unittest.main()
