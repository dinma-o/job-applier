"""Round 2-C: distinct ranking line, band thresholds, plain rule hint with a one-tap add, in-page confirms."""

from __future__ import annotations

import re
import shutil
import tomllib
import unittest
from unittest import mock
from pathlib import Path

from job_applier.db import Database
from job_applier.models import Company, Criteria, Job, Stage
from job_applier.leads import suggest
from job_applier.pipeline import criteria_edit as ce
from job_applier.pipeline.rank import DEFAULT_WEIGHTS, rank_job
from job_applier.web import pages_rejected

from .test_rank import NOW, job
from . import test_add_company as tac
from . import test_leads as tl
from . import test_tailor_all as tta
from .webtest_util import WebBase

NOW_L = tl.NOW
REPO = Path(__file__).resolve().parents[1]
SAMPLE = '''# Rules file
title_strong = ["software"]   # keep this comment
title_weak = [
  "engineer", "web",   # a note about these
  # a comment line inside the list
  "data",
]
nontech_family = ["cashier"]
'''


class Matcher:
    def __init__(self, names):
        self.names = names

    def __call__(self, j):
        return len(self.names)

    def matched(self, j):
        return self.names


class WhyLineTests(unittest.TestCase):
    def test_leads_with_skills_and_fits(self):
        r = rank_job(job("New Grad Engineer"), years=0, scorer=Matcher(["Python", "React", "SQL"]), now=NOW)
        self.assertEqual(r.why, "Python, React match your resume")
        self.assertIn("New-grad", r.why_full)
        self.assertLessEqual(len(r.why), 60)

    def test_lines_differ_by_role(self):
        a = rank_job(job("Engineer"), years=0, scorer=Matcher(["Go"]), now=NOW)
        b = rank_job(job("Engineer", closes="2026-12-23"), years=0, scorer=Matcher(["Go"]), priority="P1", now=NOW)
        c = rank_job(job("Engineer", posted="2026-12-20"), years=0, now=NOW)
        self.assertEqual(a.why, "Go matches your resume")
        self.assertIn("closes in 3 days", b.why)
        p = rank_job(job("Engineer"), years=0, scorer=Matcher(["Go"]), priority="P1", now=NOW)
        self.assertIn("marked company", p.why)
        self.assertEqual(c.why, "Posted today")
        self.assertEqual(len({a.why, b.why, c.why}), 3)

    def test_never_longer_than_sixty_and_no_ellipsis(self):
        r = rank_job(job("E", closes="2026-12-23", posted="2026-12-20"), years=0,
                     scorer=Matcher(["Machine learning", "Natural language"]), priority="A", now=NOW)
        self.assertLessEqual(len(r.why), 60)
        self.assertNotIn("...", r.why)
        self.assertNotIn("…", r.why)

    def test_falls_back_to_the_general_reason(self):
        r = rank_job(job("New Grad Engineer", posted="2026-11-01"), years=0, now=NOW)
        self.assertIn("New-grad", r.why)


class BandTests(unittest.TestCase):
    def test_fixed_thresholds(self):
        self.assertEqual((DEFAULT_WEIGHTS["band_high"], DEFAULT_WEIGHTS["band_medium"]), (50, 34))

    def test_bands(self):
        def band(score_pts):  # years 0 = 20, recency 0 days = 15 => 35 base; early career title adds 25
            return rank_job(job("New Grad Engineer", posted="2026-12-20"), years=0, scorer=lambda j: score_pts, now=NOW)
        self.assertEqual(band(0).band, "High")  # 25 + 20 + 15 = 60
        plain = rank_job(job("Engineer", posted="2026-12-20"), years=0, now=NOW)  # 35
        self.assertEqual((plain.score, plain.band), (35, "Medium"))
        low = rank_job(job("Engineer", posted="2026-12-20"), years=3, now=NOW)  # 19
        self.assertEqual(low.band, "Low")
        edge = rank_job(job("Engineer", posted="2026-12-20"), years=2, now=NOW)  # 27
        self.assertEqual(edge.band, "Low")


