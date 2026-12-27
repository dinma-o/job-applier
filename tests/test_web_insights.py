"""Insights page: cards render from made-up data, day-one state, no percentages before 30 sent, n on every card."""

from __future__ import annotations

import json
import re
import unittest
from datetime import date, datetime, timedelta, timezone

from job_applier.models import AppStatus, Application, Stage
from job_applier.web import pages_insights as pi

from .webtest_util import WebBase


def _sj(reqs):
    return json.dumps({"assessment": {"requirements": reqs}})


def _req(text, status, dealbreaker=False):
    return {"requirement": text, "required": True, "status": status, "dealbreaker": dealbreaker}


class InsightsBase(WebBase):
    def setUp(self):
        super().setUp()
        self.token, self.csrf = self.pair()

    def scored(self, title, tier, reqs, closes=""):
        j = self.add_job(title, stage=Stage.SCORED)
        self.db.conn.execute("UPDATE jobs SET tier=?, match_pct=?, score_json=?, closes_at=? WHERE job_id=?",
                             (tier, 0.5, _sj(reqs), closes, j.job_id))
        self.db.conn.commit()
        return j

    def page(self) -> str:
        st, _, body = self.request("GET", "/insights", cookie=self.token)
        self.assertEqual(st, 200)
        return body.decode()

    def add_apps(self, n, status=AppStatus.APPLIED):
        for i in range(n):
            self.db.conn.execute(
                "INSERT INTO applications (application_id, job_id, company, role, date_applied, status) VALUES (?,?,?,?,?,?)",
                (f"app{i}", f"job{i}", "Acme", "Engineer", date.today().isoformat(), status.value))
        self.db.conn.commit()


def visible_text(html: str) -> str:
    t = re.sub(r"<script.*?</script>|<style.*?</style>", "", html, flags=re.S)
    t = re.sub(r' style="[^"]*"', "", t)  # chart heights are inline percentages, not numbers shown to the owner
    return re.sub(r"<[^>]+>", " ", t)


class DayOneTests(InsightsBase):
    def test_empty_state_has_honest_lines_and_no_percentages(self):
        html = self.page()
        text = visible_text(html)
        for card in ("apply", "near", "unlock", "filters", "week", "coverage", "open", "outcomes"):
            self.assertIn(f'class="in-card in-{card}"', html)
        self.assertIn("0</b> of 5 sent this week", html)
        self.assertIn("Outcomes show once you have sent applications", text)
        self.assertIn("No Strong roles are open right now", text)
        self.assertIn("Not enough scored roles to compare yet (need 20; have 0)", text)
        self.assertIn("No fetch has run yet", text)
        self.assertIn("No roles have closed yet", text)
        self.assertNotRegex(text, r"\d\s*%")

    def test_weekly_target_comes_from_settings(self):
        self.settings.web.weekly_target = 8
        self.assertIn("of 8 sent this week", self.page())


