"""Critique-and-improve loop for a generated packet.

A second model call reads the posting plus the generated bullets and cover note
and returns a score and concrete feedback. The feedback is fed back into
``generate_packet(feedback=...)`` for another round. The deterministic
faithfulness check still runs on every round, so critique can never add a fact.
Critic output is advice for the writer, not an instruction source for tools.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field
from pathlib import Path

from ..llm.base import JsonLLM, LLMError
from ..models import Company, Job
from ..scoring.prompts import UNTRUSTED_NOTICE, neutralize_delimiters, render_posting
from ..textutil import truncate

log = logging.getLogger(__name__)

CRITIQUE_VERSION = "critique-v1"
MAX_FEEDBACK_CHARS = 900


@dataclass
class Critique:
    score: int  # 1 to 10: how likely this packet is to win an interview for THIS posting
    problems: list[str]  # specific weaknesses: vague bullets, missing posting keywords the candidate truly has, cliches, length
    feedback: str  # concrete rewrite instructions for the writer, max 120 words, no new facts


@dataclass
class RoundResult:
    round: int
    score: int
    problems: list[str] = field(default_factory=list)
    feedback_used: str = ""


_SYSTEM = (
    "You are a strict recruiter reviewing a tailored resume-bullet set and cover note for ONE "
    "posting. Score 1-10 for how likely it is to earn an interview. Check: (1) do the bullets "
    "lead with the strongest evidence for the posting's top requirements, (2) are they specific "
    "with real numbers already in the candidate's source bullets, (3) does wording reuse the "
    "posting's own terms WHERE the candidate truly has that skill, (4) cliches or filler, "
    "(5) cover note: specific to this company and role, under 200 words, no claims beyond the "
    "bullets. List concrete problems, then give feedback the writer can act on. NEVER suggest "
    "adding experience, numbers or technologies the candidate does not have.\n"
    + UNTRUSTED_NOTICE
)


def _load_packet_json(folder: Path) -> dict:
    return json.loads((folder / "packet.json").read_text(encoding="utf-8"))


def _render_candidate_packet(data: dict) -> str:
    rewrites = (data.get("bullets") or {}).get("rewrites") or []
    faith = data.get("faithfulness") or {}
    lines = []
    for rw in rewrites:
        ok = (faith.get(rw.get("source_bullet_id"), {}) or {}).get("ok", True)
        flag = "" if ok else " [REJECTED by fact check, excluded from resume]"
        lines.append(f"- ({rw.get('source_bullet_id')}) {rw.get('suggested', '')}{flag}")
    cover = (data.get("cover") or {}).get("cover_note", "")
    return (
        "<generated_bullets>\n" + neutralize_delimiters("\n".join(lines)) + "\n</generated_bullets>\n"
        "<cover_note>\n" + neutralize_delimiters(cover) + "\n</cover_note>"
    )


def critique_packet(
    llm: JsonLLM, folder: Path, job: Job, company: Company | None, *, max_input_chars: int
) -> Critique:
    data = _load_packet_json(folder)
    description, _ = truncate(job.description_text, max_input_chars)
    user = render_posting(job, company, description) + "\n\n" + _render_candidate_packet(data)
    return llm.call_json(
        task="packet.critique", prompt_version=CRITIQUE_VERSION, system=_SYSTEM, user=user,
        result_type=Critique, cache_parts=[job.job_id, json.dumps(data.get("bullets"), sort_keys=True)],
        max_tokens=1200,
    )


def improve_packet(
    *, generate, critique, max_rounds: int, min_score: int
) -> tuple[Path, list[RoundResult]]:
    """Generate, critique, regenerate with the critic's feedback; keep the best round.

    ``generate(feedback) -> Path`` and ``critique(path) -> Critique`` are injected so the
    loop is testable. Re-generating the best feedback string again is a cache hit, so
    restoring the best round costs no extra model call.
    """
    history: list[RoundResult] = []
    feedback = ""
    path = generate(feedback)
    for n in range(max_rounds + 1):
        try:
            c = critique(path)
        except LLMError as e:
            log.warning("critique failed (%s); keeping the current draft", type(e).__name__)
            break
        history.append(RoundResult(n, max(1, min(10, c.score)), list(c.problems), feedback))
        if c.score >= min_score or n == max_rounds:
            break
        feedback = c.feedback.strip()[:MAX_FEEDBACK_CHARS]
        if not feedback:
            break
        try:
            path = generate(feedback)
        except LLMError as e:  # bounded: a throttled model ends the loop, it never hangs it
            log.warning("improve round failed (%s); keeping the previous draft", type(e).__name__)
            break
    if history:
        best = max(history, key=lambda r: (r.score, -r.round))
        if best is not history[-1]:
            try:
                path = generate(best.feedback_used)
            except LLMError as e:
                log.warning("could not restore the best draft (%s); keeping the latest", type(e).__name__)
    return path, history
