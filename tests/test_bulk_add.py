"""Bulk add from Suggestions: fake prober only, no network. Mixed results, the concurrency cap, Undo, auth, the 200 cap,
the sheet staying valid, and the importer never adding anything by itself."""

from __future__ import annotations

import json
import threading
import time
from unittest import mock

from job_applier import bulk_add, checks
from job_applier.config import LeadsSettings
from job_applier.leads import suggest
from job_applier.sheets.dedupe import name_key

from .test_add_company import Base

OLD = b"\xef\xbb\xbfCompany,Careers URL,Active,Notes\r\nAcme,https://acme.example,yes,\"a, b\"\r\n"


class BulkBase(Base):
    def setUp(self):
        super().setUp()
        self.token, self.csrf = self.pair()
        self.write_sheet(OLD)
        self.app.bulk = bulk_add.BulkRunner(host_gap=0)
        self.seen: list[tuple[str, str]] = []
        self.app.previewer = self.prober

    def prober(self, db, settings, crit, name, url):
        self.seen.append((name, url))
        if "bad" in name.lower():
            return {"ok": False, "found": 0, "message": "no"}
        return {"ok": True, "found": 2, "passing": 1, "samples": [], "message": "ok"}

    def suggest(self, name, url, n=3):
        self.db.upsert_lead_suggestion(name_key(name), name, reason="r", ats="", apply_url=url, source="s", role_count=n, sample=[])
        return name_key(name)

    def run_batch(self, keys, timeout=10):
        st, j = self.api("/api/suggestions/bulk-add", {"keys": keys}, self.token, self.csrf)
        self.assertEqual(st, 200, j)
        end = time.time() + timeout
        while time.time() < end:
            _, _, body = self.request("GET", f"/api/suggestions/bulk-status?id={j['id']}", cookie=self.token)
            s = json.loads(body)
            if s["state"] == "done":
                return j["id"], s
            time.sleep(0.02)
        self.fail("batch never finished")

    def audit(self):
        p = self.data / "web_audit.log"
        return p.read_text() if p.exists() else ""


class LinkTests(BulkBase):
    def test_board_root_for_known_ats(self):
        f = bulk_add.board_link
        self.assertEqual(f("https://boards.greenhouse.io/acmewidgets/jobs/123"), "https://boards.greenhouse.io/acmewidgets")
        self.assertEqual(f("https://jobs.lever.co/northwind/abc-123/apply"), "https://jobs.lever.co/northwind")
        self.assertEqual(f("https://jobs.ashbyhq.com/zed/9f8e"), "https://jobs.ashbyhq.com/zed")
        self.assertEqual(f("https://jobs.smartrecruiters.com/Foo/743999-eng"), "https://jobs.smartrecruiters.com/Foo")
        self.assertEqual(f("https://apply.workable.com/bar/j/ABC/"), "https://apply.workable.com/bar")
        self.assertEqual(f("https://acme.wd3.myworkdayjobs.com/en-US/Careers/job/Toronto/Dev_R1"),
                         "https://acme.wd3.myworkdayjobs.com/en-US/Careers")
        self.assertEqual(f("https://careers.example.com/jobs/12?x=1"), "https://careers.example.com/jobs/12?x=1")
        self.assertEqual(f("ftp://x.example"), "")
        self.assertEqual(f("http://127.0.0.1/x"), "")