class CriteriaEditTests(unittest.TestCase):
    def setUp(self):
        import tempfile
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "criteria.toml"
        self.path.write_text(SAMPLE)

    def weak(self):
        return tomllib.loads(self.path.read_text())["title_weak"]

    def test_add_keeps_comments_and_valid_toml(self):
        ok, msg, w = ce.add_weak_word(self.path, "  Associate  ")
        self.assertEqual((ok, w), (True, "associate"))
        text = self.path.read_text()
        for keep in ("# Rules file", "# keep this comment", "# a note about these", "# a comment line inside the list"):
            self.assertIn(keep, text)
        self.assertEqual(self.weak(), ["engineer", "web", "data", "associate"])
        self.assertEqual(tomllib.loads(text)["nontech_family"], ["cashier"])
        self.assertEqual(self.path.with_name("criteria.toml.bak").read_text(), SAMPLE)

    def test_add_when_last_value_has_no_comma_and_one_line_arrays(self):
        self.path.write_text('title_weak = [\n  "a",\n  "b"  # last\n]\n')
        ce.add_weak_word(self.path, "cloud")
        self.assertEqual(self.weak(), ["a", "b", "cloud"])
        self.assertIn("# last", self.path.read_text())
        self.path.write_text('title_weak = ["a", "b"]\nx = 1\n')
        ce.add_weak_word(self.path, "cloud")
        self.assertEqual(self.weak(), ["a", "b", "cloud"])
        ce.remove_weak_word(self.path, "cloud")
        self.assertEqual(self.weak(), ["a", "b"])

    def test_undo_restores_the_file_exactly(self):
        ce.add_weak_word(self.path, "associate")
        ok, _m, _w = ce.remove_weak_word(self.path, "associate")
        self.assertTrue(ok)
        self.assertEqual(self.path.read_text(), SAMPLE)

    def test_already_there_writes_nothing(self):
        ok, msg, _w = ce.add_weak_word(self.path, "Web")
        self.assertTrue(ok)
        self.assertFalse(self.path.with_name("criteria.toml.bak").exists())

    def test_validation(self):
        for bad in ("", "   ", "a" * 31, 'x"y', "c++", "data1", "a\nb; rm", "title_include = []", None, 5, "école"):
            ok, msg, _w = ce.add_weak_word(self.path, bad)
            self.assertFalse(ok, bad)
            self.assertEqual(self.path.read_text(), SAMPLE)
        self.assertTrue(ce.add_weak_word(self.path, "front-end developer")[0])
        self.assertTrue(ce.add_weak_word(self.path, "a" * 30)[0])

    def test_the_real_file_round_trips_on_a_copy(self):
        copy = Path(self.tmp.name) / "real-copy.toml"
        shutil.copy(REPO / "config" / "criteria.toml", copy)
        before = copy.read_text()
        self.assertTrue(ce.add_weak_word(copy, "zzword")[0])
        tomllib.loads(copy.read_text())
        self.assertIn("# Matching is case-insensitive", copy.read_text())
        ce.remove_weak_word(copy, "zzword")
        self.assertEqual(copy.read_text(), before)


