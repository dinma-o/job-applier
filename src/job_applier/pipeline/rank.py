"""Free, deterministic ranking of the Board's roles (no model, no network, no DB column).

``rank_job`` scores one role 0-100 from signals already on the row and returns a short plain-English "why".
``rank_roles`` drops hidden roles, scores the rest and orders them best first. Rank is a guide, never a filter:
nothing is removed because of a low score. The "why" is built from fixed phrases only (no posting text goes into
it), so it carries no third-party text and nothing private.

Factors (default weights, overridable with ``weights``):

* early-career wording      +25 in the title (new grad, 2026/2027, university, entry, junior, associate, intern,
                            "Engineer I"); +15 when only the description welcomes new graduates
* years required            +20 none stated or 0-1, +12 for 2, +4 for 3, 0 above
* skill overlap             up to +25, from the free profile pre-score (``scorer``), saturating at 12 hits
* recency                   up to +15, falling in a straight line to 0 at 30 days (posted date, else first seen)
* company priority          +10 for P1/A, +5 for P2/B
* closing soon              +5 when the posting closes within 7 days
* penalties                 -5 for each stretch flag (clearance, term/contract, globally remote)
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Callable, Iterable

from ..models import Job
from .filter import _WELCOMES_GRADS

DEFAULT_WEIGHTS: dict[str, float] = {
    "early_career_title": 25, "early_career_text": 15,
    "years_none": 20, "years_two": 12, "years_three": 4,
    "skills_max": 25, "skills_saturation": 12,
    "recency_max": 15, "recency_days": 30,
    "priority_high": 10, "priority_mid": 5,
    "closing_soon": 5, "closing_days": 7,
    "penalty_per_flag": 5,
    "band_high": 50, "band_medium": 34,  # fixed from the real score spread: Strong is about the top quarter, OK the next 40%
    "why_max_chars": 46,  # one short line on the Board row (the full reason is in the details panel)
}

# "I" as a level is only a level when written as a capital I after a role word; keep that part case-sensitive.
_LEVEL_I = re.compile(r"\b(?:engineer|developer|analyst|programmer|scientist|level|SWE|SDE)[\s,\-]+(?:I|1)(?![\w.#+-])", re.I)
_LEVEL_I_CAP = re.compile(r"[\s,\-](?:I|1)(?![\w.#+-])")
_PRIORITY = {"P1": "high", "A": "high", "P2": "mid", "B": "mid"}


@dataclass
class RankResult:
    score: int = 0
    band: str = "Low"  # High / Medium / Low: what the UI shows instead of a fake-precise number
    why: str = ""  # one short line that leads with what sets this role apart (fits the Board row)
    why_full: str = ""  # the general reason, for the details panel
    parts: list[tuple[str, int]] = field(default_factory=list)  # (signal key, points) for tests and debugging
    closing_soon: bool = False


def _w(weights: dict[str, float] | None) -> dict[str, float]:
    return {**DEFAULT_WEIGHTS, **(weights or {})}


def _parse(ts: str) -> datetime | None:
    try:
        d = datetime.fromisoformat((ts or "").strip())
    except ValueError:
        return None
    return d if d.tzinfo else d.replace(tzinfo=timezone.utc)


def early_career_title(title: str) -> bool:
    """True when the title carries new-grad / entry wording ("Engineer I" counts, "Engineer II" does not)."""
    t = title or ""
    if re.search(r"\b(new[- ]?grads?|recent grad(?:uate)?s?|graduates?|grad program|university|college|entry[- ]level|"
                 r"entry|junior|jr|(?<!senior )(?<!sr )(?<!sr\. )associate(?!\s+(?:director|vice|vp\b|principal|manager|partner|general|dean|professor|counsel|head|chief))|intern(?:ship)?s?|co-?ops?|apprentice|early career|20(?:26|27)|"
                 r"nouveau dipl[oô]m[eé]|finissants?|stagiaires?|d[eé]butant)\b", t, re.I):
        return True
    return _LEVEL_I.search(t) is not None and _LEVEL_I_CAP.search(t) is not None


def _age_days(job: Job, first_seen: str, now: datetime) -> int | None:
    when = _parse(job.posted_at) or _parse(first_seen)
    if when is None:
        return None
    return max(0, (now - when).days)


def _days_to_close(closes_at: str, now: datetime) -> int | None:
    m = re.match(r"\s*(\d{4}-\d{2}-\d{2})", closes_at or "")
    if not m:
        return None
    try:
        d = datetime.strptime(m.group(1), "%Y-%m-%d").replace(tzinfo=timezone.utc)
    except ValueError:
        return None
    return (d.date() - now.date()).days


def _ago(days: int) -> str:
    return "posted today" if days <= 0 else "posted yesterday" if days == 1 else f"posted {days} days ago"


def _skill_phrase(names: list[str]) -> str:
    if not names:
        return ""
    if len(names) == 1:
        return f"{names[0]} matches your resume"
    return f"{names[0]}, {names[1]} match your resume"  # two names at most: the line stays short


def _closes_phrase(days: int) -> str:
    return "closes today" if days <= 0 else "closes tomorrow" if days == 1 else f"closes in {days} days"


def _distinct_why(parts: list[str], limit: int) -> str:
    """Whole pieces joined with commas while they fit in ``limit`` characters. Never cut mid-word, never an ellipsis."""
    out = ""
    for p in parts:
        nxt = f"{out}, {p}" if out else p
        if len(nxt) <= limit:
            out = nxt
    return (out[0].upper() + out[1:]) if out else ""


def rank_job(job: Job, *, first_seen: str = "", years: int | None = None, flags: Iterable[str] = (),
             priority: str = "", scorer: Callable[[Job], int] | None = None, now: datetime | None = None,
             weights: dict[str, float] | None = None) -> RankResult:
    """Score one role. ``years`` is the minimum years stated (None or 0 = none stated); ``flags`` are the
    stretch notes from ``filter.stretch_flags``; ``priority`` is the company's P1/P2/P3 or A/B/C."""
    w = _w(weights)
    now = (now or datetime.now(timezone.utc))
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    pos: list[tuple[str, int, str]] = []  # (key, points, phrase)
    matched: list[str] = []

    if early_career_title(job.title):
        pos.append(("early_career", int(w["early_career_title"]), "new-grad or entry-level title"))
    elif _WELCOMES_GRADS.search(job.description_text or ""):
        pos.append(("early_career", int(w["early_career_text"]), "open to new graduates"))

    n = years or 0
    if n <= 1:
        pos.append(("years", int(w["years_none"]), "no years asked" if n == 0 else "1 year asked"))
    elif n == 2:
        pos.append(("years", int(w["years_two"]), "2 years asked"))
    elif n == 3:
        pos.append(("years", int(w["years_three"]), "3 years asked"))

    if scorer is not None:
        raw = max(0, int(scorer(job)))
        pts = round(w["skills_max"] * min(raw, w["skills_saturation"]) / w["skills_saturation"])
        if pts > 0:
            pos.append(("skills", pts, "matches your skills" if pts >= w["skills_max"] / 2 else "some skills match"))
        matcher = getattr(scorer, "matched", None)
        if matcher is not None and pts > 0:
            try:
                matched = [str(x) for x in matcher(job)]
            except Exception:  # noqa: BLE001 - a naming problem never breaks the ranking
                matched = []

    age = _age_days(job, first_seen, now)
    if age is not None and age < w["recency_days"]:
        pts = round(w["recency_max"] * (1 - age / w["recency_days"]))
        if pts > 0:
            pos.append(("recency", pts, _ago(age)))

    kind = _PRIORITY.get((priority or "").strip().upper())
    if kind == "high":
        pos.append(("priority", int(w["priority_high"]), "a marked company"))
    elif kind == "mid":
        pos.append(("priority", int(w["priority_mid"]), "a marked company"))

    to_close = _days_to_close(job.closes_at, now)
    closing = to_close is not None and 0 <= to_close <= w["closing_days"]
    if closing:
        pos.append(("closing", int(w["closing_soon"]), "closes within a week"))

    penalties = [f for f in flags if f and f != "Internship"]
    penalty = int(w["penalty_per_flag"]) * len(penalties)
    score = max(0, min(100, sum(p for _k, p, _t in pos) - penalty))
    band = "High" if score >= w["band_high"] else "Medium" if score >= w["band_medium"] else "Low"

    top = sorted(pos, key=lambda x: (-x[1], [k for k, _p, _t in pos].index(x[0])))[:2]
    why = ", ".join(t for _k, _p, t in top)
    if why:
        why = why[0].upper() + why[1:]
    note = ""
    if penalties:
        note = "a note lowers it" if len(penalties) == 1 else "notes lower it"
        why = f"{why}; {note}" if why else note[0].upper() + note[1:]
    distinct = [x for x in (_skill_phrase(matched), _closes_phrase(to_close) if closing else "",
                            "marked company" if kind else "", "posted today" if age == 0 else "") if x]
    lim = int(w["why_max_chars"])
    room = lim - (len(note) + 2 if penalties else 0)  # keep room for "a note lowers it" when there is one
    short = _distinct_why(distinct, room)
    parts = [(k, p) for k, p, _t in pos] + ([("penalty", -penalty)] if penalty else [])
    full = why or "Nothing stands out"
    if not short:  # nothing sets it apart: the general reason, kept to whole phrases that fit
        short = _distinct_why([t for _k, _p, t in top], room)
    if penalties:
        short = f"{short}; {note}" if short else note[0].upper() + note[1:]
    short = short or full
    return RankResult(score=score, band=band, why=short, why_full=full, parts=parts, closing_soon=closing)


