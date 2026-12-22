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

from typing import NamedTuple

from ..models import Criteria, Job, Remote, Stage

# Workday shows "2 Locations" instead of names: that is "unknown", not "elsewhere". Unknown is PROVISIONAL.
_PLACEHOLDER_LOCATION = re.compile(
    r"^(?:\d+\s+locations?|(?:multiple|various|several|many)\s+locations?|locations?|n/?a|tbd|tba|unknown|none|-+)$", re.I)


CANADA_FACET = "canada_facet"  # Job.location_scope value: the list query was restricted to Canada


def is_placeholder_location(location: str) -> bool:
    return bool(_PLACEHOLDER_LOCATION.fullmatch((location or "").strip()))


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


# ---- technical-title rule (A19) ------------------------------------------------------------------------------
# Terms in criteria.toml (title_strong / title_weak / nontech_family / tech_evidence) match whole words, case-insensitive,
# hyphen/space-insensitive ("front-end" == "front end"), with a simple plural ("engineer" matches "engineers"). A trailing
# "*" means any word ending ("merchandis*"). A short ALL-CAPS term ("IT", "C") is case-sensitive.
NOT_TECHNICAL_PREFIX = "not a technical role"
TECH_PENDING_PREFIX = "technical evidence pending"


@lru_cache(maxsize=1024)
def _flex_regex(term: str) -> re.Pattern[str]:
    t = term.strip()
    star = t.endswith("*")
    t = t.rstrip("*")
    body = r"[\s\-]+".join(re.escape(w) for w in re.split(r"[\s\-]+", t) if w)
    tail = r"[a-z]*" if star else r"(?:s|es)?"
    flags = 0 if (0 < len(t) <= 2 and t.isalpha() and t.isupper()) else re.I
    if flags == 0:
        tail = ""
    return re.compile(r"(?<![A-Za-z0-9])" + body + tail + r"(?![A-Za-z0-9])", flags)


def flex_match(text: str, term: str) -> bool:
    return bool(term.strip()) and _flex_regex(term).search(text) is not None


def _flex_first(text: str, terms: list[str]) -> str | None:
    return next((t for t in terms if flex_match(text, t)), None)


def tech_rule_on(criteria: Criteria) -> bool:
    return bool(criteria.title_strong or criteria.title_weak)


def tech_evidence_count(job: Job, criteria: Criteria) -> int:
    text = (job.title or "") + "\n" + (job.description_text or "")
    return sum(1 for t in criteria.tech_evidence if flex_match(text, t))


def technical_verdict(job: Job, criteria: Criteria) -> tuple[str, str]:
    """('ok' | 'no' | 'pending', detail). Strong title word => ok. Else a non-technical family word => no. Else a
    weak word => ok only with ``evidence_min`` distinct tech_evidence words in title + description; with no
    description yet it is 'pending' (kept, re-checked when the text loads)."""
    if not tech_rule_on(criteria):
        return "ok", ""
    title = job.title or ""
    if _flex_first(title, criteria.title_strong) is not None:
        return "ok", ""
    if (n := _flex_first(title, criteria.nontech_family)) is not None:
        return "no", f"{NOT_TECHNICAL_PREFIX}: '{n}' is a non-technical family"
    weak = _flex_first(title, criteria.title_weak) or _flex_first(title, criteria.title_include)
    if weak is None:
        return "ok", ""  # not an include match at all: the include gate decides
    if not (job.description_text or "").strip():
        return "pending", f"{TECH_PENDING_PREFIX}: '{weak}' needs technical evidence in the description"
    have = tech_evidence_count(job, criteria)
    if have >= max(1, criteria.evidence_min):
        return "ok", ""
    return "no", f"{NOT_TECHNICAL_PREFIX}: '{weak}' title with only {have} technical terms (needs {criteria.evidence_min})"


def _title_gate(title: str, criteria: Criteria) -> bool:
    """True when the title has at least one include word (title_include plus the strong/weak lists)."""
    if not (criteria.title_include or tech_rule_on(criteria)):
        return True
    if _first_match(title, criteria.title_include) is not None:
        return True
    return _flex_first(title, criteria.title_strong + criteria.title_weak) is not None


def title_block(job: Job, criteria: Criteria) -> str:
    """Why the TITLE alone rules the job out ('' when it does not). Needs no description.

    II, III, IV and "Level 3/4" are excluded outright via title_exclude. Junior words (intern, new grad,
    graduate, junior, entry) are never in title_exclude, so they can never trigger a title exclusion."""
    if (term := _first_match(job.title, criteria.title_exclude)) is not None:
        return f"title excluded: '{term}'"
    return ""


