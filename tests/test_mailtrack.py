import io
import json
import sqlite3
import unittest
import urllib.error
from datetime import date, datetime, timezone
from pathlib import Path

from job_applier.mailtrack import matcher, rules, sync, track

FIX = json.loads((Path(__file__).parent / "fixtures" / "mail_items.json").read_text())
NOW = datetime(2027, 3, 3, tzinfo=timezone.utc)
TOKEN = "s3cr3t-token-value"
URL = "https://script.example.com/macros/s/ABC123/exec"


class Resp:
    def __init__(self, body, status=200):
        self.body = body if isinstance(body, bytes) else body.encode()
        self.status = status

    def read(self, n=-1):
        return self.body if n < 0 else self.body[:n]


class Opener:
    def __init__(self, body=None, exc=None, status=200):
        self.body, self.exc, self.status, self.urls = body, exc, status, []

    def open(self, req, timeout=None):
        self.urls.append(req.full_url)
        if self.exc:
            raise self.exc
        return Resp(self.body if isinstance(self.body, (bytes, str)) else json.dumps(self.body), self.status)


def feed(**over):
    d = json.loads(json.dumps(FIX))
    d.update(over)
    return d


def item(i, subject, snippet="", domain="example.com", received="2027-03-01T10:00:00Z"):
    return {"id": i, "received": received, "domain": domain, "subject": subject, "snippet": snippet}


def mkconn():
    c = sqlite3.connect(":memory:")
    c.executescript("CREATE TABLE companies(company_id TEXT, name TEXT);"
                    "CREATE TABLE jobs(job_id TEXT, company_id TEXT, title TEXT);"
                    "INSERT INTO companies VALUES('c1','Example Corp'),('c2','Acme Labs');"
                    "INSERT INTO jobs VALUES('j1','c1','Backend Engineer'),('j2','c2','Data Scientist'),"
                    "('j3','c2','Data Engineer')")
    return c


class RulesTests(unittest.TestCase):
    def test_precedence(self):
        c = rules.classify
        self.assertEqual(c("Offer letter", "unfortunately other candidates, interview"), "offer")
        self.assertEqual(c("Update", "Unfortunately we will interview other candidates"), "rejection")
        self.assertEqual(c("Interview invite", "also an assessment"), "interview")
        self.assertEqual(c("HackerRank test", "thank you for applying"), "assessment")
        self.assertEqual(c("Thank you for applying", ""), "applied")
        self.assertEqual(c("Newsletter", "weekly jobs"), "unclassified")

    def test_cues(self):
        for s in ("Pleased to offer you", "Position has been filled", "Calendly link", "Take-home project",
                  "We received your application", "CodeSignal invite", "Karat interview"):
            self.assertNotEqual(rules.classify(s), "unclassified", s)

    def test_company_role(self):
        self.assertEqual(rules.extract_company("Thank you for applying to Example Corp"), "Example Corp")
        self.assertEqual(rules.extract_company("Backend Engineer at Acme Labs"), "Acme Labs")
        self.assertEqual(rules.extract_company("Update from Globex"), "Globex")
        self.assertEqual(rules.extract_company("Application received", "acmelabs.com"), "Acmelabs")
        for ats in ("greenhouse.io", "lever.co", "jobs.ashbyhq.com", "x.myworkdayjobs.com", "icims.com",
                    "smartrecruiters.com"):
            self.assertEqual(rules.extract_company("Application received", ats), "", ats)
        self.assertEqual(rules.extract_role("Your application for Backend Engineer at Example Corp"),
                         "Backend Engineer")

    def test_field_cap(self):
        self.assertEqual(len(rules.cap("x" * 500)), 120)
        a = rules.extract_company("Role at " + "Aaaa " * 40)
        self.assertLessEqual(len(a), 120)

    def test_deadlines(self):
        r = "2027-03-01T10:00:00Z"
        self.assertEqual(rules.extract_deadline("complete within 5 days", r), ("2027-03-06", True))
        self.assertEqual(rules.extract_deadline("due March 10, 2027", r), ("2027-03-10", False))
        self.assertEqual(rules.extract_deadline("expires 12 March 2027", r), ("2027-03-12", False))
        self.assertEqual(rules.extract_deadline("by Mar 15", r), ("2027-03-15", False))
        self.assertEqual(rules.extract_deadline("due 2027-04-01", r), ("2027-04-01", False))
        self.assertEqual(rules.extract_deadline("by Jan 5", "2027-12-20T00:00:00Z"), ("2028-01-05", False))
        self.assertEqual(rules.extract_deadline("nothing here", r), ("", False))
        self.assertEqual(rules.extract_deadline("due Feb 30", r), ("", False))
        d, approx = rules.extract_deadline("by Friday", r)
        self.assertTrue(approx and d)

    def test_deadline_only_for_assessments(self):
        a = rules.analyse("Coding challenge at Example Corp", "complete within 5 days", "hackerrank.com",
                          "2027-03-01T00:00:00Z")
        self.assertEqual((a["type"], a["deadline"], a["deadline_approx"]), ("assessment", "2027-03-06", True))
        b = rules.analyse("Thank you for applying", "within 5 days", "x.com", "2027-03-01T00:00:00Z")
        self.assertEqual(b["deadline"], "")