class RuleRouteTests(WebBase):
    criteria = Criteria(title_include=["engineer"], title_weak=["engineer"], title_strong=[], evidence_min=2)

    def setUp(self):
        super().setUp()
        self.cpath = self.settings.path(self.settings.paths.criteria)
        self.cpath.parent.mkdir(parents=True, exist_ok=True)
        self.cpath.write_text(SAMPLE)
        self.token, self.csrf = self.pair()

    def test_rule_post_adds_counts_and_refilters(self):
        j = Job(Job.make_id("acme", "x", "q"), "acme", "x", "q", "Associate Platform Engineer", location="Toronto, ON",
                url="https://example.invalid/q", description_text="Python SQL Linux Docker git every day.")
        self.db.upsert_seen_jobs([j])
        self.db.set_stage(j.job_id, Stage.FILTERED_OUT, filter_reason="x")
        calls = []
        crit = Criteria(title_include=["engineer"], title_weak=["engineer"], title_strong=["associate"])
        st, out = pages_rejected.rule_post(self.db, self.cpath, "associate", undo=False, open_db=None,
                                           load_criteria=lambda: crit, refilter=lambda *a: calls.append(a))
        self.assertEqual(st, 200)
        self.assertEqual(out["message"], "Added. 1 role is now on your Board.")
        self.assertEqual(len(calls), 1)
        self.assertIn("associate", tomllib.loads(self.cpath.read_text())["title_weak"])
        st, out = pages_rejected.rule_post(self.db, self.cpath, "associate", undo=True, open_db=None,
                                           load_criteria=lambda: crit, refilter=lambda *a: calls.append(a))
        self.assertEqual((st, out["ok"]), (200, True))
        self.assertEqual(self.cpath.read_text(), SAMPLE)

    def test_route_checks_and_audit(self):
        st, _h, _b = self.request("POST", "/api/rules/add", json_body={"word": "associate"})
        self.assertIn(st, (401, 403))
        st, out = self.api("/api/rules/add", {"word": "bad;word"}, self.token, self.csrf)
        self.assertEqual(st, 400)
        self.assertEqual(self.cpath.read_text(), SAMPLE)
        st, _h, _b = self.request("POST", "/api/rules/add", json_body={"word": "associate"}, cookie=self.token, csrf=self.csrf,
                                  headers={"Origin": "https://evil.example"})
        self.assertIn(st, (400, 403))
        st, out = self.api("/api/rules/add", {"word": "associate"}, self.token, self.csrf)
        self.assertEqual((st, out["ok"]), (200, True))
        self.assertIn("Added.", out["message"])
        self.assertIn(" rule_add ", (self.data / "web_audit.log").read_text())
        st, out = self.api("/api/rules/undo", {"word": "associate"}, self.token, self.csrf)
        self.assertEqual(st, 200)
        self.assertIn(" rule_undo ", (self.data / "web_audit.log").read_text())

    def test_hint_is_plain_words(self):
        db = self.db
        for t in ("Associate Analyst One", "Associate Analyst Two"):
            j = Job(Job.make_id("acme", "x", t), "acme", "x", t, t, location="Toronto, ON", url="https://example.invalid/" + t[-3:])
            db.upsert_seen_jobs([j])
            db.set_stage(j.job_id, Stage.FILTERED_OUT, filter_reason="title has none of the include terms")
            db.add_rescue(j.job_id, code="TITLE_NOT_INCLUDED", phrase="", note="", title=t)
        html = self.request("GET", "/discover?view=filtered", cookie=self.token)[2].decode()
        hint = html[html.index("Rules you keep rescuing"):]
        self.assertIn("Let them through", hint)
        for code_word in ("title_include", "title_weak", "criteria.toml", "<code>"):
            self.assertNotIn(code_word, hint)
        self.assertIn("You&#x27;ve rescued 2 roles with &#x27;associate analyst&#x27; in the title. Let these through", hint)


class NoNativeConfirmTests(unittest.TestCase):
    def test_no_native_confirm_in_static_js(self):
        for f in (REPO / "src" / "job_applier" / "web" / "static").glob("*.js"):
            text = f.read_text()
            self.assertIsNone(re.search(r"(?<![\w.])confirm\(|window\.confirm\(", text), f.name)


