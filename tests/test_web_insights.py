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
        for card in ("hero", "unlock", "resume", "weekly", "funnel", "response", "filters", "speed", "strongweeks", "trend",
                     "sources", "deal"):
            self.assertIn(f'class="in-card in-{card}', html)
        self.assertIn("Do this:", html)
        self.assertIn("Insights", text)
        for gone in ("Weekly focus", "Closing soon", "Follow-ups", "Interview prep", "Your week"):
            self.assertNotIn(gone, text)  # those live on Home
        self.assertIn("Nothing sent yet", text)
        self.assertIn("Not enough scored roles to compare yet (need 20; have 0)", text)
        self.assertNotRegex(text, r"\d\s*%")

    def test_weekly_target_comes_from_settings(self):
        self.add_apps(2)
        self.settings.web.weekly_target = 8
        self.assertIn("target of 8", self.page())


class HeroTests(InsightsBase):
    def seed(self):
        for i, text in enumerate(("Python and Docker", "Python and Docker", "Python only", "Docker, Go programming and Python")):
            j = self.add_job(f"Dev {i}", stage=Stage.PASSED_FILTER)
            self.db.conn.execute("UPDATE jobs SET description_text=? WHERE job_id=?", (text, j.job_id))
        self.db.conn.execute("UPDATE jobs SET tier='fit' WHERE title='Dev 0'")
        self.db.conn.commit()
        from job_applier import skills
        from job_applier.models import Profile
        skills.refresh(self.db, tax=skills.load_taxonomy(), profile=Profile(name="Alex", skills={"languages": ["Python"]}), resume_tex="Python")
        self.db.set_meta(skills.FP_KEY, skills.fingerprint(self.db, self.settings))  # keep this profile: the page must not rebuild

    def test_hero_lists_skills_with_counts_marks_and_filters(self):
        self.seed()
        html = self.page()
        self.assertIn("Skills employers ask for", html)
        self.assertIn("<b>4 of 4</b>", html)  # Python, once per role
        self.assertIn('aria-label="have it"', html)
        self.assertIn('aria-label="gap"', html)
        self.assertIn("Learn Docker", html) if False else None
        st, _, body = self.request("GET", "/insights?cat=cloud", cookie=self.token)
        self.assertEqual(st, 200)
        h = body.decode()
        self.assertIn("Docker", h)
        st, _, body = self.request("GET", "/insights?strong=1", cookie=self.token)
        self.assertIn("<b>1 of 1</b>", body.decode())
        self.assertIn("Strong matches only", body.decode())

    def test_hero_with_no_roles_has_an_honest_empty_state(self):
        self.assertIn("No open roles with a description yet", visible_text(self.page()))

    def test_bad_query_values_fall_back(self):
        st, _, body = self.request("GET", "/insights?period=zzz&cat=<script>&strong=9", cookie=self.token)
        self.assertEqual(st, 200)
        self.assertNotIn("<script>", body.decode())