class MatcherTests(unittest.TestCase):
    JOBS = [{"job_id": "j1", "company": "Example Corp", "title": "Backend Engineer"},
            {"job_id": "j2", "company": "Acme Labs", "title": "Data Scientist"},
            {"job_id": "j3", "company": "Acme Labs, Inc.", "title": "Data Engineer"}]

    def test_normalise(self):
        self.assertEqual(matcher.normalise_company("Example Corp."), "example")
        self.assertEqual(matcher.normalise_company("ACME Labs, Inc."), "acme labs")
        self.assertEqual(matcher.normalise_company("Foo", {"Foo": "Example Corp"}), "example")

    def test_match_role(self):
        r = matcher.match("Example, Inc", "Engineer, Backend", self.JOBS)
        self.assertEqual((r["result"], r["job_id"], r["level"]), ("match", "j1", "role"))
        self.assertGreaterEqual(r["confidence"], 0.75)

    def test_company_level(self):
        r = matcher.match("Example Corp", "", self.JOBS)
        self.assertEqual((r["result"], r["level"], r["job_id"]), ("match", "company", "j1"))

    def test_ambiguous(self):
        r = matcher.match("Acme Labs", "", self.JOBS)
        self.assertEqual(r["result"], "ambiguous")
        self.assertEqual(sorted(r["candidates"]), ["j2", "j3"])
        r = matcher.match("Acme Labs", "Data Analyst", self.JOBS)  # below threshold for both
        self.assertEqual(r["result"], "ambiguous")

    def test_none_and_alias(self):
        self.assertEqual(matcher.match("Globex", "Engineer", self.JOBS)["result"], "none")
        self.assertEqual(matcher.match("", "x", self.JOBS)["result"], "none")
        r = matcher.match("Initech", "Backend Engineer", self.JOBS, {"Initech": "Example Corp"})
        self.assertEqual(r["job_id"], "j1")

    def test_similarity(self):
        self.assertGreaterEqual(matcher.role_similarity("Senior Backend Engineer", "Backend Engineer Senior"), 0.99)
        self.assertLess(matcher.role_similarity("Designer", "Backend Engineer"), 0.75)


