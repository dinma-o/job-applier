"""Per-job folders under resume_dir: naming, idempotence, lookup, migration. No LLM, browser or network."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from job_applier import autoapply as aa
from job_applier.config import Settings
from job_applier.db import Database
from job_applier.models import (Company, Job, Profile, QueueStatus, ReqStatus, RequirementAssessment,
                                ScoreAssessment, ScoreResult, Tier)
from job_applier.packet import export as ex


def _job(n=1, title="Machine Learning Engineer", company="acme"):
    return Job(job_id=f"{company}:x:{n}", company_id=company, source="x", source_job_id=str(n), title=title,
               url="https://example.invalid/1", location="Toronto", description_text="Build models.")


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.settings = Settings(root=self.tmp)
        self.profile = Profile(name="Alex Rivera")


class NamingTests(Base):
    def test_layout_and_unique_per_ref(self):
        a, b = ex.job_folder(self.settings, _job(1), "Acme"), ex.job_folder(self.settings, _job(2), "Acme")
        self.assertNotEqual(a, b)
        self.assertEqual(a.parent.name, "Acme")
        self.assertEqual(a.name, f"Machine Learning Engineer ({ex.job_ref('acme:x:1')})")
        self.assertEqual(a.parent.parent, self.settings.path("resume"))

    def test_sanitised(self):
        for evil in ("../../etc/passwd", "...hidden", "a/b\\c:d", "x" * 500, "", "‮evil\x00"):
            p = ex.job_folder(self.settings, _job(title=evil), evil)
            self.assertTrue(p.resolve().is_relative_to(self.settings.path("resume").resolve()), evil)
            for part in (p.name, p.parent.name):
                self.assertFalse(part.startswith("."))
                self.assertNotIn("/", part)
                self.assertLessEqual(len(part), 100)

    def test_unicode_kept(self):
        self.assertEqual(ex.safe_name("Zürich Ingénieur"), "Zürich Ingénieur")

    def test_existing_folder_found_after_rename(self):
        j = _job()
        old = ex.job_folder(self.settings, j, "Old Name")
        old.mkdir(parents=True)
        self.assertEqual(ex.job_folder(self.settings, j, "New Name"), old)


class ExportTests(Base):
    def _packet(self):
        d = self.tmp / "pk"
        d.mkdir()
        (d / "resume.pdf").write_bytes(b"%PDF1")
        (d / "resume.tex").write_text("v1", encoding="utf-8")
        return d

    def test_export_and_idempotent_with_prev(self):
        d, j = self._packet(), _job()
        w = ex.export_resume(self.settings, d, self.profile, "Acme", j)
        self.assertEqual(w["pdf"].name, "Alex-Rivera_Acme_Machine-Learning-Engineer.pdf")
        self.assertEqual(w["tex"].name, "resume.tex")
        self.assertEqual(w["pdf"].parent, ex.job_folder(self.settings, j, "Acme"))
        (d / "resume.tex").write_text("v2", encoding="utf-8")
        ex.export_resume(self.settings, d, self.profile, "Acme", j)
        self.assertEqual(w["tex"].read_text(), "v2")
        self.assertEqual((w["tex"].parent / "resume.prev.tex").read_text(), "v1")
        ex.export_resume(self.settings, d, self.profile, "Acme", j)  # same content: no churn
        self.assertEqual((w["tex"].parent / "resume.prev.tex").read_text(), "v1")

    def test_summary_files(self):
        j = _job()
        a = ScoreAssessment(requirements=[
            RequirementAssessment("Rust", True, ReqStatus.GAP, [], "no Rust", False),
            RequirementAssessment("Python", True, ReqStatus.MET, [], "yes", False)], summary="Good fit.", red_flags=[])
        score = ScoreResult(j.job_id, a, Tier.FIT, 0.85, 1, 0, 1, "m", "v", "h")
        folder = ex.write_job_summary(self.settings, j, "Acme", score)
        self.assertIn("Build models.", (folder / "posting.txt").read_text())
        m = (folder / "match.md").read_text()
        self.assertTrue("85%" in m and "Rust" in m and "Python" not in m.split("Top gaps")[1])

    def test_fill_plan_has_no_values(self):
        f = SimpleNamespace(label="Email", selector="#e", source="profile", value="SECRET-VALUE", needs_review=False)
        g = SimpleNamespace(label="Password", selector="#p", source="manual", value="hunter2", needs_review=True)
        plan = SimpleNamespace(page_url="https://example.invalid/apply", fills=[f], manual=[g])
        p = ex.write_fill_plan(self.settings, _job(), "Acme", plan)
        text = p.read_text()
        self.assertIn("Email -> profile", text)
        self.assertNotIn("SECRET-VALUE", text)
        self.assertNotIn("hunter2", text)

    def test_application_json_applied_is_sticky(self):
        j = _job()
        p = ex.write_application_json(self.settings, j, "Acme", queue_status="ready_to_review")
        d = json.loads(p.read_text())
        self.assertEqual((d["ref"], d["applied"], d["queue_status"], d["company"]),
                         (ex.job_ref(j.job_id), False, "ready_to_review", "Acme"))
        ex.write_application_json(self.settings, j, "Acme", queue_status="submitted", applied=True)
        ex.write_application_json(self.settings, j, "Acme")
        d = json.loads(p.read_text())
        self.assertEqual((d["applied"], d["queue_status"]), (True, "submitted"))


class MigrateTests(Base):
    def _flat(self, *names):
        d = self.settings.path("resume")
        d.mkdir(parents=True, exist_ok=True)
        for n in names:
            (d / n).write_text("x")
        return d

    def test_dry_run_then_move(self):
        j = _job()
        d = self._flat("Alex-Rivera_Acme_Machine-Learning-Engineer.pdf", "Alex-Rivera_Acme_Machine-Learning-Engineer.tex",
                       "Alex-Rivera_Acme_Machine-Learning-Engineer_cover-note.txt", "notes.txt")
        dry = ex.migrate_flat_files(d, [(j, "Acme")], self.profile)
        self.assertEqual([m.status for m in dry], ["move"] * 3)
        self.assertEqual(len(list(d.glob("*.pdf"))), 1)  # nothing moved
        done = ex.migrate_flat_files(d, [(j, "Acme")], self.profile, dry_run=False)
        self.assertEqual([m.status for m in done], ["moved"] * 3)
        folder = ex.job_folder(self.settings, j, "Acme")
        self.assertEqual(sorted(p.name for p in folder.iterdir()),
                         ["Alex-Rivera_Acme_Machine-Learning-Engineer.pdf", "cover-note.txt", "resume.tex"])
        self.assertTrue((d / "notes.txt").exists())

    def test_ambiguous_and_unmatched_left_alone(self):
        d = self._flat("Alex-Rivera_Acme_Machine-Learning-Engineer.pdf", "Alex-Rivera_Other_Thing.pdf")
        jobs = [(_job(1), "Acme"), (_job(2), "Acme")]  # same base name -> ambiguous
        out = ex.migrate_flat_files(d, jobs, self.profile, dry_run=False)
        self.assertEqual(sorted(m.status for m in out), ["ambiguous", "unmatched"])
        self.assertEqual(len(list(d.glob("*.pdf"))), 2)

    def test_never_overwrites(self):
        j = _job()
        d = self._flat("Alex-Rivera_Acme_Machine-Learning-Engineer.pdf")
        dst = ex.job_folder(self.settings, j, "Acme")
        dst.mkdir(parents=True)
        (dst / "Alex-Rivera_Acme_Machine-Learning-Engineer.pdf").write_text("keep")
        out = ex.migrate_flat_files(d, [(j, "Acme")], self.profile, dry_run=False)
        self.assertEqual(out[0].status, "conflict")
        self.assertEqual((dst / out[0].dst.name).read_text(), "keep")
        self.assertTrue(out[0].src.exists())


class AutoapplyLookupTests(Base):
    def test_load_prepared_and_sync_status(self):
        db = Database(":memory:")
        self.addCleanup(db.close)
        db.upsert_company(Company(company_id="acme", name="Acme"))
        j = _job()
        db.upsert_seen_jobs([j])
        pk = self.tmp / "pk"
        pk.mkdir()
        (pk / "resume.pdf").write_bytes(b"%PDF")
        (pk / "packet.md").write_text("x")
        db.set_packet_path(j.job_id, str(pk / "packet.md"))
        state = db.get_job(j.job_id)
        ex.export_resume(self.settings, pk, self.profile, "Acme", j)
        ex.write_cover(self.settings, j, "Acme", "hello")
        prep = aa.load_prepared(db, state, self.settings, self.profile)
        self.assertEqual(prep.exported["pdf"].parent, ex.job_folder(self.settings, j, "Acme"))
        self.assertEqual(prep.pdf, str(prep.exported["pdf"]))
        self.assertEqual(prep.exported["cover"].name, "cover-note.txt")
        db.set_queue(j.job_id, QueueStatus.READY_TO_REVIEW, detail="d")
        p = aa.sync_status(db, self.settings, state)
        self.assertEqual(json.loads(p.read_text())["queue_status"], "ready_to_review")


if __name__ == "__main__":
    unittest.main()