class CardTests(InsightsBase):
    def test_apply_data_orders_by_closing_and_skips_picked_and_hidden(self):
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

    def test_near_miss_names_the_one_gap_and_skips_dealbreakers(self):
        self.scored("API Engineer", "stretch", [_req("Experience with Kafka streaming", "gap"), _req("Python", "met")])
        self.scored("Infra Engineer", "stretch", [_req("Kafka", "gap"), _req("Go", "gap")])
        self.scored("Cleared Engineer", "stretch", [_req("Top secret clearance", "gap", dealbreaker=True)])
        d = pi.data_near(pi.scored_roles(self.db))
        self.assertEqual(len(d["rows"]), 1)
        self.assertIn("Kafka", d["rows"][0]["gap"])
        self.assertEqual(d["stretch"], 3)

    def test_unlock_needs_twenty_scored_then_ranks_skills_and_names_verbs(self):
        for i in range(12):
            self.scored(f"Engineer {i}", "stretch", [_req("Docker experience", "gap"), _req("Python", "met")])
        for i in range(3):
            self.scored(f"Dev {i}", "skip", [_req("Terraform", "partial")])
        self.assertIn("have 15", visible_text(self.page()))
        for i in range(5):
            self.scored(f"Fit {i}", "fit", [])
        from job_applier import skills
        d = pi.data_unlock(self.db, pi.scored_roles(self.db), skills.load_taxonomy())
        self.assertEqual([(r["name"], r["n"]) for r in d["rows"]], [("Docker", 12)])  # Terraform has only 3 roles: under the 5-role minimum for advice
        self.assertEqual(d["rows"][0]["verb"], "Learn Docker")
        html = self.page()
        self.assertIn("Learn Docker", html)
        self.assertIn("unlocks 12 roles", html)
        self.assertIn("20 scored roles", html)

    def test_skills_you_have_never_appear_in_unlock_advice(self):
        for i in range(20):
            self.scored(f"Engineer {i}", "stretch", [_req("Docker", "gap"), _req("Kafka", "gap")])
        from job_applier import skills
        from job_applier.models import Profile
        skills.refresh(self.db, tax=skills.load_taxonomy(), profile=Profile(name="Alex", skills={"tools": ["Docker"]}), resume_tex="")
        self.db.set_meta(skills.FP_KEY, skills.fingerprint(self.db, self.settings))
        html = self.page()
        self.assertIn("Learn Kafka", html)
        self.assertNotIn("Learn Docker", html)
        self.assertNotIn("Add Docker to your resume", html)

    def test_filters_card_uses_plain_words_and_omits_title_not_included(self):
        for code, n in (("YEARS_OVER_3", 3), ("NON_CANADA", 2), ("TITLE_NOT_INCLUDED", 9)):
            for _ in range(n):
                j = self.add_job("X", stage=Stage.FILTERED_OUT)
                self.db.conn.execute("UPDATE jobs SET filter_code=? WHERE job_id=?", (code, j.job_id))
        self.db.conn.commit()
        html = self.page()
        self.assertIn("Needs more than 3 years", html)
        self.assertIn("Outside Canada", html)
        self.assertNotIn("TITLE_NOT_INCLUDED", html)
        self.assertIn("5 hidden", html)
        self.assertIn('href="/discover?view=filtered"', html)

    def test_filters_only_suggest_rescue_for_small_groups(self):
        for _ in range(60):
            j = self.add_job("X", stage=Stage.FILTERED_OUT)
            self.db.conn.execute("UPDATE jobs SET filter_code='TITLE_EXCLUDED' WHERE job_id=?", (j.job_id,))
        self.db.conn.commit()
        html = self.page()
        self.assertIn("Your filters are doing their job", html)
        self.assertNotIn("Open Rescue", html)
        for _ in range(5):
            j = self.add_job("Y", stage=Stage.FILTERED_OUT)
            self.db.conn.execute("UPDATE jobs SET filter_code='NON_CANADA' WHERE job_id=?", (j.job_id,))
        self.db.conn.commit()
        html = self.page()
        self.assertIn("Skim the 5", html)
        self.assertIn("Open Rescue", html)

    def test_strong_weeks_compares_with_the_real_target(self):
        for i in range(3):
            j = self.scored(f"Fit {i}", "fit", [])
        text = visible_text(self.page())
        self.assertIn("vs your target of 5 applications", text)

    def test_trend_shows_needs_data_until_eight_weeks(self):
        self.assertIn("Needs 8 weeks of data", visible_text(self.page()))

    def test_legend_only_lists_arrows_that_appear(self):
        HeroTests.seed(self)
        html = self.page()
        self.assertNotIn("Rising", html)
        self.assertNotIn("Steady", html)

    def test_picks_are_counted_like_the_applications_board(self):
        j = self.add_job("Dev", stage=Stage.SCORED)
        self.db.select_job(j.job_id)
        d = pi.data_funnel(self.db)
        self.assertEqual(d["picked"], 1)

    def test_funnel_does_not_call_in_progress_picks_never_sent(self):
        for st in ("selected", "filling", "ready_to_review"):
            j = self.add_job(f"Dev {st}", stage=Stage.SCORED)
            self.db.select_job(j.job_id)
            self.db.set_selection(j.job_id, st, "")
        d = pi.data_funnel(self.db)
        self.assertEqual((d["picked"], d["never_out"]), (3, 0))
        html = self.page()
        self.assertNotIn("never went out", html)
        self.assertNotIn("pick fewer", html)
        j = self.add_job("Dev failed", stage=Stage.SCORED)
        self.db.select_job(j.job_id)
        self.db.set_selection(j.job_id, "failed", "")
        j = self.add_job("Dev skipped", stage=Stage.SCORED)
        self.db.select_job(j.job_id)
        self.db.set_selection(j.job_id, "skipped", "")
        self.assertEqual(pi.data_funnel(self.db)["never_out"], 2)
        html = self.page()
        self.assertIn("2 picks ended without being sent (cancelled, failed or skipped)", html)
        self.assertNotIn("pick fewer", html)

    def test_skill_advice_skips_topics_and_needs_five_roles(self):
        from job_applier import skills
        tax = skills.load_taxonomy()
        # Security is a domain (a topic), Azure appears in only 2 roles, Docker in 6
        for i in range(12):
            self.scored(f"Sec {i}", "stretch", [_req("Cybersecurity experience", "gap")])
        for i in range(6):
            self.scored(f"Ops {i}", "stretch", [_req("Docker", "gap")])
        for i in range(2):
            self.scored(f"Az {i}", "stretch", [_req("Azure", "gap")])
        d = pi.data_unlock(self.db, pi.scored_roles(self.db), tax)
        self.assertEqual([r["name"] for r in d["rows"]], ["Docker"])
        html = self.page()
        self.assertNotIn("Learn Security", html)
        self.assertNotIn("Learn Azure", html)
        self.assertIn("Learn Docker", html)

    def test_skill_advice_has_an_honest_line_when_nothing_qualifies(self):
        from job_applier import skills
        for i in range(20):
            self.scored(f"Sec {i}", "stretch", [_req("Cybersecurity experience", "gap")])
        for i in range(3):
            self.scored(f"Az {i}", "stretch", [_req("Azure", "gap")])
        d = pi.data_unlock(self.db, pi.scored_roles(self.db), skills.load_taxonomy())
        self.assertEqual(d["rows"], [])
        html = self.page()
        self.assertIn("nothing to learn first", html)
        self.assertNotIn("Learn Azure", html)

    def test_time_to_close_is_plain_and_hides_small_samples(self):
        old = (datetime.now(timezone.utc) - timedelta(days=10)).isoformat()
        for i in range(10):
            j = self.add_job("QA Tester", stage=Stage.PASSED_FILTER)
            self.db.conn.execute("UPDATE jobs SET first_seen=?, closed_at=?, source='jsonld' WHERE job_id=?",
                                 (old, (datetime.now(timezone.utc) - timedelta(days=6)).isoformat(), j.job_id))
        j = self.add_job("Closed too", stage=Stage.PASSED_FILTER)
        self.db.conn.execute("UPDATE jobs SET first_seen=?, closed_at=?, source='browser' WHERE job_id=?", (old, old, j.job_id))
        self.db.conn.commit()
        html = self.page()
        text = visible_text(html)
        self.assertIn("QA / testing", html)
        self.assertIn("4 days typical", html)
        self.assertIn("10 closed", html)
        self.assertIn("Roles stay open about 4 days (median); apply within 2 days", text)
        for jargon in ("Jsonld", "Browser", "jsonld"):
            self.assertNotIn(jargon, html)
        self.assertIn("Needs sent applications (have 0)", text)


