"""Rule-based job filter (no LLM, no I/O): cheap checks before any paid scoring.

Two stages, because descriptions are not always known up front:

* ``check_listing``: title, location, work arrangement and age (list data only).
* ``check_description``: excluded phrases in the description text.

Terms match case-insensitively on word boundaries, so "sr" matches "Sr. Engineer"
but not "Israel", and "lead" does not match "leading". Every rejection returns a
specific human-readable reason, stored with the job so criteria can be tuned.
"""

from __future__ import annotations

import re
from datetime import date, datetime, timezone
from functools import lru_cache

from ..models import Criteria, Job, Remote

# Workday shows "2 Locations" instead of names: that is "unknown", not "elsewhere".
_PLACEHOLDER_LOCATION = re.compile(r"^\d+\s+locations?$", re.I)


@lru_cache(maxsize=512)
def _term_regex(term: str) -> re.Pattern[str]:
    return re.compile(r"(?<![a-z0-9])" + re.escape(term.strip()) + r"(?![a-z0-9])", re.I)


def matches_term(text: str, term: str) -> bool:
    return bool(term.strip()) and _term_regex(term).search(text) is not None


def _first_match(text: str, terms: list[str]) -> str | None:
    return next((t for t in terms if matches_term(text, t)), None)


@lru_cache(maxsize=128)
def _code_regex(code: str) -> re.Pattern[str]:
    return re.compile(r"(?<![A-Za-z0-9])" + re.escape(code) + r"(?![A-Za-z0-9])")  # case-sensitive


def matches_location_term(text: str, term: str) -> bool:
    """Like ``matches_term``, except a short ALL-CAPS term is a region code and is case-sensitive.

    This lets ``ON`` match "Toronto, ON" without matching "on-site" or "Hybrid - on call".
    Only locations use this rule; title terms stay case-insensitive.
    """
    t = term.strip()
    if 0 < len(t) <= 3 and t.isalpha() and t.isupper():
        return _code_regex(t).search(text) is not None
    return matches_term(text, term)


# Roman-numeral level II is NOT excluded by title alone (the older checker did not treat it as senior either):
# "Software Engineer II" is kept only when the description states a requirement of 1 to 3 years. III, IV and
# "Level 3/4" and above are excluded outright via title_exclude. Junior words (intern, new grad, graduate,
# junior, entry) are never in title_exclude, so they can never trigger a title exclusion.
_LEVEL_II = re.compile(r"(?<![A-Za-z0-9])II(?![A-Za-z0-9])", re.I)


def title_block(job: Job, criteria: Criteria) -> str:
    """Why the TITLE alone rules the job out ('' when it does not). Needs no description."""
    if (term := _first_match(job.title, criteria.title_exclude)) is not None:
        return f"title excluded: '{term}'"
    if _LEVEL_II.search(job.title) and job.description_text.strip():
        years, plus, _ = required_years_info(job.title + "\n" + job.description_text)
        if not 0 < years <= 3 or exceeds(years, plus, 3):
            return "title excluded: 'II' without a stated requirement of 3 years or less"
    return ""


def rule_block(job: Job, criteria: Criteria) -> str:
    """The seniority rule (title, or required years in title+description), as a reason; '' when the job passes.

    Every stage change into scored / shortlisted / tiered / queued re-asks this, so a job the rules now exclude
    cannot reach the apply queue however it got there. It does not look at location, age or excluded phrases."""
    if reason := title_block(job, criteria):
        return reason
    ok, reason = check_description(job, criteria)
    if not ok and reason.startswith("requires "):
        return reason
    return ""


def check_listing(job: Job, criteria: Criteria, *, now: datetime) -> tuple[bool, str]:
    """Return (passes, reason). ``reason`` is empty when the job passes."""
    if criteria.title_include and _first_match(job.title, criteria.title_include) is None:
        return False, "title has none of the include terms"
    if reason := title_block(job, criteria):
        return False, reason
    if not location_ok(job, criteria):
        return False, f"location '{job.location}' not in allowed list"
    if job.remote not in criteria.allowed_remote:
        return False, f"remote type {job.remote.value} not allowed"
    return _age_ok(job, criteria, now)