class FetchTests(unittest.TestCase):
    def test_ok_and_token_param(self):
        op = Opener(feed())
        items = sync.fetch_items(URL, TOKEN, op, now=NOW)
        self.assertEqual(len(items), 4)
        self.assertIn("t=", op.urls[0])

    def test_http_errors(self):
        e = urllib.error.HTTPError(URL, 500, "boom", {}, io.BytesIO(b""))
        with self.assertRaises(sync.HttpFetchError):
            sync.fetch_items(URL, TOKEN, Opener(exc=e), now=NOW)
        with self.assertRaises(sync.HttpFetchError):
            sync.fetch_items(URL, TOKEN, Opener(exc=urllib.error.URLError("dns")), now=NOW)
        with self.assertRaises(sync.HttpFetchError):
            sync.fetch_items(URL, TOKEN, Opener("{}", status=403), now=NOW)

    def test_login_page(self):
        with self.assertRaises(sync.NotJsonError) as cm:
            sync.fetch_items(URL, TOKEN, Opener("<!DOCTYPE html><html>Sign in accounts.google.com"), now=NOW)
        self.assertIn("login", str(cm.exception))
        with self.assertRaises(sync.NotJsonError):
            sync.fetch_items(URL, TOKEN, Opener("plain text"), now=NOW)

    def test_stale(self):
        with self.assertRaises(sync.StaleHeartbeatError):
            sync.fetch_items(URL, TOKEN, Opener(feed(heartbeat="2027-02-20T00:00:00Z")), now=NOW)

    def test_schema_mismatch(self):
        bad = []
        bad.append(feed(version=2))
        bad.append(feed(items="x"))
        bad.append([1, 2])
        bad.append(feed(extra=1))
        bad.append(feed(heartbeat=5))
        bad.append(feed(items=[item("a", "s", received="garbage")]))
        bad.append(feed(items=[{"id": "a"}]))
        bad.append(feed(items=[item(5, "s")]))
        bad.append(feed(items=[item("a", ["x"])]))
        bad.append(feed(items=[item("a/../b", "s")]))
        bad.append(feed(items=[item("a", "s", domain="ex ample<script>")]))
        for b in bad:
            with self.assertRaises(sync.SchemaError, msg=str(b)[:60]):
                sync.fetch_items(URL, TOKEN, Opener(b), now=NOW)

    def test_oversized(self):
        with self.assertRaises(sync.SchemaError):
            sync.fetch_items(URL, TOKEN, Opener(feed(items=[item("a", "x" * 5000)])), now=NOW)
        with self.assertRaises(sync.SchemaError):
            sync.fetch_items(URL, TOKEN, Opener(b" " * 2_500_000), now=NOW)
        with self.assertRaises(sync.SchemaError):
            sync.fetch_items(URL, TOKEN, Opener(feed(items=[item(str(i), "s") for i in range(2001)])), now=NOW)

    def test_html_injection_sanitised(self):
        items = sync.fetch_items(URL, TOKEN, Opener(feed(items=[item("a", "<script>alert(1)</script>Hi",
                                                                    "<img src=x onerror=y>")])), now=NOW)
        self.assertNotIn("<", items[0]["subject"] + items[0]["snippet"])

    def test_token_not_in_errors(self):
        for op in (Opener(exc=urllib.error.URLError(f"fail {TOKEN} {URL}")), Opener("<html>")):
            with self.assertRaises(sync.MailTrackError) as cm:
                sync.fetch_items(URL, TOKEN, op, now=NOW)
            self.assertNotIn(TOKEN, str(cm.exception))
            self.assertNotIn(URL, str(cm.exception))