class ReviewFixTests(tac.Base):
    """Fixes from the independent review of round 2."""

    preview = tac.AddRoutesTests.preview

    def setUp(self):
        super().setUp()
        self.token, self.csrf = self.pair()
        self.write_sheet(b"Company,Careers URL,Active\nAcme,https://acme.example,yes\n")
        self.app.previewer = lambda db, settings, crit, name, url: {"ok": True, "found": 4, "passing": 2, "samples": [],
                                                                     "message": "Found 4 openings, 2 pass your rules."}

    def test_added_company_leaves_suggestions(self):
        from job_applier.sheets.dedupe import name_key
        self.db.upsert_lead_suggestion(name_key("Northwind"), "Northwind", reason="r", ats="", apply_url="", source="s", role_count=3, sample=[])
        self.assertEqual(len(self.db.lead_suggestions()), 1)
        st, res = self.preview()
        with mock.patch.object(tac.checks, "start_check", return_value=(False, "")):
            st, j = self.api("/api/companies/add", {"name": "Northwind", "url": "https://jobs.example/northwind", "test": res["id"]}, self.token, self.csrf)
        self.assertTrue(j["ok"])
        self.assertEqual(self.db.lead_suggestions(), [])
        self.assertIn(name_key("Northwind"), self.db.dismissed_leads())

    def test_lead_suggestions_skip_tracked_names(self):
        from job_applier.sheets.dedupe import name_key
        self.db.upsert_lead_suggestion(name_key("Acme"), "Acme", reason="r", ats="", apply_url="", source="s", role_count=1, sample=[])
        self.assertEqual(self.db.lead_suggestions(), [])  # Acme is already a company here

    def test_save_token_is_used_once(self):
        st, res = self.preview()
        body = {"name": "Northwind", "url": "https://jobs.example/northwind", "test": res["id"]}
        with mock.patch.object(tac.checks, "start_check", return_value=(False, "")):
            first = self.api("/api/companies/add", body, self.token, self.csrf)
            second = self.api("/api/companies/add", body, self.token, self.csrf)
        self.assertEqual(first[0], 200)
        self.assertEqual(second[0], 409)

    def test_two_simultaneous_adds_make_one_row(self):
        import threading
        out = []
        def go():
            db = type(self.db)(self.data / "jobs.db")
            try:
                out.append(tac.checks.add_company(db, self.settings, "Northwind", "https://jobs.example/northwind")[0])
            finally:
                db.close()
        ts = [threading.Thread(target=go) for _ in range(4)]
        [t.start() for t in ts]
        [t.join() for t in ts]
        self.assertEqual(sorted(out), [False, False, False, True])
        self.assertEqual(self.sheet.read_text().count("Northwind"), 1)

    def test_names_need_two_letters_or_digits_and_non_latin_names_get_a_hash_id(self):
        for bad in ("!!", "- -", "?1"):
            self.assertIsNone(tac.checks.clean_name(bad), bad)
        self.assertEqual(tac.checks.clean_name("日本"), "日本")
        self.assertEqual(tac.checks.clean_name("A1"), "A1")
        a, b = tac.checks.company_id_for("日本"), tac.checks.company_id_for("東京")
        self.assertNotEqual(a, b)
        self.assertNotEqual(a, "unnamed")
        self.assertRegex(a, r"-[0-9a-f]{6}$")
        self.assertEqual(tac.checks.company_id_for("Société Générale"), "societe-generale")  # accents still slug as before
        ok, _m, cid, _s = tac.checks.add_company(self.db, self.settings, "日本", "https://jobs.example/jp")
        self.assertTrue(ok)
        self.assertEqual(cid, a)
        self.assertIsNotNone(self.db.get_company(a))

    def test_hide_reads_the_status_map_once(self):
        from job_applier.web import board
        refs = []
        for i in range(4):
            j = self.add_job(f"Engineer {i}")
            refs.append(board.job_ref(j.job_id))
        with mock.patch.object(board, "status_map", wraps=board.status_map) as sm:
            done, refused = board.hide_refs(self.db, refs, hide=True)
        self.assertEqual(len(done), 4)
        self.assertEqual(sm.call_count, 1)


class LeadFetchTests(tl.Base):
    def fetch(self):
        return suggest.fetch_leads(self.db, self.settings, self.crit, fetch=self.fetcher(tl.fx("pipe_company_role_location.md")), now=NOW_L)

    def test_failed_sources_do_not_stamp_the_fetch_time(self):
        def boom(u):
            raise OSError("down")
        r = suggest.fetch_leads(self.db, self.settings, self.crit, fetch=boom, now=NOW_L)
        self.assertEqual(r["read"], 0)
        self.assertFalse(self.db.get_meta(suggest.META_LAST_FETCH))
        self.fetch()
        self.assertTrue(self.db.get_meta(suggest.META_LAST_FETCH))


class HiddenNeverAutoAppliedTests(tta.Base):
    def setUp(self):
        super().setUp()
        self.settings.pace.mode = "auto"

    def test_hidden_role_is_skipped_by_both_selectors(self):
        shown = self.add("Software Engineer")
        hid = self.add("Backend Engineer")
        self.db.hide_job(hid.job_id, "hidden by you")
        self.assertEqual([s.job.job_id for s in self.select()], [shown.job_id])  # gate off: tailor_queue.select
        self.assertEqual([s.job.job_id for s in tta.tq.select(self.db, self.settings, limit=10, criteria=tta.CRIT).jobs], [shown.job_id])

    def test_hidden_role_is_skipped_with_the_score_gate_on(self):
        self.settings.scoring.gate = True
        for t in ("Software Engineer", "Backend Engineer"):
            self.add(t, stage=tta.Stage.SCORED, tier=tta.Tier.FIT, pct=95)
        hid = self.add("Platform Engineer", stage=tta.Stage.SCORED, tier=tta.Tier.FIT, pct=95)
        self.db.hide_job(hid.job_id, "hidden by you")
        got = {s.job.job_id for s in self.select()}
        self.assertNotIn(hid.job_id, got)
        self.assertEqual(len(got), 2)


