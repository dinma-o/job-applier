"""`./run autoapply`: packet -> critique/improve -> named resume -> browser fill -> approval.

Everything is automatic until the submit step. Submission happens only after you
type the word ``submit`` for that specific application.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

from .config import Settings
from .db import Database
from .llm.base import JsonLLM
from .models import AppStatus, Criteria, JobState, Profile, Stage, Tier
from .packet import latex
from .packet.critique import RoundResult, critique_packet, improve_packet
from .packet.export import export_resume, resume_basename
from .packet.generator import generate_packet
from .tracker import mark_applied, shortlist

log = logging.getLogger(__name__)


@dataclass
class Prepared:
    folder: Path
    pdf: str  # path of the PDF to upload ("" if no engine)
    exported: dict[str, Path] = field(default_factory=dict)
    rounds: list[RoundResult] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)


def select_jobs(db: Database, settings: Settings, *, min_match: float, limit: int, max_years: int = 0) -> list[JobState]:
    """Open jobs worth applying to that you have not applied to: FIT at or above ``min_match``, and (unless
    turned off) STRETCH at or above the stretch minimum. FIT comes first, best match first. There is no cap
    per employer. ``max_years`` drops postings that require more years of experience than that (0 = off)."""
    from .pipeline.filter import required_years

    auto = settings.auto
    out = []
    for s in db.list_jobs(stages=[Stage.SCORED, Stage.SHORTLISTED]):
        if not s.job.description_text.strip():
            continue  # never apply on a score made without the posting text
        if db.get_application(s.job.job_id):
            continue
        pct = s.match_pct or 0
        if s.tier == Tier.FIT:
            if pct < min_match:
                continue
        elif s.tier == Tier.STRETCH and auto.include_stretch:
            if pct < auto.stretch_min_match_pct:
                continue
        else:
            continue
        if max_years and required_years(s.job.description_text) > max_years:
            continue  # a reach is fine; a posting that wants 8 years is not
        out.append(s)
    out.sort(key=lambda s: (s.tier != Tier.FIT, -(s.match_pct or 0)))
    return out[:limit]


def application_url(job, company) -> str:
    """Where the form lives. Greenhouse jobs on a company's own site (stripe.com/jobs?gh_jid=...)
    embed the form in a way that is hard to drive, so go straight to the hosted board."""
    if job.source == "greenhouse" and company is not None:
        token = str((company.ats_config or {}).get("token", "")).strip()
        if token.replace("-", "").replace("_", "").isalnum() and job.source_job_id.isdigit():
            return f"https://job-boards.greenhouse.io/{token}/jobs/{job.source_job_id}"
    return job.apply_url or job.url


def prepare(
    db: Database, llm: JsonLLM, state: JobState, profile: Profile, criteria: Criteria,
    settings: Settings, *, critique: bool = True, log_fn: Callable[[str], None] = print,
) -> Prepared:
    job_id = state.job.job_id
    if state.stage != Stage.SHORTLISTED:
        shortlist(db, job_id)  # the model rated it FIT; automation shortlists it
    company = db.get_company(state.job.company_id)
    name = company.name if company else state.job.company_id

    def gen(feedback: str) -> Path:
        return generate_packet(db, llm, job_id, profile, criteria, settings, force=True, feedback=feedback)

    if critique:
        path, rounds = improve_packet(
            generate=gen,
            critique=lambda p: critique_packet(llm, p.parent, state.job, company,
                                               max_input_chars=settings.llm.max_input_chars),
            max_rounds=settings.auto.critique_rounds, min_score=settings.auto.critique_min_score,
        )
        for r in rounds:
            log_fn(f"  critique round {r.round}: {r.score}/10" + (f" - {r.problems[0]}" if r.problems else ""))
    else:
        path, rounds = gen(""), []

    folder = path.parent
    notes: list[str] = []
    pdf = ""
    if settings.resume.latex and (folder / latex.TEX_NAME).is_file():
        result = latex.fit_to_page(settings, folder, profile)
        if result.ok:
            pdf = str(folder / latex.PDF_NAME)
            notes.extend(result.warnings)
        else:
            notes.append(f"LaTeX not built: {result.message}")
    exported = export_resume(settings, folder, profile, name, state.job)
    if "pdf" in exported:
        pdf = str(exported["pdf"])
    cover = _cover_text(folder)
    if cover:
        dst = settings.path(settings.auto.resume_dir) / f"{resume_basename(profile, name, state.job)}_cover-note.txt"
        dst.write_text(cover, encoding="utf-8")
        exported["cover"] = dst
    return Prepared(folder, pdf, exported, rounds, notes)


def load_prepared(db: Database, state: JobState, settings: Settings, profile: Profile | None = None) -> Prepared | None:
    """Rebuild a ``Prepared`` from what is already on disk, with no LLM call and no file written.

    Returns None unless the packet folder exists and holds the resume PDF, so review only
    reuses work that is complete and never overwrites a resume you may have edited."""
    fresh = db.get_job(state.job.job_id) or state
    if not fresh.packet_path:
        return None
    folder = Path(fresh.packet_path).parent
    if not (folder / latex.PDF_NAME).is_file():
        return None
    pdf = str(folder / latex.PDF_NAME)
    exported: dict[str, Path] = {}
    if profile is not None:
        company = db.get_company(state.job.company_id)
        base = resume_basename(profile, company.name if company else state.job.company_id, state.job)
        out_dir = settings.path(settings.auto.resume_dir)
        for key, suffix in (("pdf", ".pdf"), ("tex", ".tex"), ("cover", "_cover-note.txt")):
            f = out_dir / f"{base}{suffix}"
            if f.is_file():
                exported[key] = f
        if "pdf" in exported:
            pdf = str(exported["pdf"])
    return Prepared(folder, pdf, exported)


def _cover_text(folder: Path) -> str:
    try:
        return ((json.loads((folder / "packet.json").read_text(encoding="utf-8")).get("cover") or {})
                .get("cover_note", ""))
    except (OSError, ValueError):
        return ""


def record_applied(db: Database, state: JobState, prepared: Prepared, note: str) -> None:
    version = prepared.pdf and f"{prepared.pdf}"
    mark_applied(db, state.job.job_id, resume_version=version or "", notes=note)