def rule_block(job: Job, criteria: Criteria) -> str:
    """The seniority rule (title, or required years in title+description), as a reason; '' when the job passes.

    Every stage change into scored / shortlisted / tiered / queued re-asks this, so a job the rules now exclude
    cannot reach the apply queue however it got there. It does not look at location, age or excluded phrases."""
    if reason := title_block(job, criteria):
        return reason
    ok, reason = check_description(job, criteria)
    if not ok and reason.startswith(("requires ", STUDENT_ONLY_PREFIX)):
        return reason
    verdict, detail = technical_verdict(job, criteria)
    if verdict == "no":
        return detail
    return ""


LOCATION_UNCONFIRMED = "location unconfirmed"


def check_listing(job: Job, criteria: Criteria, *, now: datetime) -> tuple[bool, str]:
    """Return (passes, reason). ``reason`` is empty when the job passes.

    A missing or placeholder location is neither a pass nor a rejection: it returns (False, LOCATION_UNCONFIRMED...)
    and ``listing_stage`` turns that into Stage.PROVISIONAL. Every real rejection wins over it."""
    if not _title_gate(job.title, criteria):
        return False, "title has none of the include terms"
    if reason := title_block(job, criteria):
        return False, reason
    verdict, tech_detail = technical_verdict(job, criteria)
    if verdict == "no":
        return False, tech_detail
    status = location_status(job, criteria)
    if status == "out":
        return False, f"location '{job.location}' not in allowed list"
    if job.remote not in criteria.allowed_remote:
        return False, f"remote type {job.remote.value} not allowed"
    ok, reason = _age_ok(job, criteria, now)
    if not ok:
        return False, reason
    if status == "provisional":
        return False, f"{LOCATION_UNCONFIRMED}: no usable location on the posting"
    if verdict == "pending":
        return False, tech_detail
    return True, ""


def listing_stage(job: Job, criteria: Criteria, *, now: datetime) -> tuple[Stage, str]:
    """PASSED_FILTER, PROVISIONAL (location unconfirmed) or FILTERED_OUT, with the reason."""
    ok, reason = check_listing(job, criteria, now=now)
    if ok:
        return Stage.PASSED_FILTER, ""
    if reason.startswith((LOCATION_UNCONFIRMED, TECH_PENDING_PREFIX)):
        return Stage.PROVISIONAL, reason
    return Stage.FILTERED_OUT, reason


def evaluate(job: Job, criteria: Criteria, *, now: datetime) -> tuple[Stage, str]:
    """Listing rules then description rules. A description rejection (years, phrases) beats PROVISIONAL."""
    stage, reason = listing_stage(job, criteria, now=now)
    if stage != Stage.FILTERED_OUT:
        ok, dreason = check_description(job, criteria)
        if not ok:
            return Stage.FILTERED_OUT, dreason
    return stage, reason


REJECT_LABELS = {"NOT_TECHNICAL": "Not a technical role", "TECH_PENDING": "Technical evidence pending",
                 "TITLE_NOT_INCLUDED": "Title not in scope", "TITLE_EXCLUDED": "Title excluded",
                 "STUDENT_ONLY": "Student only", "NON_CANADA": "Not in Canada"}


def reject_label(code: str) -> str:
    return REJECT_LABELS.get(code, code)


def reason_code(reason: str, criteria: Criteria | None = None) -> str:
    """Stable machine code for a human-readable filter reason ('' for no reason)."""
    r = (reason or "").strip()
    if not r:
        return ""
    if r.startswith("forced:"):
        return "FORCED"
    low = r.lower()
    if low.startswith("title has none"):
        return "TITLE_NOT_INCLUDED"
    if low.startswith("title excluded"):
        return "TITLE_EXCLUDED"
    if low.startswith(NOT_TECHNICAL_PREFIX):
        return "NOT_TECHNICAL"
    if low.startswith(TECH_PENDING_PREFIX):
        return "TECH_PENDING"
    if low.startswith(LOCATION_UNCONFIRMED):
        return "LOCATION_UNCONFIRMED"
    if low.startswith("location"):
        return "NON_CANADA"
    if low.startswith("remote type"):
        return "REMOTE_NOT_ALLOWED"
    if low.startswith("posted "):
        return "TOO_OLD"
    if low.startswith(STUDENT_ONLY_PREFIX):
        return "STUDENT_ONLY"
    if low.startswith("description excluded"):
        return "DESC_EXCLUDED"
    if low.startswith("requires more than"):
        m = re.match(r"requires more than (\d+) years", low)
        return f"YEARS_OVER_{m.group(1)}" if m else "YEARS_OVER"
    return "OTHER"