class PhoneUiTests(unittest.TestCase):
    STATIC = REPO / "src" / "job_applier" / "web" / "static"

    def test_phone_links_get_a_44px_hit_area(self):
        css = (self.STATIC / "app.css").read_text()
        m = re.search(r"@media \(max-width:520px\)\{\.needline a,\.sugglink,\.rj-title a\{([^}]*)\}", css)
        self.assertIsNotNone(m)
        self.assertIn("min-height:44px", m.group(1))

    def test_confirm_sheet_traps_tab_and_returns_focus(self):
        js = (self.STATIC / "ui.js").read_text()
        self.assertIn('e.key !== "Tab"', js)
        self.assertIn("e.shiftKey", js)
        self.assertIn("back.focus()", js)

    def test_needs_header_uses_the_badge_words(self):
        from job_applier import checks
        from job_applier.web import views
        db = Database(":memory:")
        self.addCleanup(db.close)
        class Lenient(dict):  # the page reads some keys that only matter for other cards
            def __missing__(self, k):
                return ""
        ch = Lenient(checks.status(db))
        ch.update(state="amber", today=True, unread=4, retry_n=1, wait_n=1, run_link_n=2, link_n=2, day="Dec 26")
        html = views.needs_page([], csrf="x", counts={"checks": ch})
        self.assertNotIn("weren&#x27;t checked", html)
        self.assertIn("2 need a new link. 2 can be retried.", html)


class StaticInMemoryTests(WebBase):
    def test_files_are_read_once_and_urls_carry_a_version(self):
        import shutil
        import tempfile
        from job_applier.web import server, staticfiles
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp, True)
        for f in staticfiles.STATIC_DIR.iterdir():
            if f.is_file():
                shutil.copy(f, tmp / f.name)
        snap = staticfiles.Snapshot(tmp)
        self.assertRegex(snap.url("app.css"), r"^/static/app\.css\?v=[0-9a-f]{8}$")
        # the running app serves from memory: a file edited on disk afterwards is not served
        self.app.static = snap
        token, _csrf = self.pair()
        st, _h, body = self.request("GET", "/static/ui.js", cookie=token)
        before = body
        (tmp / "ui.js").write_text("// edited after start\n")
        st2, _h, body2 = self.request("GET", "/static/ui.js", cookie=token)
        self.assertEqual((st, st2, body2), (200, 200, before))
        # a new snapshot (a restart) picks the edit up, with a new version
        fresh = staticfiles.Snapshot(tmp)
        self.assertEqual(fresh.get("ui.js")[0], b"// edited after start\n")
        self.assertNotEqual(fresh.url("ui.js"), snap.url("ui.js"))

    def test_pages_use_versioned_urls_and_bad_names_still_404(self):
        token, _csrf = self.pair()
        html = self.request("GET", "/", cookie=token)[2].decode()
        self.assertRegex(html, r'href="/static/app\.css\?v=[0-9a-f]{8}"')
        for js in ("ui.js", "board.js", "checks.js"):
            self.assertRegex(html, rf'src="/static/{js}\?v=[0-9a-f]{{8}}"')
        st, _h, _b = self.request("GET", html.split('src="')[1].split('"')[0], cookie=token)
        self.assertEqual(st, 200)  # the versioned URL is served
        for bad in ("/static/..%2fserver.py", "/static/nope.js", "/static/app.py", "/static/.hidden.js"):
            self.assertEqual(self.request("GET", bad, cookie=token)[0], 404, bad)

    def test_a_new_app_reloads(self):
        from job_applier.web import server, staticfiles
        old = staticfiles.CURRENT
        server.App(self.settings, self.data)
        self.assertIsNot(staticfiles.CURRENT, old)


if __name__ == "__main__":
    unittest.main()