# Years rule, copied from the owner's older checker: the FIRST explicit requirement in title + description
# decides. A range uses its UPPER bound ("2-4 years" = 4). "N+ years" / "N or more" means more than N, so "3+"
# is excluded and "2+" kept. "minimum / at least / requires N years" means N, so exactly 3 is kept.
# Word numbers work ("three years of experience"). Years that describe the company, and optional ones
# ("preferred", "an asset"), are skipped.
_WORDS = {"one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7, "eight": 8, "nine": 9, "ten": 10}
_NUM = r"(?:\d{1,2}|" + "|".join(_WORDS) + r")"
_YEARS = re.compile(
    r"(?<![\w.])(?P<lead>(?:minimum|min\.?|at least|requires?|with)\s+(?:of\s+)?)?"
    rf"(?P<a>{_NUM})\s*(?:\(\d+\)\s*)?"
    rf"(?:(?P<rng>-|\u2013|\u2014|to)\s*(?P<b>{_NUM})\s*)?"
    r"(?P<plus>\+|plus\b|or more\b)?\s*(?:years?|yrs?)\b"
    r"(?P<tail>[^.\n;]{0,60}?\bexperience)?", re.I)
_ABOUT_THE_COMPANY = re.compile(r"\b(we|our|company|firm|founded|combined|collective|history|decades|legacy)\b", re.I)
_OPTIONAL = re.compile(r"\b(preferred|bonus|nice to have|a plus|an asset|desirable|ideally)\b", re.I)


def _num(token: str) -> int:
    return int(token) if token.isdigit() else _WORDS[token.lower()]


def required_years_info(text: str) -> tuple[int, bool, str]:
    """(years, plus, wording) of the largest explicit requirement; (0, False, '') when none.

    ``years`` is the plain stated number (a range gives its upper bound); ``plus`` marks "N+" / "N or more".
    DEVIATION from the older checker, on purpose: it stops at the FIRST requirement, this takes the LARGEST,
    which is stricter and safer when a posting lists several. Use ``exceeds`` to compare with a limit."""
    text = text or ""
    best: tuple[int, bool, str] = (0, False, "")
    for m in _YEARS.finditer(text):
        if not (m.group("lead") or m.group("plus") or m.group("rng") or m.group("tail")):
            continue  # "3 years old", "for 5 years": not an experience requirement
        before = text[max(0, m.start() - 45): m.start()]
        after = re.split(r"[.;\n]", text[m.end(): m.end() + 80])[0]  # the rest of THIS clause only
        sentence_start = max(before.rfind("."), before.rfind("\n"), before.rfind(";"))
        if _ABOUT_THE_COMPANY.search(before[sentence_start + 1:]):
            continue
        if _OPTIONAL.search(before[-25:]) or _OPTIONAL.search(after):
            continue
        n = _num(m.group("a"))
        if m.group("b"):
            n = max(n, _num(m.group("b")))
        plus = bool(m.group("plus")) and not m.group("b")
        if (n, plus) > best[:2]:
            best = (n, plus, text[m.start(): m.end()].strip())
    return best


def exceeds(years: int, plus: bool, limit: int) -> bool:
    """Checker rule: more than ``limit`` is excluded; "N+" is excluded from N = limit up ("3+" out, "2+" in)."""
    return bool(limit) and (years > limit or (plus and years >= limit))


def required_years(text: str) -> int:
    """The plain number of years the posting REQUIRES (0 when none is stated); see ``required_years_info``."""
    return required_years_info(text)[0]


def check_description(job: Job, criteria: Criteria) -> tuple[bool, str]:
    """Apply ``description_exclude`` and ``max_required_years``. Passes when there is no description yet."""
    if not job.description_text:
        return True, ""
    term = _first_match(job.description_text, criteria.description_exclude)
    if term is not None:
        return False, f"description excluded: '{term}'"
    if criteria.max_required_years:
        years, plus, wording = required_years_info(job.title + "\n" + job.description_text)
        if exceeds(years, plus, criteria.max_required_years):
            return False, f"requires more than {criteria.max_required_years} years of experience ('{wording}')"
    return True, ""


def location_ok(job: Job, criteria: Criteria) -> bool:
    wanted = criteria.locations_include
    location = job.location.strip()
    if not wanted or not location or _PLACEHOLDER_LOCATION.fullmatch(location):
        return True  # no restriction, or we cannot tell: do not drop
    if any(matches_location_term(location, w) for w in wanted):
        return True
    return job.remote == Remote.REMOTE and any(w.strip().lower() == "remote" for w in wanted)


def _age_ok(job: Job, criteria: Criteria, now: datetime) -> tuple[bool, str]:
    """Both the rolling ``max_age_days`` and the fixed ``min_posted_date`` floor must pass.

    A missing or unparseable date is kept."""
    if not job.posted_at:
        return True, ""
    try:
        posted = datetime.fromisoformat(job.posted_at.strip())
    except ValueError:
        return True, ""  # unparseable date: do not drop on it
    if posted.tzinfo is None:
        posted = posted.replace(tzinfo=timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    if criteria.min_posted_date:
        try:
            floor = date.fromisoformat(criteria.min_posted_date.strip())
        except ValueError:
            floor = None  # a bad floor in the config must not drop everything
        if floor is not None and posted.date() < floor:
            return False, f"posted {posted.date()} before {floor}"
    if criteria.max_age_days > 0:
        age = (now - posted).days
        if age > criteria.max_age_days:
            return False, f"posted {age} days ago (max {criteria.max_age_days})"
    return True, ""
