"""Add jobs by link: parsing, CSV variants, dedupe, advisory notes, the Picked insert, unreadable links, the endpoints.
Readers are fakes (no network); every company and link is made up."""

from __future__ import annotations

import json
import time
from unittest import mock

from job_applier import checks, link_add
from job_applier.link_add import Posting, parse_csv, parse_lines, parse_link
from job_applier.models import AtsType, Criteria, Job, Stage
from job_applier.web import board

from .webtest_util import WebBase

CRIT = Criteria(title_include=["engineer", "developer"], title_exclude=["senior"], max_required_years=2,
                locations_include=["Canada", "Toronto"])


class ParseLinkTests(__import__("unittest").TestCase):
    def test_per_ats(self):
        cases = [
            ("https://boards.greenhouse.io/acme/jobs/4411", AtsType.GREENHOUSE, "4411", "acme"),
            ("https://job-boards.greenhouse.io/acme/jobs/4411?utm_source=x", AtsType.GREENHOUSE, "4411", "acme"),
            ("https://jobs.lever.co/globex/0a1b2c3d-1111-2222-3333-444455556666/apply", AtsType.LEVER, "0a1b2c3d-1111-2222-3333-444455556666", "globex"),
            ("https://jobs.ashbyhq.com/initech/aaaa-bbbb", AtsType.ASHBY, "aaaa-bbbb", "initech"),
            ("https://jobs.smartrecruiters.com/Umbrella/743999-software-dev", AtsType.SMARTRECRUITERS, "743999", "umbrella"),
            ("https://apply.workable.com/hooli/j/ABC123/", AtsType.WORKABLE, "ABC123", "hooli"),
            ("https://acme.wd3.myworkdayjobs.com/en-US/Careers/job/Toronto/Dev_R12/apply", AtsType.WORKDAY, "/job/Toronto/Dev_R12", "acme"),
        ]
        for url, ats, jid, scope in cases:
            info = parse_link(url)
            self.assertEqual((info.ats, info.ats_id, info.scope), (ats, jid, scope), url)

    def test_other_hosts(self):
        i = parse_link("https://jobs.dayforcehcm.com/en-US/acme/CANDIDATEPORTAL/jobs/555")
        self.assertEqual((i.ats, i.ats_id, i.cfg["tenant"]), (AtsType.DAYFORCE, "555", "acme"))
        i = parse_link("https://recruiting.ultipro.ca/ACM1/JobBoard/uuid-1/OpportunityDetail?opportunityId=abc")
        self.assertEqual((i.ats, i.ats_id), (AtsType.ULTIPRO, "abc"))
        i = parse_link("https://acme.fa.us2.oraclecloud.com/hcmUI/CandidateExperience/en/sites/CX_1/job/987")
        self.assertEqual((i.ats, i.ats_id, i.cfg["site"]), (AtsType.ORACLE_HCM, "987", "CX_1"))
        self.assertEqual(parse_link("https://careers.example.com/jobs/12").ats, AtsType.UNKNOWN)

    def test_title_from_url(self):
        self.assertEqual(link_add.title_from_url("https://x.example/job/Toronto/Software-Developer_R123"), "Software Developer")


