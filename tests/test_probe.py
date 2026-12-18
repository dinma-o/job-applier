"""Offline tests for the read-only application probe (local HTML pages, fake sampler, no network)."""

from __future__ import annotations

import json
import random
import tempfile
import tomllib
import unittest
from pathlib import Path

from job_applier.apply import probe
from job_applier.apply.fields import FormField, FormSnapshot
from job_applier.apply.mapper import build_plan
from job_applier.models import Company, Job, Profile
from job_applier.validation import from_dict

try:
    from job_applier.apply.browser import _sync_playwright
    import playwright.sync_api  # noqa: F401
    HAVE_PW = True
except Exception:  # noqa: BLE001
    HAVE_PW = False

ROOT = Path(__file__).resolve().parents[1]
FIX = ROOT / "tests" / "fixtures"


def _profile() -> Profile:
    with (ROOT / "config" / "profile.example.toml").open("rb") as f:
        return from_dict(Profile, tomllib.load(f))


def _plan_fn(snapshot):
    job = Job(job_id="acme:greenhouse:1", company_id="acme", source="greenhouse", source_job_id="1",
              title="Backend Intern", description_text="x")
    return build_plan(snapshot, job=job, company=Company(company_id="acme", name="Acme"), profile=_profile(),
                      bank=[], llm=None, resume_path="")


class Sampling(unittest.TestCase):
    def _cands(self):
        out = []
        for ats, n in (("greenhouse", 20), ("lever", 3), ("workday", 2), ("browser", 1)):
            out += [probe.ProbeJob(ats, f"Co{ats}{i}", f"{ats[:2]}{i:06d}", "https://x.test/" + str(i)) for i in range(n)]
        return out

    def test_spread_and_determinism(self):
        a = probe.choose(self._cands(), 8, seed=3)
        b = probe.choose(self._cands(), 8, seed=3)
        self.assertEqual([j.ref for j in a], [j.ref for j in b])
        self.assertEqual({j.ats for j in a}, {"greenhouse", "lever", "workday", "browser"})
        self.assertLessEqual(sum(j.ats == "greenhouse" for j in a), 3)

    def test_hard_max_and_filter(self):
        many = [probe.ProbeJob("greenhouse", "C", f"r{i:07d}", "u") for i in range(200)]
        self.assertEqual(len(probe.choose(many, 500)), probe.MAX_LIMIT)
        self.assertTrue(all(j.ats == "lever" for j in probe.choose(self._cands(), 10, ats="lever")))

    def test_ats_key(self):
        self.assertEqual(probe.ats_key("jsonld", "none", "https://acme.wd5.myworkdayjobs.com/x"), "workday")
        self.assertEqual(probe.ats_key("jsonld", "none", "https://acme.com/jobs"), "browser")
        self.assertEqual(probe.ats_key("lever", "", ""), "lever")


