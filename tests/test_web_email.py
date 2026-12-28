"""P4: routes, Needs/Settings rendering and the nav badge with and without email. Fixture data only."""
import json
import os
import unittest
from unittest import mock

from job_applier.mailtrack import apply
from job_applier.models import Application, AppStatus

from .test_mail_apply import ENV, FEED, NOW, Opener
from .webtest_util import WebBase


class WebEmailTests(WebBase):
    def setUp(self):
        super().setUp()
        self.token, self.csrf = self.pair()
        for aid, co, role in (("q1", "Quillon Labs", "Data Engineer"), ("b1", "Brindle Co", "Web Developer"),
                              ("z1", "Zephyr Works", "Backend Engineer")):
            self.db.upsert_application(Application(application_id=aid, job_id=aid, company=co, role=role,
                                                   status=AppStatus.APPLIED, date_applied="2020-01-01"))
        apply.run_sync(self.db, ENV, Opener(FEED), NOW)

    def page(self, path):
        return self.request("GET", path, cookie=self.token)[2].decode()

    def post(self, path, csrf=True):
        return self.api(path, {}, self.token, self.csrf if csrf else None)

    def test_needs_lists_email_asks_and_badge_matches(self):
        h = self.page("/needs")
        self.assertIn("Email asks you", h)
        self.assertIn("js-email-confirm", h)
        self.assertIn("email.js", h)
        self.assertIn("<span class=nbig>3</span>", h)  # a2, a3, a4: interview, test, rejection
        self.assertEqual(h.count("js-email-confirm"), 3)
        self.assertRegex(h, r'<span class="badge ?">3</span>')  # the nav badge says the same

    def test_routes_need_csrf_and_move_only_on_confirm(self):
        p = "/api/mail/a2/confirm"
        self.assertEqual(self.post(p, csrf=False)[0], 403)
        self.assertEqual(self.db.get_application("q1").status.value, "applied")
        st, out = self.post(p)
        self.assertEqual((st, out["ok"]), (200, True))
        self.assertEqual(self.db.get_application("q1").status.value, "interview")
        self.assertEqual(self.post("/api/mail/a2/undo")[0], 200)
        self.assertEqual(self.db.get_application("q1").status.value, "applied")
        self.assertEqual(self.post("/api/mail/a3/not-this")[0], 200)
        self.assertEqual(self.post("/api/mail/a3/not-this")[0], 409)

    def test_sync_route_not_configured_and_never_echoes_secrets(self):
        with mock.patch.dict(os.environ, {}):
            os.environ.pop("MAILTRACK_URL", None)
            st, out = self.post("/api/mail/sync")
        self.assertEqual((st, out["ok"]), (409, False))
        self.assertEqual(self.post("/api/mail/sync", csrf=False)[0], 403)
        with mock.patch.dict(os.environ, ENV), mock.patch.object(apply, "run_sync", return_value={"ok": True}):
            st, out = self.post("/api/mail/sync")
        self.assertEqual(st, 200)
        self.assertNotIn("tok-secret", json.dumps(out))
        self.assertNotIn("script.example.com", json.dumps(out))

    def test_home_inbox_tile_and_sent_cards(self):
        with mock.patch.dict(os.environ, ENV):
            h = self.page("/")
            sent = self.page("/applications?tab=sent")
            board = self.page("/applications")
        self.assertIn("to confirm", h)
        self.assertNotIn("Email not connected", h)
        self.assertIn("No confirmation yet", sent + board)
        self.assertIn("js-mailconfirm", board)
        with mock.patch.dict(os.environ, {}):
            os.environ.pop("MAILTRACK_URL", None)
            self.assertIn("Email not connected", self.page("/"))

    def test_settings_with_and_without_email(self):
        with mock.patch.dict(os.environ, {}):
            os.environ.pop("MAILTRACK_URL", None)
            h = self.page("/settings")
        self.assertIn("Not connected", h)
        self.assertIn("jobtrack", h)
        with mock.patch.dict(os.environ, ENV):
            h = self.page("/settings")
        self.assertIn("Sync now", h)
        self.assertNotIn("tok-secret", h)
        self.assertNotIn("script.example.com", h)


if __name__ == "__main__":
    unittest.main()