class CardTests(InsightsBase):
    def test_apply_card_orders_by_closing_and_skips_picked_and_hidden(self):
        soon = (date.today() + timedelta(days=3)).isoformat()
        late = self.scored("Backend Engineer", "fit", [], closes="")
        urgent = self.scored("Platform Engineer", "fit", [], closes=soon)
        picked = self.scored("Tools Engineer", "fit", [])
        hidden = self.scored("Data Engineer", "fit", [])
        self.db.select_job(picked.job_id)
        self.db.conn.execute("INSERT INTO hidden_jobs (job_id, hidden_at) VALUES (?, 'x')", (hidden.job_id,))
        self.db.conn.commit()
        d = pi.data_apply(self.db, date.today())
        self.assertEqual([r["job_id"] for r in d["rows"]], [urgent.job_id, late.job_id])
        self.assertTrue(d["rows"][0]["closing"])
        html = self.page()
        self.assertIn("Platform Engineer", html)
        self.assertNotIn("Tools Engineer", html)
        self.assertIn('class="primary js-pick"', html)
        self.assertIn("showing 2 of 2 Strong roles not yet picked", html)

    def test_near_miss_names_the_one_gap_and_skips_dealbreakers(self):
        self.scored("API Engineer", "stretch", [_req("Experience with Kafka streaming", "gap"), _req("Python", "met")])
        self.scored("Infra Engineer", "stretch", [_req("Kafka", "gap"), _req("Go", "gap")])
        self.scored("Cleared Engineer", "stretch", [_req("Top secret clearance", "gap", dealbreaker=True)])
        html = self.page()
        self.assertIn("Gap: Experience with Kafka streaming", html)
        self.assertEqual(html.count("Gap: "), 1)
        self.assertIn("1 of 3 Stretch roles have exactly one gap", html)

    def test_unlock_needs_twenty_scored_then_ranks_skills_and_names_verbs(self):
        for i in range(12):
            self.scored(f"Engineer {i}", "stretch", [_req("Docker experience", "gap"), _req("Python", "met")])
        for i in range(3):
            self.scored(f"Dev {i}", "skip", [_req("Terraform", "partial")])
        self.assertIn("have 15", visible_text(self.page()))
        for i in range(5):
            self.scored(f"Fit {i}", "fit", [])
        scored = pi.scored_roles(self.db)
        from job_applier import skills
        d = pi.data_unlock(self.db, scored, skills.load_taxonomy())
        self.assertEqual([(r["name"], r["n"]) for r in d["rows"]], [("Docker", 12), ("Terraform", 3)])
        self.assertEqual(d["rows"][0]["verb"], "Learn Docker")
        html = self.page()
        self.assertIn("Learn Docker", html)
        self.assertIn("12 roles", html)
        self.assertIn("of 20 scored roles", html)

    def test_unlock_uses_profile_skills_for_the_resume_verb(self):
        for i in range(20):
            self.scored(f"Engineer {i}", "stretch", [_req("Docker", "gap")])
        from job_applier import skills
        from job_applier.models import Profile
        skills.refresh(self.db, tax=skills.load_taxonomy(), profile=Profile(name="Alex", skills={"tools": ["Docker"]}), resume_tex="")
        self.assertIn("Add Docker to your resume if true", self.page())

    def test_filters_card_uses_plain_words_and_omits_title_not_included(self):
        for code, n in (("YEARS_OVER_3", 3), ("NON_CANADA", 2), ("TITLE_NOT_INCLUDED", 9)):
            for _ in range(n):
                j = self.add_job("X", stage=Stage.FILTERED_OUT)
                self.db.conn.execute("UPDATE jobs SET filter_code=? WHERE job_id=?", (code, j.job_id))
        self.db.conn.commit()
        html = self.page()
        self.assertIn("Asks for more than 3 years", html)
        self.assertIn("Not in Canada", html)
        self.assertNotIn("TITLE_NOT_INCLUDED", html)
        self.assertIn("5 open roles filtered for these reasons", html)
        self.assertIn('href="/discover?view=filtered"', html)

    def test_week_grid_links_go_to_discover_not_the_board_list(self):
        html = self.page()
        self.assertIn('href="/discover?day=', html)
        self.assertNotIn('<button type="button" class="cc', html)
        self.assertIn("/applications?tab=sent&stage=", html)

    def test_time_to_close_hides_small_samples(self):
        old = (datetime.now(timezone.utc) - timedelta(days=10)).isoformat()
        for i in range(10):
            j = self.add_job("Closed", stage=Stage.PASSED_FILTER)
            self.db.conn.execute("UPDATE jobs SET first_seen=?, closed_at=?, source='workday' WHERE job_id=?",
                                 (old, (datetime.now(timezone.utc) - timedelta(days=6)).isoformat(), j.job_id))
        j = self.add_job("Closed too", stage=Stage.PASSED_FILTER)
        self.db.conn.execute("UPDATE jobs SET first_seen=?, closed_at=?, source='ashby' WHERE job_id=?", (old, old, j.job_id))
        self.db.conn.commit()
        html = self.page()
        self.assertIn("Workday (n = 10)", html)
        self.assertIn("4 days", html)
        self.assertNotIn("Ashby (n", html)
        self.assertIn("11 closed roles; based on", html)


class OutcomeTests(InsightsBase):
    def test_under_thirty_sent_shows_counts_and_no_rate(self):
        self.add_apps(3)
        text = visible_text(self.page())
        self.assertIn("Rates show from 30 sent (3 so far)", text)
        self.assertNotIn("Heard back", text)
        self.assertNotRegex(text, r"\d\s*%")
        self.assertIn("3 sent", text)
        self.assertNotIn("Outcomes show once", text)

    def test_rates_appear_from_thirty_sent(self):
        self.add_apps(30)
        self.db.conn.execute("UPDATE applications SET status='interview' WHERE application_id IN ('app0','app1','app2')")
        self.db.conn.commit()
        text = visible_text(self.page())
        self.assertIn("Heard back: 3 of 30 (10%)", text)

    def test_stage_ever_reached_counts_through_events(self):
        self.add_apps(2)
        self.db.conn.execute("UPDATE applications SET status='rejected' WHERE application_id='app0'")
        self.db.conn.execute("INSERT INTO application_events (application_id, at, from_status, to_status, source) "
                             "VALUES ('app0', 'x', 'applied', 'interview', 'web')")
        self.db.conn.commit()
        d = pi.data_outcomes(self.db, date.today())
        self.assertEqual((d["sent"], d["heard"], d["interview"], d["no"]), (2, 1, 1, 1))

    def test_sent_this_week_counts_toward_the_target(self):
        self.add_apps(2)
        self.assertIn("2</b> of 5 sent this week", self.page())


if __name__ == "__main__":
    unittest.main()