class BulkAddTests(BulkBase):
    def test_mixed_success_failure_duplicate_and_one_sheet_write(self):
        good1 = self.suggest("Northwind Labs", "https://boards.greenhouse.io/northwind/jobs/1")
        good2 = self.suggest("Zed Systems", "https://careers.zed.example/jobs")
        bad = self.suggest("Bad Link Inc", "https://careers.bad.example/x")
        dup = self.suggest("Dupe Co", "https://careers.dupe.example")
        self.write_sheet(OLD + b"Dupe Co,https://careers.dupe.example,yes,\r\n")  # on the sheet, not imported yet
        old = self.sheet.read_bytes()
        gone = self.suggest("Private Co", "http://127.0.0.1/jobs")
        _, s = self.run_batch([good1, good2, bad, dup, gone])
        self.assertEqual((s["added"], s["unreadable"], s["duplicate"]), (2, 2, 1))
        self.assertEqual(s["results"], {good1: "added", good2: "added", bad: "unreadable", dup: "duplicate", gone: "unreadable"})
        self.assertIn(("Northwind Labs", "https://boards.greenhouse.io/northwind"), self.seen)  # board root, not the posting
        self.assertNotIn("Dupe Co", [n for n, _ in self.seen])  # a duplicate is never tested
        self.assertFalse([1 for n, _ in self.seen if n == "Private Co"])  # the private-address guard stops it before any test
        left = [x["name_key"] for x in self.db.lead_suggestions()]
        self.assertEqual(sorted(left), sorted([bad, gone]))  # added and duplicate leave; unreadable stay
        names = {c.name for c in self.db.list_companies(active_only=False)}
        self.assertTrue({"Northwind Labs", "Zed Systems"} <= names)
        self.assertNotIn("Bad Link Inc", names)
        new = self.sheet.read_bytes()
        self.assertTrue(new.startswith(old))
        self.assertTrue(new.startswith(b"\xef\xbb\xbf"))
        self.assertEqual(new.count(b"\r\n"), old.count(b"\r\n") + 2)
        self.assertNotIn(b"\n", new.replace(b"\r\n", b""))  # CRLF kept, no bare LF
        self.assertEqual(len(list(self.data.glob("Companies.csv.bak-before-add-*"))), 1)
        self.assertIn("company_add_bulk 5", self.audit())

    def test_only_a_successful_test_adds(self):
        k = self.suggest("Bad Quiet", "https://careers.q.example")
        _, s = self.run_batch([k])
        self.assertEqual((s["added"], s["unreadable"]), (0, 1))
        self.assertEqual(self.sheet.read_bytes(), OLD)
        self.assertEqual(list(self.data.glob("Companies.csv.bak-*")), [])

    def test_zero_openings_but_valid_board_counts(self):
        self.app.previewer = lambda *a: {"ok": True, "found": 0, "passing": 0, "samples": [], "message": ""}
        k = self.suggest("Empty Board", "https://jobs.lever.co/emptyboard/x")
        _, s = self.run_batch([k])
        self.assertEqual(s["added"], 1)

    def test_prober_crash_is_unreadable(self):
        def boom(*a):
            raise RuntimeError("x")
        self.app.previewer = boom
        k = self.suggest("Boom Co", "https://careers.boom.example")
        _, s = self.run_batch([k])
        self.assertEqual((s["added"], s["unreadable"]), (0, 1))

    def test_two_with_one_board_add_only_one(self):
        a = self.suggest("Twin One", "https://boards.greenhouse.io/twin/jobs/1")
        b = self.suggest("Twin Two", "https://boards.greenhouse.io/twin/jobs/2")
        _, s = self.run_batch([a, b])
        self.assertEqual((s["added"], s["duplicate"]), (1, 1))

    def test_tested_in_background_status_has_progress(self):
        gate = threading.Event()

        def slow(db, settings, crit, name, url):
            gate.wait(5)
            return {"ok": True}
        self.app.previewer = slow
        k = self.suggest("Slow Co", "https://careers.slow.example")
        st, j = self.api("/api/suggestions/bulk-add", {"keys": [k]}, self.token, self.csrf)
        self.assertEqual(st, 200)
        _, _, body = self.request("GET", f"/api/suggestions/bulk-status?id={j['id']}", cookie=self.token)
        s = json.loads(body)
        self.assertEqual((s["state"], s["total"], s["tested"]), ("running", 1, 0))
        st2, j2 = self.api("/api/suggestions/bulk-add", {"keys": [k]}, self.token, self.csrf)
        self.assertEqual(st2, 409)  # one batch at a time
        gate.set()
        end = time.time() + 5
        while time.time() < end and json.loads(self.request("GET", "/api/suggestions/bulk-status", cookie=self.token)[2])["state"] != "done":
            time.sleep(0.02)

    def test_concurrency_cap(self):
        live, peak, lock = [0], [0], threading.Lock()

        def prober(db, settings, crit, name, url):
            with lock:
                live[0] += 1
                peak[0] = max(peak[0], live[0])
            time.sleep(0.05)
            with lock:
                live[0] -= 1
            return {"ok": True}
        self.app.previewer = prober
        keys = [self.suggest(f"Company Number {i}", f"https://careers.c{i}.example/jobs") for i in range(14)]
        _, s = self.run_batch(keys)
        self.assertEqual(s["added"], 14)
        self.assertLessEqual(peak[0], 4)
        self.assertGreaterEqual(peak[0], 2)  # it really does run in parallel

    def test_polite_pace_per_host(self):
        starts = []

        def prober(db, settings, crit, name, url):
            starts.append(time.monotonic())
            return {"ok": True}
        self.app.previewer = prober
        self.app.bulk = bulk_add.BulkRunner(host_gap=0.15)
        keys = [self.suggest(f"Same Host {i}", f"https://boards.greenhouse.io/same{i}/jobs/1") for i in range(3)]
        self.run_batch(keys)
        starts.sort()
        self.assertGreaterEqual(starts[2] - starts[0], 0.25)

    def test_sheet_without_final_newline_and_extra_columns(self):
        self.write_sheet(b"Company,Careers URL,Notes\nAcme,https://acme.example,x")
        k1, k2 = self.suggest("Alpha Works", "https://careers.alpha.example"), self.suggest("Beta Works", "https://careers.beta.example")
        self.run_batch([k1, k2])
        lines = self.sheet.read_text().split("\n")
        self.assertEqual(lines[0], "Company,Careers URL,Notes")
        self.assertEqual(lines[1], "Acme,https://acme.example,x")
        self.assertEqual({l.split(",")[0] for l in lines[2:] if l}, {"Alpha Works", "Beta Works"})
        self.assertEqual(len(list(self.data.glob("Companies.csv.bak-*"))), 1)

    def test_a_failed_atomic_write_leaves_the_sheet_untouched(self):
        k = self.suggest("Okay Co", "https://careers.okay.example")
        real = checks.os.replace

        def flaky(src, dst):
            if str(dst).endswith("Companies.csv"):
                raise OSError("disk")
            return real(src, dst)
        with mock.patch.object(checks.os, "replace", side_effect=flaky):
            _, s = self.run_batch([k])
        self.assertEqual(self.sheet.read_bytes(), OLD)
        self.assertEqual([p.name for p in self.data.glob(".Companies.csv.*.tmp")], [])


