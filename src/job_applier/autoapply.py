"""`./run autoapply`: packet -> critique/improve -> named resume -> browser fill -> approval.

Everything is automatic until the submit step. Submission happens only after you
type the word ``submit`` for that specific application.
"""

from __future__ import annotations

import dataclasses
import json
import logging
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

from .config import Settings
from .db import Database
from .llm.base import JsonLLM
from .models import AppStatus, Criteria, JobState, Profile, Stage, Tier
from .packet import latex
from .packet.critique import RoundResult, critique_packet, improve_packet
from .packet.export import (COVER_NAME, resume_basename, export_resume, job_folder, named_pdf, write_application_json,
                            write_cover)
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


def select_jobs(db: Database, settings: Settings, *, min_match: float, limit: int, max_years: int = 0,
                criteria: Criteria | None = None) -> list[JobState]:
    """Open jobs worth applying to that you have not applied to: FIT at or above ``min_match``, and (unless
    turned off) STRETCH at or above the stretch minimum. FIT comes first, best match first. There is no cap
    per employer. ``max_years`` drops postings that require more years of experience than that (0 = off)."""
    from .pipeline.filter import exceeds, required_years_info, rule_block

    if getattr(getattr(settings, "pace", None), "mode", "auto") == "selected":  # only what the owner picked in the web app
        from .pipeline import tailor_queue

        return tailor_queue.select(db, settings, limit=limit, criteria=criteria, max_years=max_years).jobs
    if not getattr(getattr(settings, "scoring", None), "gate", True):  # the score decides nothing: rules + description + pace (pipeline/tailor_queue.py)
        from .pipeline import tailor_queue

        return tailor_queue.select(db, settings, limit=limit, criteria=criteria, max_years=max_years).jobs
    auto = settings.auto
    out = []
    rescued = db.rescued_ids()
    hidden = db.hidden_ids()
    for s in db.list_jobs(stages=[Stage.SCORED, Stage.SHORTLISTED]):
        if s.job.job_id in hidden:
            continue  # the owner hid it: never applied to on its own
        if not s.job.description_text.strip():
            continue  # never apply on a score made without the posting text
        if db.get_application(s.job.job_id):
            continue
        if criteria is not None and rule_block(s.job, criteria, rescued=s.job.job_id in rescued):
            continue  # title/years rule: never queued (refilter moves it out of the stage)
        pct = s.match_pct or 0
        if s.tier == Tier.FIT:
            if pct < min_match:
                continue
        elif s.tier == Tier.STRETCH and auto.include_stretch:
            if pct < auto.stretch_min_match_pct:
                continue
        else:
            continue
        if exceeds(*required_years_info(s.job.description_text)[:2], max_years):
            continue  # a reach is fine; a posting that wants 8 years is not
        out.append(s)
    out.sort(key=lambda s: (s.tier != Tier.FIT, -(s.match_pct or 0)))
    return out[:limit]


def application_url(job, company, override: str = "") -> str:
    """Where the form lives: the per-posting page, not a shared list URL. Greenhouse goes straight to the
    hosted board (job-boards.greenhouse.io); HiBob / UKG / Collage list URLs and a bare /apply are rewritten
    by the enrichment helper (fetchers.browser.posting_url) so the two stay in step.
    ``override`` is a link the owner gave for this one job (A114); it wins over everything and is used as given."""
    if override:
        return override
    if job.source == "greenhouse" and company is not None:
        token = str((company.ats_config or {}).get("token", "")).strip()
        if token.replace("-", "").replace("_", "").isalnum() and job.source_job_id.isdigit():
            return f"https://job-boards.greenhouse.io/{token}/jobs/{job.source_job_id}"
    url = job.apply_url or job.url
    if not url:
        return url
    m = re.match(r"^(https?://)(?:boards|job-boards)\.greenhouse\.io(/[^/?#]+/jobs/\d+)(?:[/?#].*)?$", url)
    if m:
        return f"https://job-boards.greenhouse.io{m.group(2)}"
    from .fetchers.browser import posting_url
    try:
        rewritten = posting_url(dataclasses.replace(job, url=url), company)
    except Exception:  # noqa: BLE001 - a list URL or unknown shape: keep what the job has
        rewritten = url
    return rewritten


def prepare(
    db: Database, llm: JsonLLM, state: JobState, profile: Profile, criteria: Criteria,
    settings: Settings, *, critique: bool = True, log_fn: Callable[[str], None] = print,
) -> Prepared:
    job_id = state.job.job_id
    if state.stage != Stage.SHORTLISTED:
        shortlist(db, job_id, criteria=criteria)  # the model rated it FIT; automation shortlists it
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
        exported["cover"] = write_cover(settings, state.job, name, cover)
    sync_status(db, settings, state, name)
    return Prepared(folder, pdf, exported, rounds, notes)


def sync_status(db: Database, settings: Settings, state: JobState, company_name: str = "") -> Path:
    """(Re)write the job folder's application.json from the queue row and application record.
    Call after any queue status change. Never marks applied=True from the queue alone."""
    job = state.job
    if not company_name:
        company = db.get_company(job.company_id)
        company_name = company.name if company else job.company_id
    q = db.get_queue(job.job_id)
    app = db.get_application(job.job_id)
    return write_application_json(
        settings, job, company_name, queue_status=(q["status"] if q else ""),
        queue_reason=(q["reason"] if q else ""), queue_detail=(q["detail"] if q else ""),
        applied=bool(app and app.status not in (AppStatus.DRAFT, AppStatus.WITHDRAWN)))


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
        name = company.name if company else state.job.company_id
        out = job_folder(settings, state.job, name)
        flat = settings.path(settings.auto.resume_dir)  # old layout: files directly in resume_dir
        base = resume_basename(profile, name, state.job)
        for key, f, old in (("pdf", named_pdf(settings, state.job, profile, name), flat / f"{base}.pdf"),
                            ("tex", out / "resume.tex", flat / f"{base}.tex"),
                            ("cover", out / COVER_NAME, flat / f"{base}_cover-note.txt")):
            for cand in (f, old):
                if cand.is_file():
                    exported[key] = cand
                    break
        if "pdf" in exported:
            pdf = str(exported["pdf"])
    return Prepared(folder, pdf, exported)


def _cover_text(folder: Path) -> str:
    try:
        return ((json.loads((folder / "packet.json").read_text(encoding="utf-8")).get("cover") or {})
                .get("cover_note", ""))
    except (OSError, ValueError):
        return ""


def record_applied(db: Database, state: JobState, prepared: Prepared, note: str, followup_days: int = 7) -> None:
    version = prepared.pdf and f"{prepared.pdf}"
    mark_applied(db, state.job.job_id, resume_version=version or "", notes=note, followup_days=followup_days)
