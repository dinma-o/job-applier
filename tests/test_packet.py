"""Tests for packet generation: faithfulness, generator guards, rendering and path safety."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from job_applier.config import PathSettings, Settings
from job_applier.db import Database
from job_applier.models import (
    Bullet,
    Company,
    Criteria,
    Job,
    ReqStatus,
    Stage,
    Tier,
)
from job_applier.packet import render
from job_applier.packet.faithfulness import build_vocabulary, check_rewrite
from job_applier.packet.generator import generate_packet
from job_applier.packet.models import (
    BulletRewrite,
    BulletRewrites,
    CoverAndPoints,
    FaithfulnessResult,
    GapPlan,
    InterviewPrep,
    InterviewQuestion,
    TalkingPoint,
)
from tests.test_scoring import StubLLM, assess, load_profile, make_job, req

PROFILE = load_profile()
VOCAB = build_vocabulary(PROFILE)
B1 = PROFILE.bullet_index()["northwind-1"][1]  # 40k requests per minute, 60%, C#, ASP.NET Core, Redis
B_LAB = PROFILE.bullet_index()["campus-lab-1"][1]  # 2 million readings, Python, PostgreSQL


class FaithfulnessTests(unittest.TestCase):
    def check(self, original, suggested):
        return check_rewrite(original, suggested, VOCAB)

    def test_reworded_only_passes(self):
        r = self.check(B1, "Built per-client API rate limiting in a C# ASP.NET Core service handling 40k requests per minute, "
                           "reducing abusive traffic incidents by 60%.")
        self.assertTrue(r.ok, r.unsupported)

    def test_dropping_details_passes(self):
        self.assertTrue(self.check(B1, "Implemented API rate limiting in C#.").ok)

    def test_added_number_fails(self):
        r = self.check(B1, "Implemented rate limiting handling 50k requests per minute in C#.")
        self.assertFalse(r.ok)
        self.assertTrue(any("50000" in u for u in r.unsupported))

    def test_added_percent_marker_fails(self):
        # 40 is not in the source as a percentage
        self.assertFalse(self.check(B1, "Cut incidents by 40% using C#.").ok)

    def test_added_vocab_tech_fails(self):
        r = self.check(B1, "Implemented rate limiting in C# on Kubernetes.")
        self.assertFalse(r.ok)
        self.assertTrue(any("Kubernetes" in u or "kubernetes" in u for u in r.unsupported))

    def test_vocab_tech_from_other_bullet_fails(self):
        # PostgreSQL is in the profile vocabulary but not in northwind-1
        r = self.check(B1, "Implemented rate limiting in C# backed by PostgreSQL.")
        self.assertFalse(r.ok)
        self.assertTrue(any("postgresql" in u.lower() for u in r.unsupported))

    def test_added_camelcase_unknown_tech_fails(self):
        r = self.check(B1, "Implemented rate limiting in C# using RabbitMQ.")
        self.assertFalse(r.ok)
        self.assertTrue(any("RabbitMQ" in u for u in r.unsupported))

    def test_added_allcaps_unknown_tech_fails(self):
        r = self.check(B1, "Implemented rate limiting in C# with gRPC and AWS.")
        self.assertFalse(r.ok)
        self.assertTrue(any("AWS" in u for u in r.unsupported))

    def test_special_char_token_fails(self):
        r = self.check(B1, "Implemented rate limiting with Node.js.")
        self.assertFalse(r.ok)
        self.assertTrue(any("Node.js" in u for u in r.unsupported))

    def test_sentence_start_word_ignored(self):
        self.assertTrue(self.check(B1, "Designed and implemented API rate limiting in C#.").ok)

    def test_unit_normalization(self):
        k = Bullet(id="x", text="Handled 40,000 requests per minute.", tags=[], metrics=[])
        self.assertTrue(self.check(k, "Handled 40k requests per minute.").ok)
        self.assertTrue(self.check(B1, "Handled 40,000 requests per minute in C#.").ok)
        self.assertTrue(self.check(B_LAB, "Loaded 2M sensor readings into PostgreSQL using Python.").ok)
        self.assertTrue(self.check(B_LAB, "Loaded 2,000,000 sensor readings into PostgreSQL.").ok)
        self.assertFalse(self.check(B_LAB, "Loaded 3 million sensor readings into PostgreSQL.").ok)

    def test_spelled_out_source_number_supports_digit(self):
        b = PROFILE.bullet_index()["campus-lab-2"][1]  # "from two days to one hour"
        self.assertTrue(self.check(b, "Cut Docker setup time from 2 days to 1 hour.").ok)

    def test_multiplier_marker(self):
        b = Bullet(id="y", text="Made queries 3x faster.", tags=[], metrics=[])
        self.assertTrue(self.check(b, "Sped up queries 3x.").ok)
        self.assertFalse(self.check(b, "Sped up queries 5x.").ok)

    def test_unknown_bullet_id(self):
        r = check_rewrite(None, "Anything", VOCAB)
        self.assertEqual((r.ok, r.unsupported), (False, ["unknown bullet id"]))

    def test_whole_word_matching_for_special_terms(self):
        # "C" style confusion: C# in vocab must not be triggered by plain C words, and vice versa
        b = Bullet(id="z", text="Wrote Python tools.", tags=["Python"], metrics=[])
        self.assertTrue(check_rewrite(b, "Wrote Python tools for the team.", VOCAB).ok)
        r = check_rewrite(b, "Wrote tools in C# for the team.", VOCAB)
        self.assertFalse(r.ok)

    def test_hyphen_variants_match(self):
        b = Bullet(id="h", text="Added rate limiting.", tags=["rate limiting"], metrics=[])
        self.assertTrue(check_rewrite(b, "Added rate-limiting.", VOCAB).ok)


# ------------------------------------------------------------- generator fixtures


def good_rewrites() -> BulletRewrites:
    return BulletRewrites(rewrites=[
        BulletRewrite("northwind-1", "Built per-client API rate limiting in C# ASP.NET Core at 40k requests per minute, "
                      "cutting abusive traffic incidents by 60%.", "matches rate limiting requirement"),
        BulletRewrite("northwind-3", "Added contract tests in C# that caught 99 breaking changes before release.", "added a fake number"),
        BulletRewrite("not-a-bullet", "Did something unrelated.", "bogus id"),
    ])


COVER = CoverAndPoints(
    cover_note="I built rate limiting in a C# service.",
    talking_points=[TalkingPoint("Rate limiting at 40k requests per minute", ["northwind-1"])],
)
PREP = InterviewPrep(
    questions=[InterviewQuestion("Tell me about rate limiting", "It is in the posting", ["northwind-1"], "S: ... T: ... A: ... R: ...")],
    gaps=[GapPlan("Kubernetes", "Reframe from Docker experience")],
    questions_to_ask=["How is on-call organized?"],
)
SCORE = assess(req("C# services", ids=["northwind-1"]), req("Kubernetes", status=ReqStatus.GAP))


def make_llm(label="stub:test"):
    llm = StubLLM({
        "score": SCORE,
        "packet.bullets": good_rewrites(),
        "packet.cover": COVER,
        "packet.prep": PREP,
    })
    llm.model_label = label
    return llm


class GeneratorBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.settings = Settings(root=self.root, paths=PathSettings(packets_dir="packets", digests_dir="digests"))
        self.db = Database(":memory:")
        self.addCleanup(self.db.close)
        self.addCleanup(self.db.close)
        self.crit = Criteria()

    def add_job(self, *, company_name="Acme <Corp>", title="Software Engineer", stage=Stage.SHORTLISTED, cid="acme"):
        self.db.upsert_company(Company(company_id=cid, name=company_name, why_interested="Likes their SDK"))
        job = make_job(job_id=f"{cid}:greenhouse:1", company_id=cid, title=title)
        self.db.upsert_seen_jobs([job])
        self.db.set_stage(job.job_id, stage)
        return job.job_id


class GeneratorTests(GeneratorBase):
    def test_requires_shortlisted(self):
        jid = self.add_job(stage=Stage.SCORED)
        with self.assertRaises(ValueError) as cm:
            generate_packet(self.db, make_llm(), jid, PROFILE, self.crit, self.settings)
        self.assertIn("shortlist it first", str(cm.exception))
        # force bypasses
        generate_packet(self.db, make_llm(), jid, PROFILE, self.crit, self.settings, force=True)

    def test_unknown_and_closed_job(self):
        with self.assertRaises(ValueError):
            generate_packet(self.db, make_llm(), "nope", PROFILE, self.crit, self.settings)
        jid = self.add_job()
        self.db.conn.execute("UPDATE jobs SET is_open = 0")
        with self.assertRaises(ValueError):
            generate_packet(self.db, make_llm(), jid, PROFILE, self.crit, self.settings)

    def test_files_written_inside_packets_dir_and_score_created(self):
        jid = self.add_job()
        llm = make_llm()
        path = generate_packet(self.db, llm, jid, PROFILE, self.crit, self.settings)
        base = (self.root / "packets").resolve()
        self.assertTrue(path.resolve().is_relative_to(base))
        self.assertEqual(path.name, "packet.md")
        for name in ("packet.md", "resume.html", "resume.md", "packet.json"):
            self.assertTrue((path.parent / name).is_file(), name)
        self.assertEqual(self.db.get_job(jid).packet_path, str(path))
        self.assertEqual([c["task"] for c in llm.calls], ["score", "packet.bullets", "packet.cover", "packet.prep"])
        self.assertEqual(self.db.get_job(jid).stage, Stage.SHORTLISTED)  # stage untouched
        self.assertIsNotNone(self.db.get_job(jid).tier)
        data = json.loads((path.parent / "packet.json").read_text())
        self.assertEqual(data["job_id"], jid)
        self.assertTrue(data["faithfulness"]["northwind-1"]["ok"])
        self.assertFalse(data["faithfulness"]["northwind-3"]["ok"])

    def test_existing_score_is_reused(self):
        jid = self.add_job()
        generate_packet(self.db, make_llm(), jid, PROFILE, self.crit, self.settings)
        llm2 = make_llm()
        generate_packet(self.db, llm2, jid, PROFILE, self.crit, self.settings)
        self.assertNotIn("score", [c["task"] for c in llm2.calls])
        for c in llm2.calls:
            self.assertEqual(c["cache_parts"], [jid, PROFILE.version_hash()])

    def test_resume_uses_only_passing_rewrites(self):
        jid = self.add_job()
        path = generate_packet(self.db, make_llm(), jid, PROFILE, self.crit, self.settings)
        html_text = (path.parent / "resume.html").read_text()
        md = (path.parent / "resume.md").read_text()
        self.assertIn("Built per-client API rate limiting", html_text)  # passing rewrite used
        self.assertNotIn("99 breaking changes", html_text)  # failing rewrite rejected
        self.assertNotIn("99 breaking changes", md)
        self.assertIn("Added reflection-based contract tests that caught 12 breaking changes", html_text)  # original kept
        self.assertNotIn("Did something unrelated", html_text)
        packet_md = path.read_text()
        self.assertIn("✅ passes faithfulness", packet_md)
        self.assertIn("⚠️ needs review", packet_md)
        self.assertIn("unknown bullet id", packet_md)

    def test_html_escapes_malicious_title(self):
        jid = self.add_job(title="<script>alert(1)</script>")
        path = generate_packet(self.db, make_llm(), jid, PROFILE, self.crit, self.settings)
        html_text = (path.parent / "resume.html").read_text()
        self.assertNotIn("<script>", html_text)
        self.assertIn("&lt;script&gt;alert(1)&lt;/script&gt;", html_text)

    def test_html_escapes_profile_fields_and_blocks_js_links(self):
        import dataclasses
        p = dataclasses.replace(PROFILE, name="<b>X</b>", links={"evil": "javascript:alert(1)", "ok": "https://e.com/?a=1&b=2"})
        out = render.render_resume_html(p, [], {}, title_hint="t")
        self.assertNotIn("<b>X</b>", out)
        self.assertNotIn('href="javascript', out)
        self.assertIn('href="https://e.com/?a=1&amp;b=2"', out)
        self.assertIn("Print", out.split("<html")[0])
        self.assertLess(out.index("Education"), out.index("Relevant courses"))
        self.assertGreater(out.index("Education"), out.index("Transit Arrival Predictor"))

    def test_fake_banner(self):
        jid = self.add_job()
        path = generate_packet(self.db, make_llm("fake:placeholder"), jid, PROFILE, self.crit, self.settings)
        self.assertIn("PLACEHOLDER OUTPUT", path.read_text())
        jid2 = self.add_job(cid="beta", company_name="Beta")
        path2 = generate_packet(self.db, make_llm("stub:real"), jid2, PROFILE, self.crit, self.settings)
        self.assertNotIn("PLACEHOLDER OUTPUT", path2.read_text())

    def test_truncation_banner(self):
        jid = self.add_job()
        self.db.conn.execute("UPDATE jobs SET description_text = ?", ("line\n" * 5000,))
        self.settings.llm.max_input_chars = 500
        path = generate_packet(self.db, make_llm(), jid, PROFILE, self.crit, self.settings)
        self.assertIn("too long", path.read_text())

    def test_path_traversal_in_company_name_stays_inside(self):
        jid = self.add_job(company_name="../../etc", title="../../../passwd")
        path = generate_packet(self.db, make_llm(), jid, PROFILE, self.crit, self.settings)
        self.assertTrue(path.resolve().is_relative_to((self.root / "packets").resolve()))
        self.assertFalse((self.root.parent / "etc").exists())

    def test_packet_dir_assertion(self):
        job = make_job()
        d = render.packet_dir(self.settings, "../..", job)
        self.assertTrue(d.is_relative_to((self.root / "packets").resolve()))

    def test_markdown_table_escapes_pipes(self):
        jid = self.add_job()
        score = assess(req("Knows A | B", ids=["northwind-1"]))
        llm = make_llm()
        llm.answers["score"] = score
        path = generate_packet(self.db, llm, jid, PROFILE, self.crit, self.settings)
        self.assertIn("Knows A \\| B", path.read_text())


if __name__ == "__main__":
    unittest.main()