class Judge(unittest.TestCase):
    def _judge(self, fields):
        snap = FormSnapshot(fields=fields)
        return probe.judge_form(snap, _plan_fn(snap))

    def test_ready_with_resume_upload(self):
        b, r, un = self._judge([
            FormField("#fn", "text", "First Name", required=True),
            FormField("#cv", "file", "Resume/CV", required=True)])[:3]
        self.assertEqual((b, r, un), ("ready", "ready", []))

    def test_partial_lists_labels_only_first_three(self):
        fields = [FormField(f"#q{i}", "text", f"Obscure thing {i}", required=True) for i in range(5)]
        b, r, un = self._judge(fields)[:3]
        self.assertEqual((b, r), ("partial", "no_answer"))
        self.assertEqual(un, ["Obscure thing 0", "Obscure thing 1", "Obscure thing 2"])

    def test_needs_model_and_unverified_dropdown(self):
        b, r = self._judge([FormField("#why", "textarea", "Why do you want to work here?", required=True)])[:2]
        self.assertEqual((b, r), ("ready", "needs_model"))
        b = self._judge([FormField("#c", "combobox", "Obscure widget", required=True)])[0]
        self.assertEqual(b, "partial")  # no desired value at all: not a dropdown-options problem
        b, r = self._judge([FormField("#c", "combobox", "Are you legally authorized to work in the country?",
                                            required=True)])[:2]
        self.assertIn((b, r), (("ready", "ready_dropdown_unverified"), ("ready", "ready")))

    def test_optional_fields_ignored(self):
        b, _, un = self._judge([FormField("#x", "text", "Obscure", required=False)])[:3]
        self.assertEqual((b, un), ("ready", []))


    def test_profile_missing_and_noise_labels(self):
        res = self._judge([FormField("#g", "text", "Street address", required=True),
                           FormField("#n", "text", "Address SVGs not supported by this browser.", required=True)])
        self.assertEqual(res[:2], ("partial", "label_noise"))
        self.assertEqual(res[4], ["Street address"])
        self.assertEqual(res[5], ["Address SVGs not supported by this browser."])
        self.assertNotIn("SVGs", " ".join(res[2]))
        res = self._judge([FormField("#n", "textarea", "Type your response", required=True)])
        self.assertEqual(res[:2], ("partial", "label_noise"))

    def test_ack_checkbox_and_address_are_owner_input(self):
        lab = "This role is a Hybrid position. I acknowledge"
        res = self._judge([FormField("#a", "checkbox", lab, required=True)])
        self.assertEqual(res[:2], ("ready", "owner_input"))
        self.assertIn(f"owner: {lab}", res[3])
        res = self._judge([FormField("#a", "checkbox", lab, required=True),
                           FormField("#g", "text", "Street address", required=True)])
        self.assertEqual(res[:2], ("ready", "owner_input"))
        self.assertEqual(res[4], ["Street address"])


class HtmlWallTests(unittest.TestCase):
    class _P:
        def __init__(self, text, html):
            self._t, self._h = text, html

        def content(self):
            return self._h

        def inner_text(self, sel, timeout=0):
            return self._t

    def test_datadome_empty_body(self):
        from job_applier.apply import browser as b
        html = "<script>var dd={'host':'geo.captcha-delivery.com'}</script>"
        self.assertTrue(b.html_bot_wall(self._P("", html)))
        self.assertFalse(b.html_bot_wall(self._P("x" * 500, html)))
        self.assertFalse(b.html_bot_wall(self._P("", "<p>plain</p>")))


class RunAndSummary(unittest.TestCase):
    def test_run_isolates_failures_and_pauses(self):
        jobs = [probe.ProbeJob("lever", "Acme", "aaaaaaaa", "u1"), probe.ProbeJob("ashby", "Beta", "bbbbbbbb", "u2"),
                probe.ProbeJob("lever", "Gamma", "cccccccc", "u3")]
        outcomes = {"u1": ("ready", "ready", [], []), "u3": ("partial", "needs_model", ["Why us"], [])}
        slept = []

        def fake(job):
            if job.url == "u2":
                raise RuntimeError("boom")
            return outcomes[job.url]

        res = probe.run_probe(jobs, fake, sleep=slept.append, rng=random.Random(1), log=lambda s: None)
        self.assertEqual([r.bucket for r in res], ["ready", "broken", "partial"])
        self.assertEqual(res[1].reason, "probe_error")
        self.assertEqual(len(slept), 2)
        self.assertTrue(all(2.0 <= s <= 3.0 for s in slept))
        text = probe.summarize(res, pages_visited=3)
        self.assertIn("3 page(s) visited", text)
        self.assertIn("Reached review (ready + human_expected + owner_input): 1/3 = 33%", text)
        self.assertIn("partial/needs_model", text)
        old = {"results": [{"ref": "aaaaaaaa", "bucket": "partial", "reason": "x"},
                           {"ref": "cccccccc", "bucket": "ready", "reason": "ready"}]}
        cmp = probe.compare(old, res)
        self.assertIn("improved", cmp)
        self.assertIn("regressed", cmp)
        data = probe.results_json(res, 3, 0)
        self.assertEqual(data["pages_visited"], 3)
        json.dumps(data)


