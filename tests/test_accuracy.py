"""Accuracy round (A60-A63): level II, French and cyber titles, French years, Workday locations, enrich priority,
the Board's Maybe chip. Fixtures and fakes only: no network."""

from __future__ import annotations

import re
import tempfile
import tomllib
import unittest
from datetime import datetime, timezone
from pathlib import Path

from job_applier import dashboard
from job_applier.db import Database
from job_applier.fetchers.workday import WorkdayFetcher, _detail_location
from job_applier.models import AtsType, Company, Criteria, Job, Remote, Stage
from job_applier.pipeline import ingest
from job_applier.pipeline.filter import (display_location, evaluate, is_internship, is_level_ii, location_status,
                                         maybe_reason, reason_code, required_years, stretch_flags)
from job_applier.validation import from_dict
from job_applier.web import board, views

from .test_fetchers import WD_LIST_URL, FakeHttp, fixture, fixture_json, workday_company

ROOT = Path(__file__).resolve().parents[1]
NOW = datetime(2026, 12, 20, tzinfo=timezone.utc)


def crit(**kw) -> Criteria:
    data = tomllib.loads((ROOT / "config" / "criteria.toml").read_text())
    data.update(max_age_days=0, posted_on_or_after="")
    data.update(kw)
    return from_dict(Criteria, data, path="criteria")


CRIT = crit()


def job(title, *, desc="", location="Toronto, ON", source="greenhouse", sid=None, scope="") -> Job:
    sid = sid or title.replace(" ", "-")
    return Job(job_id=Job.make_id("acme", source, sid), company_id="acme", source=source, source_job_id=sid, title=title,
               location=location, remote=Remote.UNKNOWN, description_text=desc, url=f"https://example.com/{sid}",
               location_scope=scope)


def stage_of(j: Job, c: Criteria = CRIT):
    return evaluate(j, c, now=NOW)


class LevelIITests(unittest.TestCase):
    def test_detects_level_ii_not_other_numbers(self):
        for t in ("Software Engineer II", "Developer 2", "Software Engineer, Level 2", "Analyst ii - Data"):
            self.assertTrue(is_level_ii(t), t)
        for t in ("Software Engineer III", "Software Engineer", "Engineer - Fall 2027", "Tier 2 Support Engineer",
                  "Engineer 2.0"):
            self.assertFalse(is_level_ii(t), t)

    def test_ii_with_three_years_or_less_passes(self):
        for desc in ("You have 2 years of experience.", "At least 3 years of experience.", "Python and SQL.",
                     "1-3 years of experience."):
            stage, reason = stage_of(job("Software Engineer II", desc=desc))
            self.assertEqual(stage, Stage.PASSED_FILTER, (desc, reason))
        self.assertEqual(stage_of(job("Developer 2", desc="2+ years of experience"))[0], Stage.PASSED_FILTER)

    def test_ii_with_five_years_is_rejected(self):
        stage, reason = stage_of(job("Software Engineer II", desc="Requires 5 years of experience."))
        self.assertEqual(stage, Stage.FILTERED_OUT)
        self.assertEqual(reason_code(reason), "YEARS_OVER_3")

    def test_ii_without_description_is_provisional_not_rejected(self):
        stage, reason = stage_of(job("Software Engineer II"))
        self.assertEqual(stage, Stage.PROVISIONAL)
        self.assertEqual(reason_code(reason), "LEVEL_PENDING")
        self.assertEqual(maybe_reason(reason), "Waiting for the description")

    def test_iii_iv_senior_still_excluded(self):
        for t in ("Software Engineer III", "Software Engineer IV", "Senior Software Engineer II", "Staff Software Engineer",
                  "Principal Software Engineer", "Lead Software Engineer III", "Software Engineer Level 3"):
            self.assertEqual(stage_of(job(t, desc="Python"))[0], Stage.FILTERED_OUT, t)