class UndoTests(BulkBase):
    def test_undo_removes_rows_and_restores_suggestions(self):
        a, b = self.suggest("Alpha Works", "https://careers.alpha.example"), self.suggest("Beta Works", "https://careers.beta.example")
        bad = self.suggest("Bad One", "https://careers.badone.example")
        jid, s = self.run_batch([a, b, bad])
        self.assertEqual(s["added"], 2)
        self.assertGreater(s["undo_left"], 500)
        self.assertEqual([x["name_key"] for x in self.db.lead_suggestions()], [bad])
        st, j = self.api("/api/suggestions/bulk-undo", {"id": jid}, self.token, self.csrf)
        self.assertEqual(st, 200, j)
        self.assertEqual(j["removed"], 2)
        self.assertEqual(self.sheet.read_bytes(), OLD)  # exactly the sheet as it was: BOM, CRLF and all
        names = {c.name for c in self.db.list_companies(active_only=False)}
        self.assertFalse(names & {"Alpha Works", "Beta Works"})
        self.assertEqual(sorted(x["name_key"] for x in self.db.lead_suggestions()), sorted([a, b, bad]))
        self.assertEqual(len(list(self.data.glob("Companies.csv.bak-before-add-*"))), 1)
        self.assertEqual(len(list(self.data.glob("Companies.csv.bak-before-undo-add-*"))), 1)
        self.assertIn("company_add_bulk_undo 2", self.audit())
        self.assertEqual(self.api("/api/suggestions/bulk-undo", {"id": jid}, self.token, self.csrf)[0], 409)  # once only

    def test_undo_expires_after_ten_minutes(self):
        k = self.suggest("Alpha Works", "https://careers.alpha.example")
        jid, _ = self.run_batch([k])
        with mock.patch.object(bulk_add.time, "time", return_value=time.time() + 601):
            st, j = self.api("/api/suggestions/bulk-undo", {"id": jid}, self.token, self.csrf)
        self.assertEqual(st, 409)
        self.assertIn("Alpha Works", {c.name for c in self.db.list_companies(active_only=False)})

    def test_undo_leaves_a_row_the_owner_edited(self):
        k = self.suggest("Alpha Works", "https://careers.alpha.example")
        jid, _ = self.run_batch([k])
        self.write_sheet(self.sheet.read_bytes().replace(b"https://careers.alpha.example", b"https://other.example"))
        st, j = self.api("/api/suggestions/bulk-undo", {"id": jid}, self.token, self.csrf)
        self.assertEqual(st, 200)
        self.assertEqual(j["sheet_rows"], 0)
        self.assertIn(b"Alpha Works", self.sheet.read_bytes())

    def test_undo_keeps_a_company_that_already_has_jobs(self):
        k = self.suggest("Alpha Works", "https://careers.alpha.example")
        jid, _ = self.run_batch([k])
        from job_applier.models import Job
        cid = checks.company_id_for("Alpha Works")
        self.db.upsert_seen_jobs([Job(Job.make_id(cid, "x", "1"), cid, "x", "1", "Engineer", url="https://e.example/1")])
        st, j = self.api("/api/suggestions/bulk-undo", {"id": jid}, self.token, self.csrf)
        self.assertEqual((j["removed"], j["kept"]), (0, 1))
        self.assertIsNotNone(self.db.get_company(cid))