@unittest.skipUnless(HAVE_PW, "playwright not installed")
class OnPages(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._cm = _sync_playwright()()
        cls.pw = cls._cm.__enter__()
        try:
            cls.browser = cls.pw.chromium.launch(headless=True)
        except Exception as e:  # noqa: BLE001
            cls._cm.__exit__(None, None, None)
            raise unittest.SkipTest(f"chromium unavailable: {e}")
        cls.tmp = tempfile.TemporaryDirectory()

    @classmethod
    def tearDownClass(cls):
        cls.browser.close()
        cls._cm.__exit__(None, None, None)
        cls.tmp.cleanup()

    def _url(self, name: str, html: str | None = None) -> str:
        if html is None:
            return (FIX / name).as_uri()
        p = Path(self.tmp.name) / name
        p.write_text(html)
        return p.as_uri()

    def _probe(self, url):
        page = self.browser.new_context().new_page()
        try:
            return probe.probe_page(page, url, _plan_fn, cap=40)
        finally:
            page.context.close()

    def test_form_page_is_not_touched(self):
        """Read-only contract: DOM identical, no input/change/key/click/submit events, nothing typed."""
        ctx = self.browser.new_context()
        page = ctx.new_page()
        page.add_init_script("""
          window.__ev = [];
          ['input','change','keydown','keypress','keyup','click','submit','focusin','paste'].forEach(function (t) {
            document.addEventListener(t, function (e) { window.__ev.push(t); }, true); });""")
        url = (FIX / "mock_form.html").as_uri()
        page.goto(url)
        snap = lambda: page.evaluate(  # noqa: E731
            "[document.documentElement.outerHTML, Array.from(document.querySelectorAll('input,textarea,select'))"
            ".map(function (e) { return [e.value, e.checked, (e.files || []).length]; })]")
        before = snap()
        bucket, reason, unfilled, _ = probe.probe_page(page, url, _plan_fn, cap=40)[:4]
        after = snap()
        events = page.evaluate("window.__ev")
        ctx.close()
        self.assertEqual(before, after)
        self.assertEqual(events, [], f"unexpected events: {events}")
        self.assertEqual((bucket, unfilled), ("partial", ["Favourite obscure framework?"]))

    def test_login_wall_is_human_expected(self):
        url = self._url("login.html", "<html><body><h1>Sign in</h1><input type=email aria-label=Email>"
                        "<input type=password aria-label=Password><button>Sign in</button></body></html>")
        self.assertEqual(self._probe(url)[:2], ("human_expected", "login"))

    def test_create_account_wall(self):
        url = self._url("acct.html", "<html><body><h1>Create account</h1><input type=email>"
                        "<input type=password></body></html>")
        self.assertEqual(self._probe(url)[:2], ("human_expected", "account_creation"))

    def test_captcha_on_form_is_ready_at_submit(self):
        url = self._url("cap.html", "<html><body><form><label for=a>First Name</label><input id=a name=fn required>"
                        "<label for=b>Last Name</label><input id=b name=ln required>"
                        "<label for=c>Email</label><input id=c name=em type=email required>"
                        "<div class='g-recaptcha'></div></form></body></html>")
        self.assertEqual(self._probe(url)[:2], ("ready", "captcha_at_submit"))

    def test_partial_form_names_labels(self):
        url = self._url("partial.html", "<html><body><form><label for=a>First Name *</label><input id=a name=fn required>"
                        "<label for=b>Last Name *</label><input id=b name=ln required>"
                        "<label for=c>Zorblax index *</label><input id=c name=z required></form></body></html>")
        bucket, reason, unfilled, _ = self._probe(url)[:4][:4]
        self.assertEqual((bucket, reason), ("partial", "no_answer"))
        self.assertEqual(unfilled, ["Zorblax index"])

    def test_closed_posting_and_empty_page_are_broken(self):
        closed = self._url("closed.html", "<html><body><h1>Sorry, this job is no longer available.</h1></body></html>")
        self.assertEqual(self._probe(closed)[:2], ("broken", "closed_posting"))
        empty = self._url("empty.html", "<html><body><h1>Careers</h1><p>Welcome.</p></body></html>")
        self.assertEqual(self._probe(empty)[:2], ("broken", "no_form"))

    def test_unreachable_is_broken(self):
        self.assertEqual(self._probe("http://127.0.0.1:9/")[:2], ("broken", "site_error"))


if __name__ == "__main__":
    unittest.main()