class StoreTests(unittest.TestCase):
    def setUp(self):
        self.c = mkconn()
        self.items = sync.validate(feed(), now=NOW)

    def test_store_and_idempotent(self):
        r1 = sync.store(self.c, self.items, now=NOW)
        r2 = sync.store(self.c, self.items, now=NOW)
        self.assertEqual(r1["inserted"], 4)
        self.assertEqual((r2["inserted"], r2["skipped"]), (0, 4))
        self.assertEqual(self.c.execute("SELECT COUNT(*) FROM mail_events").fetchone()[0], 4)
        j = dict(self.c.execute("SELECT message_id, job_id FROM mail_events"))
        self.assertEqual(j["m1"], "j1")
        self.assertEqual(j["m2"], "j1")
        self.assertIsNone(j["m3"])
        self.assertIsNone(j["m4"])  # unmatched kept
        row = self.c.execute("SELECT deadline, deadline_approx FROM mail_events WHERE message_id='m2'").fetchone()
        self.assertEqual(row, ("2027-03-07", 1))

    def test_no_downgrade(self):
        sync.store(self.c, [item("a", "Interview at Example Corp for Backend Engineer",
                                 received="2027-03-05T00:00:00Z")], now=NOW)
        sync.store(self.c, [item("b", "Thank you for applying to Example Corp for Backend Engineer",
                                 received="2027-03-06T00:00:00Z")], now=NOW)
        st = dict(self.c.execute("SELECT message_id, status FROM mail_events"))
        self.assertEqual(st["b"], "interview")

    def test_terminal(self):
        sync.store(self.c, [item("a", "Backend Engineer at Example Corp: unfortunately not moving forward",
                                 received="2027-03-05T00:00:00Z"),
                            item("b", "Schedule an interview, Backend Engineer at Example Corp",
                                 received="2027-03-06T00:00:00Z")], now=NOW)
        st = dict(self.c.execute("SELECT message_id, status FROM mail_events"))
        self.assertEqual(st, {"a": "rejected", "b": "rejected"})

    def test_no_downgrade_regardless_of_arrival_order(self):
        sync.store(self.c, [item("b", "Thank you for applying to Example Corp for Backend Engineer",
                                 received="2027-03-06T00:00:00Z")], now=NOW)
        sync.store(self.c, [item("a", "Pleased to offer: Backend Engineer at Example Corp",
                                 received="2027-03-07T00:00:00Z")], now=NOW)
        sync.store(self.c, [item("z", "Thank you for applying to Example Corp for Backend Engineer",
                                 received="2027-03-08T00:00:00Z")], now=NOW)
        st = dict(self.c.execute("SELECT message_id, status FROM mail_events"))
        self.assertEqual((st["b"], st["a"], st["z"]), ("applied", "offer", "offer"))

    def test_summary(self):
        sync.store(self.c, self.items, now=NOW)
        s = sync.summary(self.c, today=date(2027, 3, 3))
        self.assertEqual([r["message_id"] for r in s["assessments"]], ["m2"])
        self.assertEqual({r["message_id"] for r in s["rejections"]}, {"m4"})
        self.assertEqual([r["message_id"] for r in s["awaiting"]], ["m3"])  # m1 progressed to assessment
        self.assertEqual(s["awaiting"][0]["age_days"], 2)
        self.assertEqual({r["message_id"] for r in s["unmatched"]}, {"m3", "m4"})
        self.assertEqual(s["last_sync"]["status"], "ok")
        s2 = sync.summary(self.c, today=date(2027, 3, 20))
        self.assertEqual(s2["assessments"], [])  # deadline passed

    def test_own_tables_only(self):
        c = sqlite3.connect(":memory:")
        sync.store(c, self.items, now=NOW)  # no jobs table: all unmatched, no crash
        self.assertEqual(c.execute("SELECT COUNT(*) FROM mail_events WHERE job_id IS NULL").fetchone()[0], 4)


class TrackTests(unittest.TestCase):
    def setUp(self):
        self.c = mkconn()
        self.env = {"MAILTRACK_URL": URL, "MAILTRACK_TOKEN": TOKEN}

    def test_sync_output_no_secrets(self):
        out = track.cmd_track_sync(self.c, self.env, Opener(feed()), now=NOW)
        self.assertIn("4 new", out)
        out2 = track.cmd_track_sync(self.c, self.env, Opener(feed()), now=NOW)
        self.assertIn("0 new", out2)
        for o in (out, out2, track.cmd_track_review(self.c)):
            self.assertNotIn(TOKEN, o)
            self.assertNotIn("ABC123", o)

    def test_failures_recorded_without_secrets(self):
        for op, kind in ((Opener("<html>login"), "not_json"),
                         (Opener(feed(heartbeat="2020-01-01T00:00:00Z")), "stale_heartbeat"),
                         (Opener(feed(version=9)), "schema_mismatch"),
                         (Opener(exc=urllib.error.URLError(TOKEN)), "http_error")):
            out = track.cmd_track_sync(self.c, self.env, op, now=NOW)
            self.assertIn(kind, out)
            self.assertNotIn(TOKEN, out)
            self.assertNotIn(TOKEN, track.cmd_track_review(self.c))
        self.assertEqual(sync.summary(self.c)["last_sync"]["status"], "http_error")

    def test_missing_env(self):
        self.assertIn("must be set", track.cmd_track_sync(self.c, {}, Opener(feed())))

    def test_review_and_manual_match(self):
        track.cmd_track_sync(self.c, self.env, Opener(feed()), now=NOW)
        self.assertIn("m3", track.cmd_track_review(self.c))
        self.assertIn("linked", track.cmd_track_match(self.c, "m3", "j2"))
        self.assertNotIn("m3", track.cmd_track_review(self.c))
        self.assertIn("no such", track.cmd_track_match(self.c, "nope", "j2"))


if __name__ == "__main__":
    unittest.main()
