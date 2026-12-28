"""Settings (/settings) and Profile (/profile, view-only) pages. All data here is fictional."""

from __future__ import annotations

import json
import re
import unittest
from unittest import mock

from job_applier.models import Company, Criteria
from job_applier.web import board, pages_settings

from .webtest_util import WebBase

PROFILE = '''
name = "Robin Testcase"
email = "robin@example.com"
phone = "+1-555-0100"
location = "Springfield, ON"
summary = "A fictional tester."
[links]
github = "https://github.com/example-robin"
[skills]
languages = ["Python", "SQL"]
tools = ["Git"]
[fixed_answers]
work_authorization = "Authorized to work in Canada"
sponsorship_required = "No"
salary_expectation = "Flexible"
gpa = "3.5"
[[experiences]]
id = "uni"
kind = "education"
title = "BSc Testing"
org = "Example University"
start = "2022-09"
end = "2026-04"
[[experiences]]
id = "job1"
kind = "work"
title = "QA Intern"
org = "Fakeco"
start = "2025-05"
end = "2025-08"
  [[experiences.bullets]]
  id = "job1-1"
  text = "Wrote forty test cases."
'''


class SettingsTests(WebBase):
    criteria = Criteria(title_include=["qa", "tester"], title_exclude=["senior"], locations_include=["Toronto"], max_required_years=3)

    def setUp(self):
        super().setUp()
        self.token, self.csrf = self.pair()

    def get(self, path="/settings"):
        st, _, body = self.request("GET", path, cookie=self.token)
        return st, body.decode()

    def test_devices_section_and_signout_all(self):
        st, html = self.get()
        self.assertEqual(st, 200)
        self.assertIn('id="devices"', html)
        self.assertIn('id="signoutall"', html)
        self.assertIn('id="msg"', html)
        self.assertIn("Pair a phone", html)
        self.assertIn('<time class="lt" datetime="', html)
        st, _, data = self.request("POST", "/api/devices/revoke-all", json_body={}, cookie=self.token, csrf=self.csrf)
        self.assertTrue(json.loads(data)["ok"])

    def test_devices_url_redirects_to_settings(self):
        st, hd, _ = self.request("GET", "/devices", cookie=self.token)
        self.assertEqual(st, 303)
        self.assertTrue(hd["location"].endswith("/settings#devices"))

    def test_section_nav_links_every_section(self):
        _, html = self.get()
        for k in ("devices", "integrations", "preferences", "filters", "companies"):
            self.assertIn(f'href="#{k}"', html)
            self.assertIn(f'id="{k}"', html)

    def test_email_not_connected_by_default_and_never_prints_env_values(self):
        self.assertIsNone(pages_settings.email_status(None))
        with mock.patch.dict("os.environ", {"MAILTRACK_URL": "https://secret.example/exec", "MAILTRACK_TOKEN": "tok-abc-123"}):
            _, html = self.get()
        self.assertIn("Connected", html)  # P4: MAILTRACK_URL in the environment means connected (card fills from apply.email_status)
        self.assertIn("Sync now", html)
        self.assertNotIn("secret.example", html)
        self.assertNotIn("tok-abc-123", html)
        with mock.patch.dict("os.environ", {}, clear=False) as env:
            env.pop("MAILTRACK_URL", None)
            env.pop("MAILTRACK_TOKEN", None)
            _, html = self.get()
        self.assertIn("Not connected", html)
        self.assertIn("jobtrack", html)
        self.assertIn("MAILTRACK_TOKEN is not set", html)

    def test_email_connected_branch_renders_fake_status(self):
        fake = {"heartbeat_age_hours": 5.2, "last_sync": "2026-12-20T09:00:00+00:00", "items": 12}
        with mock.patch.object(pages_settings, "email_status", return_value=fake):
            _, html = self.get()
        self.assertIn("Connected", html)
        self.assertIn("heartbeat 5 hours ago", html)
        self.assertIn("12 items", html)
        self.assertNotIn("Not connected", html)
        stale = dict(fake, heartbeat_age_hours=100)
        with mock.patch.object(pages_settings, "email_status", return_value=stale):
            _, html = self.get()
        self.assertIn("Heartbeat is stale", html)

    def test_phone_access_shows_host_only(self):
        _, html = self.get()
        self.assertIn("Not set", html)
        self.settings.web.app_url = "https://mac.tailnet.ts.net/path?token=zzz"
        _, html = self.get()
        self.assertIn("mac.tailnet.ts.net", html)
        self.assertNotIn("token=zzz", html)

    def test_keychain_and_llm_cards(self):
        (self.data / "sessions").mkdir(parents=True)
        (self.data / "sessions" / "vault-index.json").write_text(json.dumps({"accounts": {"a.example": {"email": "x@example.com"}, "b.example": {}}}))
        self.settings.llm.requests_per_day = 200
        _, html = self.get()
        self.assertIn("2 sites with a saved login", html)
        self.assertNotIn("x@example.com", html)
        self.assertIn("200 calls", html)
        self.settings.accounts.keychain_signin = False
        _, html = self.get()
        self.assertIn(">Off<", html)

    def test_preferences_text_from_config(self):
        self.settings.web.weekly_target = 7
        self.settings.web.followup_days = 10
        _, html = self.get()
        self.assertIn("7 applications a week", html)
        self.assertIn("10 days", html)
        self.assertIn("config/settings.toml", html)
        self.settings.web.weekly_target = 1
        self.assertIn("1 application a week", self.get()[1])

    def test_filters_summary_and_link(self):
        _, html = self.get()
        self.assertIn("Title keywords", html)
        self.assertIn(">qa<", html)
        self.assertIn(">senior<", html)
        self.assertIn(">Toronto<", html)
        self.assertIn("3 years", html)
        self.assertIn('href="/discover?view=filtered"', html)

    def test_companies_counts_and_links(self):
        self.db.upsert_company(Company(company_id="old", name="Old Co", active=False))
        _, html = self.get()
        self.assertIn("2 tracked", html)
        self.assertIn("1 active", html)
        self.assertIn("0 manual-only", html)
        self.assertIn("0 suggestions", html)
        self.assertNotIn('class="st-dot"', html)
        for href in ("/companies/add", "/suggestions", "/manual"):
            self.assertIn(f'href="{href}"', html)

    def test_pending_suggestions_show_pink_dot_and_manual_count(self):
        self.db.conn.execute("INSERT INTO lead_suggestions (name_key, name, suggested_at) VALUES ('pendingco','Pendingco','2026-01-01')")
        self.db.conn.commit()
        (self.root / "data").mkdir(exist_ok=True)
        (self.root / "data" / "manual_only.csv").write_text("company,website,note\nMailco,https://mail.example,email only\n")
        _, html = self.get()
        self.assertIn("1 suggestion<", html)
        self.assertIn('class="st-dot"', html)
        self.assertIn("1 manual-only", html)

    def test_companies_lists_need_a_link_rows_with_the_fix_action(self):
        fake = {"need_link": [{"id": "zed", "name": "Zed Corp", "reason": "No careers page found", "kind": "need_link"},
                              {"id": "acme", "name": "Acme <b>", "reason": "Page moved", "kind": "need_link"}]}
        real = board.checks_view

        def view(db, data_dir, now=None):
            return dict(real(db, data_dir, now), need_link=fake["need_link"])
        with mock.patch.object(board, "checks_view", view):
            _, html = self.get()
        self.assertIn("Companies · 2 need a link", html)
        self.assertIn('id="companies"', html)
        self.assertIn("Need a new link · 2", html)
        self.assertIn('data-fix', html)
        self.assertIn('data-exit="snooze"', html)
        self.assertIn("Acme &lt;b&gt;", html)
        self.assertLess(html.index("Acme"), html.index("Zed Corp"))
        _, html = self.get()
        self.assertNotIn("need a link", html)
        self.assertNotIn("data-fix", html)

    def test_banner_see_which_points_at_settings_companies(self):
        from job_applier.web import views
        ch = {"state": "red", "today": True, "day": "today", "outage": False, "checked": 3, "total": 9}
        self.assertIn('href="/needs#unchecked">See which', views._banner(ch))  # a stopped check: the unchecked list
        amber = {"state": "amber", "today": True, "day": "today", "unread": 2, "retry_n": 0, "run_link_n": 2, "wait_n": 0}
        self.assertIn('href="/settings#companies">See which', views._banner(amber))  # only links to give: Settings
        amber["retry_n"] = 1
        self.assertIn('href="/needs#unchecked">See which', views._banner(amber))


