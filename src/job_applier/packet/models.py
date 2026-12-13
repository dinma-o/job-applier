"""Packet dataclasses.

The first group is LLM-facing and obeys the models.py header rule (str, int,
float, bool, StrEnum, list, nested dataclasses; no Optional, no dict). ``Packet``
is assembled in code and never sent to a model.
"""

from __future__ import annotations

from dataclasses import dataclass, field


# ------------------------------------------------------------------ LLM-facing


@dataclass
class BulletRewrite:
    source_bullet_id: str  # profile bullet ID this rewrite is based on
    suggested: str  # the reworded bullet (max 30 words)
    rationale: str  # why this bullet matters for the posting


@dataclass
class BulletRewrites:
    rewrites: list[BulletRewrite]  # the 4 to 8 most relevant bullets


@dataclass
class TalkingPoint:
    point: str
    bullet_ids: list[str]


@dataclass
class CoverAndPoints:
    cover_note: str  # at most 200 words
    talking_points: list[TalkingPoint]


@dataclass
class InterviewQuestion:
    question: str
    why_likely: str
    story_bullet_ids: list[str]
    answer_outline: str  # STAR outline


@dataclass
class GapPlan:
    requirement: str
    approach: str


@dataclass
class InterviewPrep:
    questions: list[InterviewQuestion]
    gaps: list[GapPlan]
    questions_to_ask: list[str]


# ----------------------------------------------------------------- code-built


@dataclass
class FaithfulnessResult:
    ok: bool
    unsupported: list[str] = field(default_factory=list)


@dataclass
class Packet:
    job_id: str
    bullets: BulletRewrites
    cover: CoverAndPoints
    prep: InterviewPrep
    # keyed by BulletRewrite.source_bullet_id
    faithfulness: dict[str, FaithfulnessResult]
    generated_at: str
    model: str
    truncated: bool = False
    notes: list[str] = field(default_factory=list)
