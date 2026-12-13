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
from datetime import datetime, timezone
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


def check_listing(job: Job, criteria: Criteria, *, now: datetime) -> tuple[bool, str]:
    """Return (passes, reason). ``reason`` is empty when the job passes."""
    if criteria.title_include and _first_match(job.title, criteria.title_include) is None:
        return False, "title has none of the include terms"
    if (term := _first_match(job.title, criteria.title_exclude)) is not None:
        return False, f"title excluded: '{term}'"
    if not location_ok(job, criteria):
        return False, f"location '{job.location}' not in allowed list"
    if job.remote not in criteria.allowed_remote:
        return False, f"remote type {job.remote.value} not allowed"
    return _age_ok(job, criteria, now)


# "5+ years of experience", "3-5 years' relevant experience", "minimum 4 years of professional experience"
_YEARS = re.compile(
    r"(\d{1,2})\s*(?:\+|plus)?\s*(?:(?:-|\u2013|to)\s*\d{1,2}\s*)?\+?\s*years?\b[^.\n;]{0,60}?\bexperience", re.I)
_ABOUT_THE_COMPANY = re.compile(r"\b(we|our|company|firm|founded|combined|collective|history|decades|legacy)\b", re.I)
_OPTIONAL = re.compile(r"\b(preferred|bonus|nice to have|a plus|an asset|desirable|ideally)\b", re.I)


def required_years(text: str) -> int:
    """The most years of experience a posting REQUIRES (0 when none is stated).

    Ignores years that describe the company ("we have 20 years of experience") and ones marked optional
    ("5+ years preferred"). Takes the lower end of a range ("3-5 years" -> 3), then the largest requirement.
    A heuristic: it only has to be right about the obvious cases such as "8+ years of experience"."""
    best = 0
    for m in _YEARS.finditer(text or ""):
        before = text[max(0, m.start() - 45): m.start()]
        after = re.split(r"[.;\n]", text[m.end(): m.end() + 80])[0]  # the rest of THIS clause only
        sentence_start = max(before.rfind("."), before.rfind("\n"), before.rfind(";"))
        if _ABOUT_THE_COMPANY.search(before[sentence_start + 1:]):
            continue
        if _OPTIONAL.search(before[-25:]) or _OPTIONAL.search(after):
            continue
        best = max(best, int(m.group(1)))
    return best


def check_description(job: Job, criteria: Criteria) -> tuple[bool, str]:
    """Apply ``description_exclude`` and ``max_required_years``. Passes when there is no description yet."""
    if not job.description_text:
        return True, ""
    term = _first_match(job.description_text, criteria.description_exclude)
    if term is not None:
        return False, f"description excluded: '{term}'"
    if criteria.max_required_years:
        years = required_years(job.description_text)
        if years > criteria.max_required_years:
            return False, f"requires {years}+ years of experience (limit {criteria.max_required_years})"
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
    if criteria.max_age_days <= 0 or not job.posted_at:
        return True, ""
    try:
        posted = datetime.fromisoformat(job.posted_at.strip())
    except ValueError:
        return True, ""  # unparseable date: do not drop on it
    if posted.tzinfo is None:
        posted = posted.replace(tzinfo=timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    age = (now - posted).days
    if age > criteria.max_age_days:
        return False, f"posted {age} days ago (max {criteria.max_age_days})"
    return True, ""