class TitleCoverageTests(unittest.TestCase):
    def passes(self, title, desc="", **kw):
        stage, reason = stage_of(job(title, desc=desc, **kw))
        return stage != Stage.FILTERED_OUT, reason

    def test_cyber_titles(self):
        for t in ("Cybersecurity Analyst",
                  "Security Analyst", "Security Engineer", "Analyste en cybersécurité", "Cyber Engineer"):
            ok, why = self.passes(t, desc="Work on detection.")
            self.assertTrue(ok, (t, why))

    def test_bare_cyber_is_weak_and_needs_evidence(self):
        for t in ("T&T - Cyber - Digital Trust & Privacy - New Grad Fall 2027", "Cyber Implementation Specialist", "Segment Risk Specialist - Technology and Cyber Risk Management"):
            st, reason = stage_of(job(t))
            self.assertEqual((st, reason_code(reason)), (Stage.PROVISIONAL, "TECH_PENDING"), t)
            self.assertEqual(stage_of(job(t, desc="Policies and meetings."))[0], Stage.FILTERED_OUT, t)
            self.assertEqual(stage_of(job(t, desc="Python, SQL, Linux and AWS."))[0], Stage.PASSED_FILTER, t)

    def test_french_seniority_and_career_pages(self):
        for t in ("Conseiller expert en sécurité informatique", "Développeur expert", "Chef développeur", "Développeur principal",
                  "Développeur sénior", "Gestionnaire, développement logiciel", "Directrice TI"):
            self.assertEqual(stage_of(job(t, desc="Python"))[0], Stage.FILTERED_OUT, t)
        st, reason = stage_of(job("Carrière en analytique avancée et intelligence artificielle"))
        self.assertEqual((st, reason_code(reason)), (Stage.PROVISIONAL, "TECH_PENDING"))

    def test_french_titles_pass(self):
        for t in ("Développeur logiciel", "Développeuse Java", "Ingénieur logiciel junior", "Ingénieure DevOps",
                  "Ingénieur de données", "Analyste programmeur", "Analyste de données", "Programmeur analyste",
                  "Stagiaire - Développement logiciel", "Stagiaire en génie informatique",
                  "Nouveau diplômé - Développeur", "Finissant - Ingénieur logiciel"):
            ok, why = self.passes(t, desc="Python, SQL, Git.")
            self.assertTrue(ok, (t, why))

    def test_accent_insensitive(self):
        self.assertTrue(self.passes("DEVELOPPEUR LOGICIEL")[0])
        self.assertTrue(self.passes("Developpeur logiciel")[0])
        self.assertEqual(location_status(job("x", location="Montreal, Quebec"), CRIT), "ok")
        self.assertEqual(location_status(job("x", location="Montréal, Québec"), CRIT), "ok")

    def test_non_technical_french_titles_stay_out(self):
        for t in ("Analyste financier", "Conseiller en ventes", "Développeur des affaires", "Directeur de l'ingénierie",
                  "Ingénieur mécanique senior", "Analyste crédit"):
            self.assertFalse(self.passes(t, desc="Excel.")[0], t)

    def test_stagiaire_is_an_internship(self):
        j = job("Stagiaire développeur logiciel")
        self.assertTrue(is_internship(j))
        self.assertIn("Internship", stretch_flags(j))

    def test_french_new_grad_text_keeps_internship_open(self):
        j = job("Stagiaire développeur", desc="Vous devez être de retour aux études après le stage. Nouveaux diplômés bienvenus.")
        self.assertEqual(stage_of(j)[0], Stage.PASSED_FILTER)


class FrenchYearsTests(unittest.TestCase):
    def test_phrasings(self):
        for text, n in (("3 ans d'expérience en développement", 3), ("minimum de 5 ans d'expérience", 5),
                        ("Au moins trois ans d'expérience", 3), ("2 à 4 ans d'expérience", 2),
                        ("Vous avez 6 ans d'expérience pertinente", 6), ("5 ans et plus d'expérience", 5)):
            self.assertEqual(required_years(text).effective, n, text)
        self.assertTrue(required_years("5 ans et plus d'expérience").plus)

    def test_not_requirements(self):
        for text in ("Fondée il y a 25 ans, notre équipe grandit", "Présents depuis 10 ans", "5 ans d'expérience, un atout"):
            self.assertEqual(required_years(text).effective, 0, text)

    def test_french_years_reject_and_keep(self):
        self.assertEqual(stage_of(job("Développeur logiciel", desc="Minimum de 5 ans d'expérience."))[0], Stage.FILTERED_OUT)
        self.assertEqual(stage_of(job("Développeur logiciel", desc="Un à 3 ans d'expérience."))[0], Stage.PASSED_FILTER)