class GuardTests(BulkBase):
    def test_auth_csrf_origin(self):
        k = self.suggest("Alpha Works", "https://careers.alpha.example")
        body = {"keys": [k]}
        for path in ("/api/suggestions/bulk-add", "/api/suggestions/bulk-undo"):
            self.assertEqual(self.request("POST", path, json_body=body)[0], 401)  # no cookie
            self.assertEqual(self.api(path, body, self.token, None)[0], 403)  # no CSRF header
            self.assertEqual(self.api(path, body, self.token, "wrong")[0], 403)
            st, _, _ = self.request("POST", path, json_body=body, cookie=self.token, csrf=self.csrf,
                                    headers={"Origin": "https://evil.example"})
            self.assertEqual(st, 403)
        self.assertEqual(self.request("GET", "/api/suggestions/bulk-status")[0], 401)
        self.assertEqual(self.seen, [])
        self.assertEqual(self.sheet.read_bytes(), OLD)

    def test_cap_of_200(self):
        keys = [f"k{i}" for i in range(201)]
        st, j = self.api("/api/suggestions/bulk-add", {"keys": keys}, self.token, self.csrf)
        self.assertEqual(st, 400)
        self.assertIn("200", j["message"])
        self.assertEqual(self.seen, [])
        self.assertEqual(self.api("/api/suggestions/bulk-add", {"keys": []}, self.token, self.csrf)[0], 400)
        self.assertEqual(self.api("/api/suggestions/bulk-add", {"keys": [1, 2]}, self.token, self.csrf)[0], 400)
        self.assertEqual(self.api("/api/suggestions/bulk-add", {"keys": "x"}, self.token, self.csrf)[0], 400)
        self.assertEqual(self.api("/api/suggestions/bulk-add", {"keys": ["nope"]}, self.token, self.csrf)[0], 404)

    def test_exactly_200_is_accepted(self):
        keys = [self.suggest(f"Company Number {i}", f"https://careers.c{i}.example/jobs") for i in range(200)]
        _, s = self.run_batch(keys, timeout=60)
        self.assertEqual(s["added"], 200)

    def test_name_and_link_come_from_the_saved_suggestion(self):
        k = self.suggest("Alpha Works", "https://careers.alpha.example")
        st, j = self.api("/api/suggestions/bulk-add", {"keys": [k], "name": "Evil", "url": "https://evil.example"}, self.token, self.csrf)
        self.assertEqual(st, 200)
        time.sleep(0.3)
        self.assertEqual([n for n, _ in self.seen], ["Alpha Works"])

    def test_page_has_checkboxes_buttons_and_script(self):
        self.suggest("Alpha Works", "https://careers.alpha.example")
        st, _, body = self.request("GET", "/suggestions", cookie=self.token)
        html = body.decode()
        self.assertEqual(st, 200)
        for want in ('data-pick', 'data-act="all"', 'data-act="none"', 'data-act="addsel"', 'data-act="addall"', "Add all (1)", "/static/suggestions.js"):
            self.assertIn(want, html)


class ImporterTests(BulkBase):
    def test_importer_never_adds_anything(self):
        from job_applier.config import Settings  # noqa: F401
        from tests.test_leads import CRIT, SRC, fx
        from tests.test_pipeline import criteria

        self.settings.leads = LeadsSettings(enabled=True, sources=[SRC])
        before_db = [tuple(r) for r in self.db.conn.execute("SELECT * FROM companies ORDER BY company_id")]
        called = []
        with mock.patch.object(checks, "add_companies_bulk", side_effect=lambda *a, **k: called.append(1)), \
                mock.patch.object(checks, "add_company", side_effect=lambda *a, **k: called.append(1)):
            res = suggest.fetch_leads(self.db, self.settings, criteria(**CRIT), fetch=lambda url: fx("pipe_company_role_location.md"))
        self.assertGreater(res["suggested"], 0)
        self.assertEqual(called, [])
        self.assertEqual([tuple(r) for r in self.db.conn.execute("SELECT * FROM companies ORDER BY company_id")], before_db)
        self.assertEqual(self.sheet.read_bytes(), OLD)
        self.assertEqual(list(self.data.glob("Companies.csv.bak-*")), [])
        self.assertEqual(self.app.bulk.status(), None)  # no batch was started
