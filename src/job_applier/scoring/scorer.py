"""Score jobs: LLM assessment -> code-side sanitizing -> code-computed tier.

The model's evidence claims are checked against the profile here, because a
model can cite bullet IDs that do not exist or call a requirement met without
proof. Unsupported "met" items are downgraded, never silently trusted.
"""

from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass, field, replace

from ..db import Database
from ..llm.base import JsonLLM, LLMBadOutput, LLMBudgetExceeded, LLMError, LLMUnavailable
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
# Repair rounds after an invalid reply (so at most 1 + 2 provider calls per job).
# Each one is a real provider call and so is counted by the daily request budget.
MAX_SCORE_REPAIRS = 2
UNSCORED_NOTE = "unscored, will retry next run"


@dataclass
class ScoreReport:
    scored: int = 0
    by_tier: dict[str, int] = field(default_factory=dict)
    failed: list[tuple[str, str]] = field(default_factory=list)  # (job_id, error)
    stopped_reason: str = ""
    below_keyword_cutoff: int = 0  # not sent to the LLM: too little overlap with the profile
    no_description: int = 0  # not scored: nothing to assess
    deferred: int = 0  # over the per-run cap; will be scored on a later run
    unscored: list[str] = field(default_factory=list)  # job_ids with invalid model output; retried next run


def _clean_id(raw: str) -> str:
    return raw.strip().strip("[]").strip()


def sanitize_assessment(
    a: ScoreAssessment, profile: Profile, max_years: int = 0
) -> tuple[ScoreAssessment, list[str]]:
    """Drop hallucinated bullet IDs and downgrade MET items without evidence.

    ``max_years`` (criteria.max_required_years): a requirement such as "2+ years of experience" at or under this
    limit is a reach, not a dealbreaker. The rule filter already rejects postings above the limit, so scoring must
    not veto on it too: such an item is never a dealbreaker and a GAP counts as PARTIAL."""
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
            # A claim of "met" must cite a real bullet. A bare skills-list mention is
            # weaker than demonstrated work, so it earns half credit; nothing earns none.
            if any(mentions(r.requirement, s) for s in skills):
                status = ReqStatus.PARTIAL
                notes.append(
                    f"downgraded: skill listed but no evidence bullet for requirement: {r.requirement}"
                )
            else:
                status = ReqStatus.GAP
                notes.append(f"downgraded: no evidence for requirement: {r.requirement}")
        dealbreaker = r.dealbreaker
        if max_years and (dealbreaker or status == ReqStatus.GAP):
            from ..pipeline.filter import exceeds, required_years_info

            years, plus, _ = required_years_info(r.requirement)
            if 0 < years <= max_years and not exceeds(years, plus, max_years):
                if dealbreaker:
                    dealbreaker = False
                    notes.append(f"not a dealbreaker (within the {max_years}-year limit): {r.requirement}")
                if status == ReqStatus.GAP:
                    status = ReqStatus.PARTIAL
        cleaned.append(replace(r, evidence_bullet_ids=ids, status=status, dealbreaker=dealbreaker))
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
        max_repairs=MAX_SCORE_REPAIRS,
    )
    assessment, notes = sanitize_assessment(raw, profile, criteria.max_required_years)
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

    from ..pipeline.filter import rule_block

    rescued = db.rescued_ids()
    for state in pending:
        job = state.job
        if reason := rule_block(job, criteria, rescued=job.job_id in rescued):  # never tier a job the title/years rule excludes
            db.set_stage(job.job_id, Stage.FILTERED_OUT, filter_reason=reason)
            continue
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
        except LLMBadOutput as e:
            # Not permanent: the job stays PASSED_FILTER and is picked up again next run.
            log.warning("scoring %s left unscored (%s): %s", job.job_id, UNSCORED_NOTE, e)
            report.unscored.append(job.job_id)
            report.failed.append((job.job_id, f"{UNSCORED_NOTE} ({e})"))
            continue
        except LLMError as e:
            log.warning("scoring %s failed: %s", job.job_id, e)
            report.failed.append((job.job_id, str(e)))
            continue
        db.save_score(result)
        report.scored += 1
        report.by_tier[result.tier.value] = report.by_tier.get(result.tier.value, 0) + 1
    return report


@dataclass
class RescoreChange:
    job_id: str
    old_tier: str
    new_tier: str
    old_pct: float
    new_pct: float
    stage: str = ""