class WorkdayLocationTests(unittest.TestCase):
    def test_list_locations_from_fixture(self):
        http = FakeHttp({WD_LIST_URL: fixture("workday_list_ca.json")})
        jobs = {j.title: j for j in WorkdayFetcher().fetch(workday_company(), http, search_terms=["x"])}
        # bulletFields naming Canada is used; a bare requisition id is not
        self.assertEqual(jobs["Backend Developer"].location, "Halifax, Nova Scotia")
        self.assertEqual(jobs["Software Developer"].location, "2 Locations")
        self.assertEqual(jobs["Cloud Engineer"].location, "Vancouver, BC")

    def test_path_makes_placeholder_locations_ok(self):
        http = FakeHttp({WD_LIST_URL: fixture("workday_list_ca.json")})
        jobs = {j.title: j for j in WorkdayFetcher().fetch(workday_company(), http, search_terms=["x"])}
        for t in ("Software Developer", "Data Engineer", "DevOps Engineer"):
            self.assertEqual(location_status(jobs[t], CRIT), "ok", t)
        # the first listed place is the US: the other location may be Canadian, so it is NOT rejected
        self.assertEqual(location_status(jobs["Software Engineer"], CRIT), "provisional")
        self.assertEqual(display_location(jobs["Software Developer"]), "Toronto ON")

    def test_detail_multi_location(self):
        info = fixture_json("workday_detail_multi.json")["jobPostingInfo"]
        loc = _detail_location(info)
        self.assertIn("Ottawa, Ontario", loc)
        self.assertIn("Remote, Canada", loc)
        self.assertNotIn("2 Locations", loc)
        self.assertEqual(_detail_location(fixture_json("workday_detail_reqloc.json")["jobPostingInfo"]),
                         "Kitchener, Ontario, Canada")

    def test_enrich_resolves_us_first_multi_location_role(self):
        url = "https://acme.wd5.myworkdayjobs.com/wday/cxs/acme/Careers/job/US-PA-Cheswick-EMD/Software-Engineer_R1005"
        http = FakeHttp({url: fixture("workday_detail_multi.json")})
        j = job("Software Engineer", location="2 Locations", source="workday", sid="/job/US-PA-Cheswick-EMD/Software-Engineer_R1005")
        out = WorkdayFetcher().enrich(j, workday_company(), http)
        self.assertEqual(location_status(out, CRIT), "ok")
        self.assertEqual(evaluate(out, CRIT, now=NOW)[0], Stage.PASSED_FILTER)


class EnrichPriorityTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Database(Path(self.tmp.name) / "t.db")
        self.db.upsert_company(Company(company_id="acme", name="Acme", ats_type=AtsType.WORKDAY,
                                       ats_config={"host": "acme.wd5.myworkdayjobs.com", "tenant": "acme", "site": "Careers"}))

    def tearDown(self):
        self.db.close()
        self.tmp.cleanup()

    def add(self, title, stage, reason="", *, location="Toronto, ON", desc="", seen="2026-12-10T00:00:00+00:00", path=None):
        path = path or f"/job/X/{title.replace(' ', '-')}_R{abs(hash(title)) % 9999}"
        j = Job(job_id=Job.make_id("acme", "workday", path), company_id="acme", source="workday", source_job_id=path,
                title=title, location=location, description_text=desc, url=f"https://acme.wd5.myworkdayjobs.com/Careers{path}")
        self.db.upsert_seen_jobs([j], now=seen)
        self.db.set_stage(j.job_id, stage, filter_reason=reason)
        return j

    def test_provisional_roles_are_read_first(self):
        other = self.add("Plain Engineer", Stage.PASSED_FILTER, seen="2026-12-20T00:00:00+00:00")
        tech = self.add("Data Analyst", Stage.PROVISIONAL, "technical evidence pending: 'data' needs technical evidence")
        lvl = self.add("Engineer II", Stage.PROVISIONAL, "level II pending description: x")
        loc = self.add("Cloud Engineer", Stage.PROVISIONAL, "location unconfirmed: no usable location on the posting",
                       location="2 Locations", path="/job/2-Locations/Cloud-Engineer_R5")
        order = []

        class Fake:
            def enrich(self, j, company, http):
                order.append(j.job_id)
                import dataclasses
                return dataclasses.replace(j, description_text="Python SQL Git")

        from unittest import mock
        with mock.patch.object(ingest, "get_fetcher", return_value=Fake()):
            ingest.enrich_missing(self.db, object(), now=NOW)
        self.assertEqual(order, [loc.job_id, tech.job_id, lvl.job_id, other.job_id])

    def test_location_only_detail_for_provisional_with_text(self):
        j = self.add("Cloud Engineer", Stage.PROVISIONAL, "location unconfirmed: no usable location on the posting",
                     location="2 Locations", desc="Python, SQL.", path="/job/2-Locations/Cloud-Engineer_R5")
        seen = []

        class Fake:
            def enrich(self, jb, company, http):
                import dataclasses
                seen.append(jb.job_id)
                return dataclasses.replace(jb, location="Ottawa, Ontario, Canada")

        from unittest import mock
        with mock.patch.object(ingest, "get_fetcher", return_value=Fake()):
            ingest.enrich_missing(self.db, object(), now=NOW, criteria=CRIT)
        self.assertEqual(seen, [j.job_id])
        state = self.db.get_job(j.job_id)
        self.assertEqual(state.job.location, "Ottawa, Ontario, Canada")
        self.assertEqual(state.stage, Stage.PASSED_FILTER)  # refiltered right after


class MaybeChipTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Database(Path(self.tmp.name) / "t.db")
        self.db.upsert_company(Company(company_id="acme", name="Acme", ats_type=AtsType.GREENHOUSE, ats_config={"board_token": "acme"}))
        self.ok = self.add("Software Engineer", Stage.PASSED_FILTER, desc="Python.")
        self.loc = self.add("Platform Engineer", Stage.PROVISIONAL, "location unconfirmed: no usable location on the posting",
                            location="", desc="Python, SQL, Git, Linux.")
        self.wait = self.add("Software Engineer II", Stage.PROVISIONAL, "level II pending description: x")
        self.tech = self.add("Data Analyst", Stage.PROVISIONAL, "technical evidence pending: 'data' needs evidence")
        self.rejected = self.add("Senior Engineer", Stage.FILTERED_OUT, "title excluded: 'senior'")

    def tearDown(self):
        self.db.close()
        self.tmp.cleanup()

    def add(self, title, stage, reason="", *, location="Toronto, ON", desc=""):
        j = Job(job_id=Job.make_id("acme", "greenhouse", title), company_id="acme", source="greenhouse", source_job_id=title,
                title=title, location=location, description_text=desc, url=f"https://example.com/{title.replace(' ', '-')}")
        self.db.upsert_seen_jobs([j])
        self.db.set_stage(j.job_id, stage, filter_reason=reason)
        return j

    def test_maybe_rows_are_separate_from_the_counted_roles(self):
        rows, d = board.board_rows(self.db, CRIT)
        self.assertEqual([r["title"] for r in rows], ["Software Engineer"])
        mb = {r["title"]: r["maybe"] for r in d["maybe_rows"]}
        self.assertEqual(mb, {"Platform Engineer": "Location not confirmed yet",
                              "Software Engineer II": "Waiting for the description",
                              "Data Analyst": "Waiting for the description"})
        self.assertEqual(dashboard.counted_roles(self.db, CRIT)["roles"][0]["title"], "Software Engineer")

    def test_page_shows_chip_count_lead_and_selectable_rows(self):
        rows, d = board.board_rows(self.db, CRIT)
        html = views.board_page(rows, d, csrf="t", worker=True)
        self.assertRegex(html, r'data-chip="maybe"[^>]*>Maybe <span class="n" data-n="maybe">3</span>')
        self.assertIn('All <span class="n" data-n="all">1</span>', html)
        self.assertNotIn("pass your rules", html)  # roles first: no count sentence, the Roles header has the number
        self.assertEqual(len(re.findall(r'data-maybe="1"', html)), 3)
        self.assertIn("Location not confirmed yet", html)
        self.assertIn("Waiting for the description", html)
        card = re.search(r'<li class="job"[^>]*data-title="Platform Engineer"[^>]*>', html).group(0)
        self.assertIn('data-pickable="1"', card)

    def test_chip_shows_even_with_no_maybe_roles(self):
        rows, d = board.board_rows(self.db, CRIT)
        d["maybe_rows"] = []
        html = views.board_page(rows, d, csrf="t", worker=True)
        self.assertIn('Maybe <span class="n" data-n="maybe">0</span>', html)
        self.assertNotIn("plus 0 maybe", html)

    def test_picking_a_maybe_role_is_refused_with_a_plain_reason(self):
        from job_applier.pipeline import tailor_queue
        why = tailor_queue.selection_refusal(self.db, self.db.get_job(self.loc.job_id), CRIT, 3)
        self.assertIn("location not confirmed yet", why)
        self.assertIn("Tailor and apply anyway?", why)

    def test_js_keeps_maybe_out_of_all(self):
        js = (ROOT / "src/job_applier/web/static/board.js").read_text()
        self.assertIn('dataset.maybe === "1"', js)


if __name__ == "__main__":
    unittest.main()