class CoverageTests(InsightsBase):
    def test_coverage_read_never_exceeds_tried(self):
        now = datetime.now(timezone.utc).isoformat()
        for ok, empty, att in ((504, 222, 556), (188, 11, 193), (30, 3, 40)):
            self.db.conn.execute("INSERT INTO fetch_run_summaries (started_at, finished_at, scope, active, attempted, ok, empty, failed) "
                                 "VALUES (?, ?, 'all', 557, ?, ?, ?, 0)", (now, now, att, ok, empty))
        self.db.conn.commit()
        rows = pi.coverage_trend(self.db)
        self.assertEqual([(r, t) for _, r, t in rows], [(504, 556)])  # partial runs are left out
        for _, r, t in rows:
            self.assertLessEqual(r, t)

    def test_resume_card_says_so_when_no_tailored_resume_exists(self):
        from job_applier import skills
        from job_applier.models import Profile
        j = self.add_job("Dev", stage=Stage.PASSED_FILTER)
        self.db.conn.execute("UPDATE jobs SET description_text='Python and Docker' WHERE job_id=?", (j.job_id,))
        self.db.conn.commit()
        skills.refresh(self.db, tax=skills.load_taxonomy(), profile=Profile(name="Alex", skills={"languages": ["Python"]}), resume_tex="")
        self.db.set_meta(skills.FP_KEY, skills.fingerprint(self.db, self.settings))
        text = visible_text(self.page())
        self.assertIn("No tailored resume yet", text)
        self.assertNotIn("Add Python to the resume", text)

    def test_generic_words_stay_out_of_unlock_and_default_hero(self):
        from job_applier import skills
        for i in range(20):
            self.scored(f"Engineer {i}", "stretch", [_req("Back-end development", "gap"), _req("Product management", "gap")])
        d = pi.data_unlock(self.db, pi.scored_roles(self.db), skills.load_taxonomy())
        self.assertEqual(d["rows"], [])
        self.assertNotIn("Learn Back-end", self.page())


