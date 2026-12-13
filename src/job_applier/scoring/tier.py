"""Tier computation (pure, no LLM).

The model only assesses requirements; the tier is derived here so thresholds in
criteria.toml are the single place that decides FIT / STRETCH / SKIP.
"""

from __future__ import annotations

from ..models import Criteria, ReqStatus, RequirementAssessment, ScoreAssessment, Tier


def compute_tier(
    assessment: ScoreAssessment, criteria: Criteria
) -> tuple[Tier, float, int, int, int]:
    """Return (tier, match_pct, met, partial, gap) over the required items.

    If the posting has no required items, all items are used. No items at all
    means we cannot judge fit, so the job is SKIP with 0.0.
    """
    items: list[RequirementAssessment] = assessment.requirements
    if not items:
        return Tier.SKIP, 0.0, 0, 0, 0
    basis = [r for r in items if r.required] or items

    met = sum(1 for r in basis if r.status == ReqStatus.MET)
    partial = sum(1 for r in basis if r.status == ReqStatus.PARTIAL)
    gap = sum(1 for r in basis if r.status == ReqStatus.GAP)
    pct = (met + 0.5 * partial) / len(basis)

    # A dealbreaker anywhere (required or not) that is a GAP rules the job out.
    if any(r.dealbreaker and r.status == ReqStatus.GAP for r in items):
        return Tier.SKIP, pct, met, partial, gap
    if pct >= criteria.fit_threshold:
        return Tier.FIT, pct, met, partial, gap
    if pct >= criteria.stretch_threshold:
        return Tier.STRETCH, pct, met, partial, gap
    return Tier.SKIP, pct, met, partial, gap