class CsvTests(__import__("unittest").TestCase):
    def test_bom_and_aliases(self):
        text = "\ufeffJob Link,Role,COMPANY,Notes\nhttps://a.example/j/1,Dev,Acme,hi\n"
        r = parse_csv(text)
        self.assertEqual((r[0]["url"], r[0]["title"], r[0]["company"], r[0]["notes"]), ("https://a.example/j/1", "Dev", "Acme", "hi"))

    def test_owner_column_shape(self):
        head = ('"Company","Role","Location","Sector","Posted","Posted date (ISO)","Experience (as stated)","Notes (incl. deadline where stated)",'
                '"Tags","Link type","URL","Source / verification","Board status","Board snapshot"')
        row = '"Acme","Developer","Toronto, ON","Tech","1d","2026-12-20","0-2","note","new grad","direct","https://acme.example/jobs/1","x","open","y"'
        r = parse_csv(head + "\n" + row + "\n")
        self.assertEqual((r[0]["company"], r[0]["title"], r[0]["location"], r[0]["url"]),
                         ("Acme", "Developer", "Toronto, ON", "https://acme.example/jobs/1"))

    def test_bad_rows_and_non_http(self):
        r = parse_csv("url,company\nftp://x.example/a,A\njavascript:alert(1),B\n,C\nhttp://localhost/x,D\nhttps://ok.example/j,E\n")
        self.assertEqual([bool(x["error"]) for x in r], [True, True, True, True, False])

    def test_no_url_column_empty_and_limits(self):
        for bad in ("company,title\nA,B\n", "", "   \n"):
            with self.assertRaises(link_add.InputError):
                parse_csv(bad)
        with self.assertRaises(link_add.InputError):
            parse_csv("url\n" + "https://a.example/x\n" * 501)
        self.assertEqual(len(parse_csv("url\n" + "https://a.example/x\n" * 500)), 500)
        with self.assertRaises(link_add.InputError):
            parse_csv("url,notes\nhttps://a.example/x," + "z" * 1_100_000 + "\n")

    def test_lines(self):
        r = parse_lines("https://a.example/1\n\nnot a link\r\nhttps://a.example/2")
        self.assertEqual([x["error"] == "" for x in r], [True, False, True])
        with self.assertRaises(link_add.InputError):
            parse_lines("\n".join(f"https://a.example/{i}" for i in range(101)))


GOOD = "Build web services in Python. New grads welcome. 0-1 years of experience. Toronto, ON."


def fake_reader_factory(table):
    """table: url -> Posting; a missing url is unreadable."""
    def make():
        def read(url, info, hint):
            p = table.get(url)
            return p if p is not None else Posting(title=hint.get("title", ""), url=url, apply_url=url)
        return read
    return make


class RunnerBase(WebBase):
    criteria = CRIT

    def run_rows(self, rows, table):
        runner = link_add.LinkRunner()
        runner.start(self.settings, self.app.db, self.criteria, fake_reader_factory(table), rows)
        end = time.time() + 10
        while time.time() < end:
            s = runner.status()
            if s["state"] == "done":
                return s
            time.sleep(0.02)
        self.fail("never finished")

    def row(self, url, n=1, **kw):
        return {"n": n, "url": url, "raw": url, "error": "", "company": "", "title": "", "notes": "", "location": "", **kw}