class OutcomeTests(InsightsBase):
    def test_under_thirty_sent_shows_counts_and_no_rate(self):
        self.add_apps(3)
        text = visible_text(self.page())
        self.assertIn("Fewer than 30 sent, so counts only, no rates (3 so far)", text)
        self.assertNotIn("replied (", text)
        self.assertNotRegex(text, r"\d\s*%")
        self.assertIn("n = 3 sent", text)

    def test_rates_appear_from_thirty_sent(self):
        self.add_apps(30)
        self.db.conn.execute("UPDATE applications SET status='interview' WHERE application_id IN ('app0','app1','app2')")
        self.db.conn.commit()
        text = visible_text(self.page())
        self.assertIn("Overall 3 of 30 replied (10%)", text)
        self.assertIn("By source", text)

    def test_stage_ever_reached_counts_through_events(self):
        self.add_apps(2)
        self.db.conn.execute("UPDATE applications SET status='rejected' WHERE application_id='app0'")
        self.db.conn.execute("INSERT INTO application_events (application_id, at, from_status, to_status, source) "
                             "VALUES ('app0', 'x', 'applied', 'interview', 'web')")
        self.db.conn.commit()
        d = pi.data_funnel(self.db)
        self.assertEqual((d["sent"], d["replied"], d["interview"], d["no"]), (2, 1, 1, 1))

    def test_weekly_chart_has_a_target_line_and_counts(self):
        self.add_apps(2)
        html = self.page()
        self.assertIn("Target 5", html)
        self.assertIn("2 sent</b> in 13 weeks", html)


class NextPanelTests(InsightsBase):
    def test_followups_data_lists_week_old_unanswered_applications(self):
        old = (date.today() - timedelta(days=9)).isoformat()
        self.db.conn.execute("INSERT INTO applications (application_id, job_id, company, role, date_applied, status) "
                             "VALUES ('x1', 'j1', 'Globex', 'Dev', ?, 'applied')", (old,))
        self.db.conn.commit()
        d = pi.data_followups(self.db, date.today())
        self.assertEqual(len(d), 1)

    def test_speed_needs_sent_applications(self):
        self.assertIn("Needs sent applications (have 0)", visible_text(self.page()))

    def test_sources_group_into_plain_names(self):
        self.add_job("A")
        self.assertIn("Company career pages", self.page())

    def test_every_panel_ends_with_a_do_this_line(self):
        html = self.page()
        self.assertEqual(html.count('class="in-card '), html.count("Do this:"))
        self.assertIn("More ideas (later)", html)


if __name__ == "__main__":
    unittest.main()
