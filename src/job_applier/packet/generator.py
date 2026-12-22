"""Generate a per-job application packet with three LLM calls.

Flow: validate the job -> get (or compute) the score -> bullets, cover note and
interview prep calls -> deterministic faithfulness check on every rewrite ->
render files -> record the packet path. Model output only ever becomes
validated dataclasses and text in files under the packets dir.
"""

from __future__ import annotations

import dataclasses
import json
import logging
from pathlib import Path

from ..config import Settings
from ..db import Database, now_iso
from ..llm.base import JsonLLM, LLMBudgetExceeded, LLMRateLimited
from ..models import Criteria, Profile, ScoreResult, Stage
from ..scoring import scorer
from ..textutil import strip_citations, truncate
from ..validation import ValidationError, from_dict
from . import guidance, latex, prompts
from .export import write_job_summary
from .faithfulness import build_vocabulary, check_rewrite
from .models import BulletRewrites, CoverAndPoints, FaithfulnessResult, InterviewPrep, Packet
from .render import write_packet

log = logging.getLogger(__name__)

SHORTLIST_HINT = (
    "shortlist it first: set decision=shortlist in the Jobs tab or run `./run shortlist <job_id>`"
)


def _load_score(score_json: str) -> ScoreResult | None:
    if not score_json:
        return None
    try:
        return from_dict(ScoreResult, json.loads(score_json))
    except (ValueError, ValidationError):
        log.warning("stored score is unreadable; rescoring")
        return None


def generate_packet(
    db: Database,
    llm: JsonLLM,
    job_id: str,
    profile: Profile,
    criteria: Criteria,
    settings: Settings,
    *,
    force: bool = False,
    feedback: str = "",
) -> Path:
    """``feedback`` is optional free-text style feedback for THIS packet (see packet/guidance.py)."""
    state = db.get_job(job_id)
    if state is None:
        raise ValueError(f"unknown job: {job_id}")
    if not state.is_open:
        raise ValueError(f"job {job_id} is closed (no longer on the company's board)")
    if state.stage != Stage.SHORTLISTED and not force:
        raise ValueError(f"job {job_id} is in stage '{state.stage.value}'; {SHORTLIST_HINT}")

    job = state.job
    company = db.get_company(job.company_id)
    max_chars = settings.llm.max_input_chars

    score = _load_score(state.score_json)
    if score is None:
        score = scorer.score_job(llm, job, company, profile, criteria, max_input_chars=max_chars)
        db.save_score(score)

    description, truncated = truncate(job.description_text, max_chars)
    notes: list[str] = []
    if truncated:
        notes.append("job description truncated before generation")
    cache_parts = [job_id, profile.version_hash()]
    # Style advice only; the fact check below still rejects any added fact.
    style, style_notes = guidance.render_guidance(guidance.load_guidance(settings), feedback, settings.guidance)
    notes.extend(style_notes)

    system, user = prompts.build_bullets_prompts(job, company, profile, description, style)
    bullets = llm.call_json(
        task="packet.bullets", prompt_version=prompts.BULLETS_VERSION,
        system=system, user=user, result_type=BulletRewrites, cache_parts=cache_parts,
    )
    system, user = prompts.build_cover_prompts(job, company, profile, description, style)
    try:
        cover = llm.call_json(
            task="packet.cover", prompt_version=prompts.COVER_VERSION,
            system=system, user=user, result_type=CoverAndPoints, cache_parts=cache_parts,
        )
    except (LLMRateLimited, LLMBudgetExceeded) as e:
        # Never block the whole application on the cover note: continue without one.
        msg = f"cover note skipped: model unavailable ({type(e).__name__}); write one by hand if needed"
        log.warning("packet.cover: %s", msg)
        notes.append(msg)
        cover = CoverAndPoints(cover_note="", talking_points=[])
    system, user = prompts.build_prep_prompts(job, company, profile, description, score)
    prep = llm.call_json(
        task="packet.prep", prompt_version=prompts.PREP_VERSION,
        system=system, user=user, result_type=InterviewPrep, cache_parts=cache_parts,
    )

    cover.cover_note = strip_citations(cover.cover_note)  # IDs are for the fact check, not for recruiters
    faithfulness, bullets = _check_all(bullets, profile, notes)
    packet = Packet(
        job_id=job_id, bullets=bullets, cover=cover, prep=prep, faithfulness=faithfulness,
        generated_at=now_iso(), model=llm.model_label, truncated=truncated, notes=notes,
    )
    path = write_packet(settings, packet, job, company, score, profile)
    db.set_packet_path(job_id, str(path))
    try:  # posting.txt + match.md beside the resume; best effort, never loses the packet
        write_job_summary(settings, job, company.name if company else job.company_id, score)
    except (OSError, ValueError) as e:
        log.warning("job folder summary skipped: %s", e)
    if settings.resume.latex:
        # After the core files and the DB record, so a template problem never loses a packet.
        try:
            city = latex.resume_city(job.location)  # the location line follows the job's city (owner, 2026-12-22)
            shown = dataclasses.replace(profile, location=city) if city else profile
            latex.write_resume_tex(settings, path.parent, shown, bullets.rewrites, faithfulness)
        except latex.LatexError as e:
            log.warning("LaTeX resume skipped: %s", e)
    return path


def _check_all(
    bullets: BulletRewrites, profile: Profile, notes: list[str]
) -> tuple[dict[str, FaithfulnessResult], BulletRewrites]:
    """Faithfulness-check each rewrite; drop repeats of the same source bullet."""
    index = profile.bullet_index()
    vocab = build_vocabulary(profile)
    results: dict[str, FaithfulnessResult] = {}
    kept = []
    for rw in bullets.rewrites:
        if rw.source_bullet_id in results:
            notes.append(f"duplicate rewrite for {rw.source_bullet_id} ignored")
            continue
        entry = index.get(rw.source_bullet_id)
        results[rw.source_bullet_id] = check_rewrite(entry[1] if entry else None, rw.suggested, vocab)
        kept.append(rw)
    failed = [k for k, v in results.items() if not v.ok]
    if failed:
        notes.append(f"{len(failed)} rewrite(s) failed faithfulness and are excluded from the resume")
    return results, BulletRewrites(rewrites=kept)