_RANK_MEMO: dict = {}


def rank_roles(roles: list[dict], *, hidden: set[str] | frozenset[str] = frozenset(), now: datetime | None = None,
               scorer: Callable[[Job], int] | None = None, priorities: dict[str, str] | None = None,
               weights: dict[str, float] | None = None) -> list[dict]:
    """Board role rows (the dicts ``dashboard`` builds: ``state``, ``years_n``, ``flags``, ``company_id``) scored and
    ordered best first. Hidden jobs (``db.hidden_ids()``) are left out. Each kept row gains ``rank_score``,
    ``rank_band``, ``why_rank`` and ``closing_soon``. Ties: newer first, then company, title, job id, so the order
    never depends on input order."""
    now = now or datetime.now(timezone.utc)
    skey = getattr(scorer, "cache_key", None) if scorer is not None else ""
    wkey = tuple(sorted((weights or {}).items()))
    out = []
    for r in roles:
        if r["job_id"] in hidden:
            continue
        st = r["state"]
        j = st.job
        # Memo: a role's rank depends only on these inputs (criteria shows up through years and flags), so an
        # unchanged role costs nothing on the next Board load. Any edit to the job, criteria or profile changes the key.
        key = (j.job_id, j.title, j.location, j.posted_at, j.closes_at, hash(j.description_text), st.first_seen, r.get("years_n"),
               tuple(r.get("flags") or ()), (priorities or {}).get(r.get("company_id", ""), ""), wkey, now.date(), skey)
        res = _RANK_MEMO.get(key) if skey is not None else None
        if res is None:
            res = rank_job(j, first_seen=st.first_seen, years=r.get("years_n"), flags=r.get("flags") or (),
                           priority=(priorities or {}).get(r.get("company_id", ""), ""), scorer=scorer, now=now, weights=weights)
            if skey is not None:
                if len(_RANK_MEMO) > 20000:
                    _RANK_MEMO.clear()
                _RANK_MEMO[key] = res
        r["rank_score"], r["rank_band"], r["why_rank"], r["closing_soon"] = res.score, res.band, res.why, res.closing_soon
        r["why_rank_full"] = res.why_full
        out.append(r)
    out.sort(key=sort_key)
    return out


def _neg(text: str) -> tuple:
    return tuple(-ord(c) for c in text)


def sort_key(r: dict):
    st = r["state"]
    day = (st.job.posted_at or st.first_seen or "")[:19]
    return (-r["rank_score"], _neg(day), r["company"].lower(), r["title"].lower(), r["job_id"])