class ProfileTests(WebBase):
    def setUp(self):
        super().setUp()
        self.token, _ = self.pair()

    def write_profile(self, text=PROFILE):
        (self.root / "config").mkdir(exist_ok=True)
        (self.root / "config" / "profile.toml").write_text(text)

    def get(self):
        st, _, body = self.request("GET", "/profile", cookie=self.token)
        self.assertEqual(st, 200)
        return body.decode()

    def test_missing_profile_file_is_an_honest_empty_state(self):
        html = self.get()
        self.assertIn("No profile yet", html)
        self.assertIn("Read-only", html)
        self.assertNotIn("<form", html)

    def test_unreadable_profile_does_not_echo_content(self):
        self.write_profile('name = "Robin Testcase"\nthis is not toml')
        html = self.get()
        self.assertIn("could not be read", html)
        self.assertNotIn("Robin Testcase", html)

    def test_renders_fake_profile_sections(self):
        self.write_profile()
        html = self.get()
        for text in ("Robin Testcase", "robin@example.com", "Springfield, ON", "BSc Testing", "Example University",
                     "Authorized to work in Canada", "Flexible", "github.com/example-robin", "QA Intern", "Wrote forty test cases.",
                     "Python", "Read-only. Edit config/profile.toml on the Mac"):
            self.assertIn(text, html)
        for k in ("education", "authorization", "salary", "basics", "experience", "skills", "resumes", "answers"):
            self.assertIn(f'id="{k}"', html)
        self.assertLess(html.index('id="education"'), html.index('id="authorization"'))
        self.assertLess(html.index('id="authorization"'), html.index('id="salary"'))
        self.assertLess(html.index('id="salary"'), html.index('id="basics"'))
        self.assertIn("No tailored resumes yet", html)

    def test_completeness_counts(self):
        self.write_profile()
        self.assertIn("8 of 8 needed for forms", self.get())
        self.write_profile(PROFILE.replace('phone = "+1-555-0100"\n', "").replace('gpa = "3.5"\n', ""))
        html = self.get()
        self.assertIn("6 of 8 needed for forms", html)
        self.assertIn("Missing: Phone, GPA", html)
        self.assertIn("Missing — add it in config/profile.toml", html)

    def test_meter_and_sections_agree_about_optional_fields(self):
        self.write_profile(PROFILE.replace('salary_expectation = "Flexible"\n', ""))
        html = self.get()
        self.assertIn("8 of 8 needed for forms", html)
        salary = html[html.index('id="salary"'):html.index('id="basics"')]
        self.assertIn("Optional, not set", salary)
        self.assertNotIn("Missing", salary)  # not one of the 8, so never a warning
        self.write_profile(PROFILE.replace('work_authorization = "Authorized to work in Canada"\n', ""))
        html = self.get()
        self.assertIn("7 of 8 needed for forms", html)
        auth = html[html.index('id="authorization"'):html.index('id="salary"')]
        self.assertIn("Missing — add it in config/profile.toml", auth)  # one of the 8: warned, and the meter says so

    def test_answer_bank_list_is_read_only_and_searchable(self):
        self.write_profile()
        (self.root / "config" / "answer_bank.csv").write_text(
            "question_pattern,answer,category,approved,last_used,source_job,scope\n"
            "Are you authorized to work?,Yes,,yes,,,\n"
            'Why us?,Because <b>x</b>,,no,,j1,fakeco\n')
        html = self.get()
        self.assertIn("2 answers", html)
        self.assertIn("Are you authorized to work?", html)
        self.assertIn("Because &lt;b&gt;x&lt;/b&gt;", html)
        self.assertIn("Learned", html)
        self.assertIn("Not approved", html)
        self.assertIn('id="bank-q"', html)
        self.assertIn("profile.js", html)

    def test_no_editing_controls(self):
        self.write_profile()
        html = self.get()
        html = html[html.index("<main"):html.index("</main>")]  # the page itself, not the app shell
        self.assertNotIn("<form", html)
        self.assertNotIn("<textarea", html)
        self.assertNotIn("<select", html)
        self.assertNotIn("<button", html)
        self.assertIsNone(re.search(r'<input type="(text|email|tel|password|checkbox)"', html))
        self.assertEqual(len(re.findall(r"<input ", html)), len(re.findall(r'<input type="search"', html)))

    def test_profile_post_is_not_a_route(self):
        self.write_profile()
        st, _, _ = self.request("POST", "/api/profile", json_body={"name": "x"}, cookie=self.token, csrf="x")
        self.assertIn(st, (403, 404, 405))


if __name__ == "__main__":
    unittest.main()