class RunnerTests(RunnerBase):
    def test_added_picked_with_new_inactive_company(self):
        u = "https://boards.greenhouse.io/globex/jobs/77"
        s = self.run_rows([self.row(u, company="Globex", title="Developer")],
                          {u: Posting(title="Software Developer", location="Toronto, ON", description=GOOD, url=u, apply_url=u)})
        self.assertEqual((s["added"], s["duplicate"], s["unreadable"]), (1, 0, 0))
        res = s["results"][0]
        job = next(j for j in self.db.list_jobs() if j.job.source == "manual_link")
        self.assertEqual(job.job.title, "Software Developer")
        self.assertEqual(job.stage, Stage.PASSED_FILTER)
        self.assertEqual(job.job.apply_url, u)
        co = self.db.get_company(job.job.company_id)
        self.assertEqual((co.name, co.active), ("Globex", False))
        self.assertEqual(self.db.get_selection(job.job.job_id)["status"], "selected")
        self.assertEqual(res["ref"], board.job_ref(job.job.job_id))
        self.assertIn("Added to Picked", res["message"])
        self.assertEqual(s["line"], "Added 1 link: 1 added")

    def test_matches_existing_company(self):
        u = "https://careers.example.com/acme/1"
        self.run_rows([self.row(u, company="ACME")], {u: Posting(title="Engineer", description=GOOD)})
        job = next(j for j in self.db.list_jobs() if j.job.source == "manual_link")
        self.assertEqual(job.job.company_id, "acme")
        self.assertTrue(self.db.get_company("acme").active)

    def test_advisory_notes_keep_the_job(self):
        u = "https://careers.example.com/x/1"
        desc = "Senior-level work. Requires 5+ years of experience in sales operations. Based in London, UK."
        s = self.run_rows([self.row(u, title="Marketing Lead", company="Initech")], {u: Posting(title="Marketing Lead", location="London, UK", description=desc)})
        self.assertEqual(s["added"], 1)
        job = next(j for j in self.db.list_jobs() if j.job.source == "manual_link")
        self.assertEqual(self.db.get_selection(job.job.job_id)["status"], "selected")
        w = self.db.link_adds()[job.job.job_id]["warnings"]
        self.assertIn("Asks 5+ years", w)
        self.assertIn("Location may be outside Canada", w)

    def test_unreadable_still_added(self):
        u = "https://careers.example.com/walled/9"
        s = self.run_rows([self.row(u, title="Analyst", company="Umbrella")], {})
        self.assertEqual((s["added"], s["unreadable"]), (0, 1))
        job = next(j for j in self.db.list_jobs() if j.job.source == "manual_link")
        self.assertEqual(job.job.title, "Analyst")
        sel = self.db.get_selection(job.job.job_id)
        self.assertEqual(sel["status"], "selected")
        self.assertIn("Couldn't read the posting", sel["message"])
        self.assertEqual(self.db.link_adds()[job.job.job_id]["warnings"], ["Couldn't read the posting"])
        self.assertIn("2 couldn't" if False else "1 couldn't be read", s["line"])

    def test_summary_adds_up_when_unreadable_links_are_added(self):
        rows = [self.row(f"https://careers.example.com/walled/{i}", n=i, title=f"Analyst {i}", company=f"Co{i}") for i in range(1, 4)]
        s = self.run_rows(rows, {})
        self.assertEqual(s["unreadable"], 3)
        self.assertIn("3 added (3 couldn't be read: added with a note)", s["line"])
        self.assertNotIn("0 added", s["line"])
        self.assertEqual(link_add.progress_line({**s, "state": "running"})[:6], "Adding")

    def test_dedupe_by_url_and_ats_id(self):
        j = self.add_job("Developer")
        s = self.run_rows([self.row(j.url + "/?utm_source=x")], {})
        self.assertEqual((s["duplicate"], s["added"]), (1, 0))
        self.assertTrue(s["results"][0]["pickable"])
        self.assertEqual(s["results"][0]["message"], "Already on your board")
        # same ATS id on another URL shape
        self.db.upsert_company(__import__("job_applier.models", fromlist=["Company"]).Company(
            company_id="globex", name="Globex", ats_type=AtsType.GREENHOUSE, ats_config={"token": "globex"}))
        g = Job("globex:greenhouse:555", "globex", "greenhouse", "555", "Engineer", url="https://boards.greenhouse.io/globex/jobs/555",
                description_text=GOOD)
        self.db.upsert_seen_jobs([g])
        s = self.run_rows([self.row("https://job-boards.greenhouse.io/globex/jobs/555?gh_src=a")], {})
        self.assertEqual(s["duplicate"], 1)
        # the second add of the same new link is a duplicate too, and a picked job has no Pick button
        u = "https://careers.example.com/n/1"
        self.run_rows([self.row(u, company="Hooli")], {u: Posting(title="Developer", description=GOOD)})
        s = self.run_rows([self.row(u)], {})
        self.assertEqual(s["duplicate"], 1)
        self.assertFalse(s["results"][0]["pickable"])
        self.assertTrue(s["results"][0]["in_apps"])

    def test_invalid_rows_reported_and_counted(self):
        bad = self.row("", error="Not a web link")
        s = self.run_rows([bad], {})
        self.assertEqual((s["invalid"], s["results"][0]["status"]), (1, "invalid"))

    def test_manual_job_survives_mark_missing_and_picks_are_not_rule_blocked(self):
        u = "https://careers.example.com/acme/2"
        self.run_rows([self.row(u, company="Acme")], {u: Posting(title="Senior Sales Lead", description="Requires 9+ years.", location="Paris")})
        job = next(j for j in self.db.list_jobs() if j.job.source == "manual_link")
        self.assertEqual(self.db.mark_missing("acme", set(), close_after=1), [])
        from job_applier.pipeline import tailor_queue
        self.assertEqual(tailor_queue.selection_refusal(self.db, self.db.get_job(job.job.job_id), CRIT, 2), "")