@dataclass
class RescoreReport:
    candidates: int = 0  # stale jobs found (before the cap)
    selected: int = 0  # stale jobs this run will try
    deferred: int = 0
    changes: list[RescoreChange] = field(default_factory=list)  # one per re-scored job
    failed: list[tuple[str, str]] = field(default_factory=list)
    stopped_reason: str = ""

    @property
    def rescored(self) -> int:
        return len(self.changes)

    @property
    def tier_changed(self) -> list[RescoreChange]:
        return [c for c in self.changes if c.old_tier != c.new_tier]

    @property
    def dropped(self) -> list[RescoreChange]:
        order = {"fit": 0, "stretch": 1, "skip": 2}
        return [c for c in self.changes if order.get(c.new_tier, 3) > order.get(c.old_tier, 3)]

    @property
    def est_calls(self) -> tuple[int, int]:
        """(typical, worst case with repairs) provider calls for the selected jobs."""
        return self.selected, self.selected * (1 + MAX_SCORE_REPAIRS)


def stale_scored_jobs(db: Database, tiers: tuple[str, ...] = ("fit", "stretch")):
    """Open SCORED/SHORTLISTED jobs in `tiers` whose stored score came from another prompt version.

    The prompt version lives in score_json (ScoreResult.prompt_version); a score with none is stale.
    Best match first (list_jobs orders by match_pct desc).
    """
    out = []
    for s in db.list_jobs(stages=[Stage.SCORED, Stage.SHORTLISTED]):
        if not s.score_json or not s.job.description_text.strip():
            continue
        try:
            stored = json.loads(s.score_json)
        except ValueError:
            continue
        if stored.get("prompt_version") == prompts.SCORE_VERSION:
            continue
        if (s.tier.value if hasattr(s.tier, "value") else s.tier) not in tiers:
            continue
        out.append(s)
    return out


def rescore_stale(
    db: Database,
    llm: JsonLLM | None,
    profile: Profile,
    criteria: Criteria,
    *,
    max_input_chars: int,
    tiers: tuple[str, ...] = ("fit", "stretch"),
    limit: int | None = None,
    max_per_run: int = 0,
    dry_run: bool = False,
) -> RescoreReport:
    """Re-score stale jobs under the current prompt. save_score keeps user stages (SHORTLISTED/SKIPPED)."""
    stale = stale_scored_jobs(db, tiers)
    report = RescoreReport(candidates=len(stale))
    cap = min(x for x in (limit, max_per_run) if x) if (limit or max_per_run) else None
    if cap is not None and len(stale) > cap:
        report.deferred = len(stale) - cap
        stale = stale[:cap]
    report.selected = len(stale)
    if dry_run or llm is None:
        return report
    from ..pipeline.filter import rule_block

    rescued = db.rescued_ids()
    for state in stale:
        job = state.job
        if rule_block(job, criteria, rescued=job.job_id in rescued):
            continue  # excluded by the title/years rule: `refilter` moves it out, no point paying to rescore
        old_tier = state.tier.value if hasattr(state.tier, "value") else str(state.tier)
        try:
            result = score_job(
                llm, job, db.get_company(job.company_id), profile, criteria,
                max_input_chars=max_input_chars,
            )
        except LLMBudgetExceeded as e:
            report.stopped_reason = f"LLM daily budget exceeded: {e}"
            break
        except LLMUnavailable as e:
            report.stopped_reason = f"LLM unavailable (check config): {e}"
            break
        except LLMError as e:  # incl. bad output: the old score is kept, carry on
            log.warning("rescoring %s failed: %s", job.job_id, e)
            report.failed.append((job.job_id, str(e)))
            continue
        db.save_score(result)
        report.changes.append(RescoreChange(
            job.job_id, old_tier, result.tier.value, state.match_pct or 0.0, result.match_pct, state.stage.value))
    return report


def retier(db: Database, profile: Profile, criteria: Criteria) -> list[tuple[str, str, str, float, float]]:
    """Re-derive tier and match % from each open job's STORED assessment, with no model call.

    Use after a change to the sanitising rules or the thresholds in criteria.toml. User decisions (stage) are
    kept, since save_score never overrides them. Returns (job_id, old_tier, new_tier, old_pct, new_pct) for
    the jobs whose tier or percentage changed."""
    from ..validation import from_dict

    changes = []
    from ..pipeline.filter import rule_block

    rescued = db.rescued_ids()
    for state in db.list_jobs(stages=[Stage.SCORED, Stage.SHORTLISTED]):
        if not state.score_json or rule_block(state.job, criteria, rescued=state.job.job_id in rescued):
            continue
        try:
            old = from_dict(ScoreResult, json.loads(state.score_json))
        except Exception:  # noqa: BLE001 - an unreadable old score is left alone
            log.warning("retier: cannot read the stored score of %s", state.job.job_id)
            continue
        assessment, _ = sanitize_assessment(old.assessment, profile, criteria.max_required_years)
        tier, pct, met, partial, gap = compute_tier(assessment, criteria)
        if tier == old.tier and abs(pct - old.match_pct) < 1e-9:
            continue
        db.save_score(replace(old, assessment=assessment, tier=tier, match_pct=pct,
                              required_met=met, required_partial=partial, required_gap=gap))
        changes.append((state.job.job_id, old.tier.value, tier.value, old.match_pct, pct))
    return changes