# Years rule. The LARGEST explicit requirement in title + description decides. A range keeps both ends
# ("2-4 years": minimum 2, top 4). "N+" / "N or more" means more than N, so "3+" is excluded and "2+" kept.
# "minimum / at least / requires N years" and a bare "N years of experience" mean N, so exactly 3 is kept and
# 4 is not. Word numbers work ("five years"), so do "yrs", the reversed form ("Experience: 5+ years") and
# requirements without the word experience ("5+ years building distributed systems"). Years that describe the
# company, and optional ones ("preferred", "an asset"), are skipped.
_WORDS = {"one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7, "eight": 8, "nine": 9, "ten": 10}
_NUM = r"(?:\d{1,2}|" + "|".join(_WORDS) + r")"
_YEARS = re.compile(
    r"(?<![\w.])(?P<lead>(?:minimum|min\.?|at least|requires?|with)\s+(?:of\s+)?)?"
    rf"(?P<a>{_NUM})\s*(?:\(\d+\)\s*)?"
    rf"(?:(?P<rng>-|\u2013|\u2014|to)\s*(?P<b>{_NUM})\s*)?"
    r"(?P<plus>\+|plus\b|or more\b)?\s*(?:years?|yrs?)\b"
    r"(?P<tail>[^.\n;]{0,60}?\bexperience)?", re.I)
_ABOUT_THE_COMPANY = re.compile(r"\b(we|our|company|firm|founded|combined|collective|history|decades|legacy)\b", re.I)
_REQUIRING = re.compile(r"\b(requires?|required|must|need|needs|seeking|looking for|minimum|at least)\b", re.I)
_OPTIONAL = re.compile(r"\b(preferred|bonus|nice to have|a plus|an asset|desirable|ideally)\b", re.I)
_REQUIRED_WORD = re.compile(r"\b(required|requires?|must|mandatory|essential|minimum)\b", re.I)
_EXPERIENCE_LABEL = re.compile(r"\b(experience|requirements?|qualifications?)\s*[:\-\u2013\u2014(]*\s*$", re.I)
_FOLLOW_WORDS = re.compile(r"\s*(?:of|in|with|as|building|developing|designing|working|writing|using|deploying)\b", re.I)
_NOT_A_REQUIREMENT_LEAD = re.compile(r"\b(past|last|next|within|every|for|after|in the)\s+$", re.I)


class YearsRequirement(NamedTuple):
    """What a posting says about required experience. ``minimum`` is the (lower) number stated, ``top`` the top
    of a range (0 when there is no range), ``plus`` marks "N+" / "N or more". ``wording`` is the exact text."""

    minimum: int = 0
    plus: bool = False
    top: int = 0
    wording: str = ""

    @property
    def stated(self) -> bool:
        return bool(self.wording)

    @property
    def effective(self) -> int:
        """The number to compare with a limit: the top of a range, else the minimum."""
        return max(self.minimum, self.top)

    @property
    def display(self) -> str:
        return self.wording if self.wording else "years not stated"


def _num(token: str) -> int:
    return int(token) if token.isdigit() else _WORDS[token.lower()]


def required_years(text: str) -> YearsRequirement:
    """The largest explicit experience requirement in ``text`` (all zero / empty wording when none).

    DEVIATION from the older checker, on purpose: it stops at the FIRST requirement, this takes the LARGEST,
    which is stricter and safer when a posting lists several. Use ``exceeds_requirement`` to compare."""
    text = text or ""
    best = YearsRequirement()
    for m in _YEARS.finditer(text):
        before = text[max(0, m.start() - 45): m.start()]
        after_full = text[m.end(): m.end() + 80]
        after = re.split(r"[.;\n]", after_full)[0]  # the rest of THIS clause only
        labelled = bool(_EXPERIENCE_LABEL.search(before))
        follows = bool(_FOLLOW_WORDS.match(after_full)) and not _NOT_A_REQUIREMENT_LEAD.search(before)
        if not (m.group("lead") or m.group("plus") or m.group("rng") or m.group("tail") or labelled or follows):
            continue  # "3 years old", "for 5 years": not an experience requirement
        sentence_start = max(before.rfind("."), before.rfind("\n"), before.rfind(";"))
        sentence = before[sentence_start + 1:]
        # Years about the company are skipped, unless the sentence asks for them ("Our team requires 5 years").
        if _ABOUT_THE_COMPANY.search(sentence) and not (m.group("lead") or _REQUIRING.search(sentence)):
            continue
        if _OPTIONAL.search(before[-25:]):
            continue
        opt = _OPTIONAL.search(after)
        if opt and not _REQUIRED_WORD.search(after[: opt.start()]):
            continue  # "5+ years required, Kubernetes preferred" is NOT optional: 'required' comes first
        low = _num(m.group("a"))
        top = _num(m.group("b")) if m.group("b") else 0
        cand = YearsRequirement(low, bool(m.group("plus")) and not top, top, text[m.start(): m.end()].strip())
        if (cand.effective, cand.plus) > (best.effective, best.plus):
            best = cand
    return best


def required_years_info(text: str) -> tuple[int, bool, str]:
    """Tuple form of ``required_years``: (years to compare, plus, wording); (0, False, '') when none."""
    r = required_years(text)
    return r.effective, r.plus, r.wording


def exceeds(years: int, plus: bool, limit: int) -> bool:
    """Checker rule: more than ``limit`` is excluded; "N+" is excluded from N = limit up ("3+" out, "2+" in)."""
    return bool(limit) and (years > limit or (plus and years >= limit))


def exceeds_requirement(req: YearsRequirement, limit: int) -> bool:
    return exceeds(req.effective, req.plus, limit)


_CLEARANCE = re.compile(r"\b(security clearance|secret clearance|reliability status|controlled goods|"
                        r"itar|top secret|clearance required)\b", re.I)
_TERM = re.compile(r"\b(contract|temporary|temp|fixed[- ]term|term position|maternity|secondment|"
                   r"\d+[- ]month)\b", re.I)
_GLOBAL_REMOTE = re.compile(r"\b(worldwide|global(?:ly)?|anywhere|international|emea|apac|americas|"
                            r"north america|multiple countries)\b", re.I)


def stretch_flags(job: Job) -> list[str]:
    """Short notes for the dashboard card: things that make a counted role a stretch, never a rejection."""
    flags: list[str] = []
    text = job.description_text or ""
    if _CLEARANCE.search(text) or _CLEARANCE.search(job.title):
        flags.append("clearance / Controlled Goods")
    if _TERM.search(job.employment_type or "") or _TERM.search(job.title) or _TERM.search(text[:4000]):
        flags.append("term / contract")
    if job.remote == Remote.REMOTE and _GLOBAL_REMOTE.search(job.location or ""):
        flags.append("globally remote, not Canada-specific")
    if is_internship(job):
        flags.insert(0, "Internship")
    return flags


# Internships / co-ops. They are INCLUDED when open to new grads and EXCLUDED (STUDENT_ONLY) only when the text clearly
# requires being a student during or after the term. Vague wording ("students or recent graduates", "currently
# pursuing a degree") is kept: the owner is still enrolled until May 2027. A missing description is kept.
STUDENT_ONLY_PREFIX = "student only"
_INTERN_WORD = re.compile(r"\b(intern|interns|internship|internships|co-?op|co-?ops|work[- ]term|student)\b", re.I)
_WELCOMES_GRADS = re.compile(
    r"\b(recent|new|fresh)\s+(?:college\s+|university\s+)?grad(?:uate)?s?\b|\bnew[- ]?grads?\b|"
    r"\bgraduat(?:ing|e|es|ed)\s+(?:in|by|before)\s+(?:\w+\s+)?20(?:26|27)\b|"
    r"\bgraduated\s+within\b|\bopen to (?:recent )?graduates\b|\bgraduates? (?:are|is) (?:welcome|eligible)\b", re.I)
_STUDENT_ONLY = re.compile(
    r"\b(?:must|need(?:s)? to|should|will)\s+(?:be\s+)?returning\s+to\s+(?:full[- ]time\s+)?(?:studies|school|university|college|their\s+(?:studies|degree))|"
    r"\breturning\s+to\s+(?:full[- ]time\s+)?(?:studies|school|university|college)\s+(?:after|following|in)\b|"
    r"\b(?:must|need(?:s)? to)\s+(?:be|remain)\s+(?:currently\s+)?(?:enrolled|registered)\b[^.\n]{0,80}?\b(?:for the duration|throughout|during|after|upon)\b|"
    r"\bcurrently\s+enrolled\s+and\s+returning\b|"
    r"\b(?:enrolled|registered)\s+in\s+(?:a|an|the|your)\s+(?:\w+\s+){0,2}co-?op\s+(?:program|programme)\b|"
    r"\bat\s+least\s+one\s+(?:academic\s+)?(?:term|semester)\s+(?:remaining|left)\b|"
    r"\bnot\s+graduating\s+(?:before|until|prior)\b|\bnot\s+(?:be\s+)?graduat(?:ing|ed)\s+(?:before|until)\b", re.I)


def is_internship(job: Job) -> bool:
    """Title or employment type says intern / internship / co-op / work term / student."""
    return bool(_INTERN_WORD.search(job.title or "") or _INTERN_WORD.search(job.employment_type or ""))


def student_only_match(job: Job) -> str:
    """The wording that makes an internship student-only ('' when the job is not an internship, has no text, welcomes
    new grads, or only mentions enrolment vaguely)."""
    text = job.description_text or ""
    if not text or not is_internship(job):
        return ""
    if _WELCOMES_GRADS.search(text):
        return ""
    m = _STUDENT_ONLY.search(text)
    return " ".join(m.group(0).split()) if m else ""


def check_description(job: Job, criteria: Criteria) -> tuple[bool, str]:
    """Apply ``description_exclude`` and ``max_required_years``. Passes when there is no description yet."""
    if not job.description_text:
        return True, ""
    term = _first_match(job.description_text, criteria.description_exclude)
    if term is not None:
        return False, f"description excluded: '{term}'"
    if (wording := student_only_match(job)):
        return False, f"{STUDENT_ONLY_PREFIX}: '{wording}'"
    if criteria.max_required_years:
        req = required_years(job.title + "\n" + job.description_text)
        if exceeds_requirement(req, criteria.max_required_years):
            return False, f"requires more than {criteria.max_required_years} years of experience ('{req.wording}')"
    return True, ""


def location_status(job: Job, criteria: Criteria) -> str:
    """'ok' (Canada confirmed from the posting's own location), 'provisional' (missing or a placeholder such as
    "2 Locations": cannot be judged, never counted) or 'out'. A bare "Remote" is 'out'; "Remote - Canada" is ok.

    Ambiguous names that are also big non-Canadian cities (London, Cambridge, Richmond, Victoria) only count
    when another Canadian token (province name or code, "Canada", another Canadian city) is alongside."""
    wanted = criteria.locations_include
    if not wanted:
        return "ok"  # no restriction
    location = job.location.strip()
    if not location or _PLACEHOLDER_LOCATION.fullmatch(location):
        # Found through a Canada-only list query (Workday country facet): still Canada-scoped, just not named.
        return "ok" if job.location_scope == CANADA_FACET else "provisional"
    ambiguous = {a.strip().lower() for a in criteria.locations_ambiguous}
    for w in wanted:
        if w.strip().lower() in ambiguous:
            continue
        if matches_location_term(location, w):
            return "ok"
    for w in wanted:
        if w.strip().lower() in ambiguous and matches_location_term(location, w):
            # needs a Canadian token beyond the ambiguous name itself
            rest = _term_regex(w).sub(" ", location)
            if any(matches_location_term(rest, x) for x in wanted if x.strip().lower() not in ambiguous):
                return "ok"
    if job.remote == Remote.REMOTE and any(w.strip().lower() == "remote" for w in wanted):
        return "ok"
    return "out"


def location_ok(job: Job, criteria: Criteria) -> bool:
    """True only when the location is confirmed (a provisional location is not ok)."""
    return location_status(job, criteria) == "ok"


def _age_ok(job: Job, criteria: Criteria, now: datetime) -> tuple[bool, str]:
    """Both the rolling ``max_age_days`` and the fixed ``posted_on_or_after`` floor (old key ``min_posted_date``) must pass.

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
    floor_text = criteria.posted_on_or_after or criteria.min_posted_date
    if floor_text:
        try:
            floor = date.fromisoformat(floor_text.strip())
        except ValueError:
            floor = None  # a bad floor in the config must not drop everything
        if floor is not None and posted.date() < floor:
            return False, f"posted {posted.date()} before {floor}"
    if criteria.max_age_days > 0:
        age = (now - posted).days
        if age > criteria.max_age_days:
            return False, f"posted {age} days ago (max {criteria.max_age_days})"
    return True, ""