class EndpointTests(RunnerBase):
    def setUp(self):
        super().setUp()
        self.tok, self.csrf = self.pair()
        self.table = {}
        self.app.link_reader = fake_reader_factory(self.table)

    def wait(self, jid):
        end = time.time() + 10
        while time.time() < end:
            st, _h, body = self.request("GET", f"/api/links/status?id={jid}", cookie=self.tok)
            s = json.loads(body)
            if s["state"] == "done":
                return s
            time.sleep(0.02)
        self.fail("never finished")

    def test_post_runs_in_background_and_reports_progress(self):
        u = "https://careers.example.com/e/1"
        self.table[u] = Posting(title="Developer", description=GOOD)
        st, j = self.api("/api/links/add", {"text": u + "\nnot a link"}, self.tok, self.csrf)
        self.assertEqual((st, j["ok"], j["total"]), (200, True, 2))
        s = self.wait(j["id"])
        self.assertEqual((s["added"], s["invalid"], s["done"]), (1, 1, 2))
        self.assertIn("1 added", s["line"])
        self.assertIn("links_add", (self.data / "web_audit.log").read_text())
        self.assertFalse(self.app.worker)  # never starts the worker

    def test_csv_text_and_errors(self):
        st, j = self.api("/api/links/add", {"csv": "company,title\nA,B\n"}, self.tok, self.csrf)
        self.assertEqual(st, 400)
        self.assertIn("url or link column", j["message"])
        st, j = self.api("/api/links/add", {}, self.tok, self.csrf)
        self.assertEqual(st, 400)
        st, j = self.api("/api/links/add", {"csv": "url,company\nhttps://careers.example.com/c/1,Initech\n"}, self.tok, self.csrf)
        self.assertEqual(st, 200)
        self.assertEqual(self.wait(j["id"])["unreadable"], 1)

    def test_large_csv_body_accepted_and_busy(self):
        big = "url,notes\n" + "".join(f"https://careers.example.com/b/{i},{'x' * 800}\n" for i in range(100))
        self.assertGreater(len(big), 64 * 1024)
        st, j = self.api("/api/links/add", {"csv": big}, self.tok, self.csrf)
        self.assertEqual((st, j["total"]), (200, 100))
        self.wait(j["id"])

    def test_csrf_and_auth(self):
        st, _ = self.api("/api/links/add", {"text": "https://a.example/1"}, self.tok, "wrong")
        self.assertEqual(st, 403)
        st, _ = self.api("/api/links/add", {"text": "https://a.example/1"}, "", self.csrf)
        self.assertEqual(st, 401)
        self.assertEqual(self.db.link_adds(), {})

    def test_audit_action_known(self):
        from job_applier.web import auth
        self.assertIn("links_add", auth._ACTIONS)

    def test_status_none(self):
        _s, _h, body = self.request("GET", "/api/links/status?id=nope", cookie=self.tok)
        self.assertEqual(json.loads(body)["state"], "none")


