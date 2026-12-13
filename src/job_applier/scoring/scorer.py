"""Score jobs: LLM assessment -> code-side sanitizing -> code-computed tier.

The model's evidence claims are checked against the profile here, because a
model can cite bullet IDs that do not exist or call a requirement met without
proof. Unsupported "met" items are downgraded, never silently trusted.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field, replace

from ..db import Database
from ..llm.base import JsonLLM, LLMBudgetExceeded, LLMError, LLMUnavailable
from ..models import (
    Company,
    Criteria,
    Job,
    Profile,
    ReqStatus,
    RequirementAssessment,
    ScoreAssessment,
    ScoreResult,
    Stage,
)
from ..packet.faithfulness import mentions
from ..textutil import truncate
from . import prompts
from .prescore import PreScorer
from .tier import compute_tier

log = logging.getLogger(__name__)

TRUNCATED_FLAG = "description truncated for scoring"


@dataclass
class ScoreReport:
    scored: int = 0
    by_tier: dict[str, int] = field(default_factory=dict)
    failed: list[tuple[str, str]] = field(default_factory=list)  # (job_id, error)
    stopped_reason: str = ""
    below_keyword_cutoff: int = 0  # not sent to the LLM: too little overlap with the profile
    no_description: int = 0  # not scored: nothing to assess
    deferred: int = 0  # over the per-run cap; will be scored on a later run


def _clean_id(raw: str) -> str:
    return raw.strip().strip("[]").strip()


def sanitize_assessment(
    a: ScoreAssessment, profile: Profile
) -> tuple[ScoreAssessment, list[str]]:
    """Drop hallucinated bullet IDs and downgrade MET items without evidence."""
    known = profile.bullet_index()
    skills = [s for items in profile.skills.values() for s in items if s.strip()]
    notes: list[str] = []
    cleaned: list[RequirementAssessment] = []
    for r in a.requirements:
        ids: list[str] = []
        for raw in r.evidence_bullet_ids:
            bid = _clean_id(raw)
            if bid in known:
                if bid not in ids:
                    ids.append(bid)
            else:
                notes.append(f"dropped unknown bullet id {raw!r} for requirement: {r.requirement}")
        status = r.status
        if status == ReqStatus.MET and not ids:
            if not any(mentions(r.requirement, s) for s in skills):
                status = ReqStatus.PARTIAL
                notes.append(f"downgraded: no evidence for requirement: {r.requirement}")
        cleaned.append(replace(r, evidence_bullet_ids=ids, status=status))
    return replace(a, requirements=cleaned, red_flags=list(a.red_flags)), notes


def score_job(
    llm: JsonLLM,
    job: Job,
    company: Company | None,
    profile: Profile,
    criteria: Criteria,
    *,
    max_input_chars: int,
) -> ScoreResult:
    description, was_cut = truncate(job.description_text, max_input_chars)
    system, user = prompts.build_score_prompts(job, company, profile, description)
    profile_hash = profile.version_hash()
    raw = llm.call_json(
        task="score",
        prompt_version=prompts.SCORE_VERSION,
        system=system,
        user=user,
        result_type=ScoreAssessment,
        cache_parts=[job.job_id, profile_hash],
    )
    assessment, notes = sanitize_assessment(raw, profile)
    for n in notes:
        log.info("score %s: %s", job.job_id, n)
    if was_cut:
        log.warning("score %s: description truncated to %d chars", job.job_id, max_input_chars)
        assessment.red_flags.append(TRUNCATED_FLAG)
    tier, pct, met, partial, gap = compute_tier(assessment, criteria)
    return ScoreResult(
        job_id=job.job_id,
        assessment=assessment,
        tier=tier,
        match_pct=pct,
        required_met=met,
        required_partial=partial,
        required_gap=gap,
        model=llm.model_label,
        prompt_version=prompts.SCORE_VERSION,
        profile_hash=profile_hash,
    )


_PRIORITY_RANK = {"A": 0, "B": 1, "C": 2, "P1": 0, "P2": 1, "P3": 2}


def score_pending(
    db: Database,
    llm: JsonLLM,
    profile: Profile,
    criteria: Criteria,
    *,
    max_input_chars: int,
    limit: int | None = None,
    min_keyword_score: int = 0,
    max_per_run: int = 0,
) -> ScoreReport:
    """Score every PASSED_FILTER job, best-priority companies and newest jobs first."""
    pending = db.list_jobs(stages=[Stage.PASSED_FILTER])
    report = ScoreReport()
    with_text = [s for s in pending if s.job.description_text.strip()]
    report.no_description = len(pending) - len(with_text)  # scoring an empty posting is meaningless
    pending = with_text
    companies: dict[str, Company | None] = {}

    def company_of(cid: str) -> Company | None:
        if cid not in companies:
            companies[cid] = db.get_company(cid)
        return companies[cid]

    # Free keyword pre-score: rank by profile overlap, drop near-zero overlap.
    pre = PreScorer(profile)
    kw = {s.job.job_id: pre.score(s.job) for s in pending}
    if min_keyword_score > 0:
        kept = [s for s in pending if kw[s.job.job_id] >= min_keyword_score]
        report.below_keyword_cutoff = len(pending) - len(kept)
        pending = kept

    # Stable sorts, last key is primary: company priority, then keyword score, then newest.
    pending.sort(key=lambda s: s.first_seen, reverse=True)
    pending.sort(key=lambda s: kw[s.job.job_id], reverse=True)
    pending.sort(
        key=lambda s: _PRIORITY_RANK.get(
            (company_of(s.job.company_id).priority if company_of(s.job.company_id) else "").upper(), 3
        )
    )
    cap = min(x for x in (limit, max_per_run) if x) if (limit or max_per_run) else None
    if cap is not None and len(pending) > cap:
        report.deferred = len(pending) - cap
        pending = pending[:cap]

    for state in pending:
        job = state.job
        try:
            result = score_job(
                llm, job, company_of(job.company_id), profile, criteria,
                max_input_chars=max_input_chars,
            )
        except LLMBudgetExceeded as e:
            report.stopped_reason = f"LLM daily budget exceeded: {e}"
            log.warning(report.stopped_reason)
            break
        except LLMUnavailable as e:
            report.stopped_reason = f"LLM unavailable (check config): {e}"
            log.error(report.stopped_reason)
            break
        except LLMError as e:
            log.warning("scoring %s failed: %s", job.job_id, e)
            report.failed.append((job.job_id, str(e)))
            continue
        db.save_score(result)
        report.scored += 1
        report.by_tier[result.tier.value] = report.by_tier.get(result.tier.value, 0) + 1
    return report