class ReaderTests(__import__("unittest").TestCase):
    def test_board_read_matches_id_and_caches(self):
        job = Job("x:greenhouse:4411", "x", "greenhouse", "4411", "Developer I", location="Toronto, ON",
                  description_text=GOOD, url="https://boards.greenhouse.io/acme/jobs/4411")
        calls = []

        class F:
            def fetch(self, company, http, *, search_terms):
                calls.append(1)
                return [job]
        r = link_add.PostingReader(http=None)
        with mock.patch.object(link_add, "_fetcher_for", return_value=F()):
            for _ in range(2):
                p = r(job.url, parse_link(job.url), {})
        self.assertEqual((p.title, p.location, p.readable, len(calls)), ("Developer I", "Toronto, ON", True, 1))

    def test_http_failure_is_unreadable_not_an_error(self):
        from job_applier.net import HttpError

        class H:
            def get(self, *a, **k):
                raise HttpError("HTTP 403")
        p = link_add.PostingReader(H())("https://careers.example.com/j/1", parse_link("https://careers.example.com/j/1"), {"title": "Dev"})
        self.assertFalse(p.readable)


class PageTests(RunnerBase):
    def setUp(self):
        super().setUp()
        self.tok, self.csrf = self.pair()
        self.u = "https://careers.example.com/acme/p1"
        self.run_rows([self.row(self.u, company="Acme")], {self.u: Posting(
            title="Developer", location="Toronto, ON", description="Requires 6+ years of experience. Toronto, ON.")})
        self.add_job("Engineer II")

    def get(self, path):
        st, _h, body = self.request("GET", path, cookie=self.tok)
        self.assertEqual(st, 200)
        return body.decode() if isinstance(body, bytes) else body

    def test_discover_tag_source_filter_panel_and_notes(self):
        h = self.get("/discover")
        self.assertIn("Added by link", h)
        self.assertIn('data-src="link"', h)
        self.assertIn('id="f-src"', h)  # two sources on the board: the filter shows
        self.assertIn("Asks 6+ years", h)
        self.assertIn('id="alsheet"', h)
        self.assertIn("addlink.js", h)

    def test_applications_card_has_tag_notes_and_button(self):
        h = self.get("/applications")
        self.assertIn('class="lktag">Added by link', h)
        self.assertIn("Asks 6+ years", h)
        self.assertIn("js-addlink", h)

    def test_insights_counts_manual_link(self):
        from job_applier.web import insights_data
        rows = dict(insights_data.data_sources(self.db)["rows"])
        self.assertEqual(rows.get("Added by link"), 1)

    def test_board_card_has_tag(self):
        h = self.get("/applications")
        self.assertIn('class="bcard bc-picked"', h)
        self.assertGreaterEqual(h.count('class="lktag"'), 2)  # the Board and the List both draw it


class UnreadableCardTests(RunnerBase):
    def setUp(self):
        super().setUp()
        self.tok, _ = self.pair()
        self.u = "https://careers.example.com/walled/77"
        self.run_rows([self.row(self.u, title="Analyst", company="Umbrella")], {})

    def test_unreadable_picked_card_keeps_start_now_and_adds_a_hint_with_the_link(self):
        st, _h, body = self.request("GET", "/applications?fragment=1", cookie=self.tok)
        h = body.decode()
        card = h[h.index('class="bcard bc-picked"'):]
        card = card[:card.index("</li>")]
        self.assertIn("js-startnow", card)
        self.assertIn("Couldn&#x27;t read the posting. Open the link to check it first.", card)
        self.assertIn(f'href="{self.u}" target="_blank" rel="noopener"', card)

    def test_readable_card_has_no_hint(self):
        r = {"ref": "abcd1234", "status": "selected", "by_link": True, "readable": True, "url": "https://x.example.com/1"}
        self.assertEqual(board.card_action(r, "picked")["hint"], "")
        r["readable"] = False
        self.assertIn("Open the link", board.card_action(r, "picked")["hint"])
        self.assertEqual(board.card_action({"ref": "a", "status": "selected"}, "picked")["hint"], "")
