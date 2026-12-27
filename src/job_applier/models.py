"""Domain models shared by every module.

These dataclasses are the contracts between subsystems:

    discovery  -> Company (ats_type / ats_config filled in)
    fetchers   -> Job (one normalized shape for every ATS)
    db         -> JobState (a Job plus pipeline bookkeeping)
    scoring    -> ScoreResult (requirements assessed against the Profile)

Rule for any dataclass the LLM fills in (see ``validation.schema_of``): only use
str, int, float, bool, StrEnum, list[...] and nested dataclasses. No Optional and
no dict. That keeps the JSON schema strict (every field required, no extra keys),
which every provider that supports schema-constrained output accepts.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import asdict, dataclass, field
from enum import StrEnum


# --------------------------------------------------------------------------- enums


class AtsType(StrEnum):
    GREENHOUSE = "greenhouse"
    LEVER = "lever"
    ASHBY = "ashby"
    WORKDAY = "workday"
    SMARTRECRUITERS = "smartrecruiters"  # detected, no fetcher yet
    WORKABLE = "workable"  # detected, no fetcher yet
    # Public JSON/HTML endpoints of large-employer systems (A117). Config keys are documented in each fetcher.
    EIGHTFOLD = "eightfold"
    ORACLE_HCM = "oracle_hcm"
    PHENOM = "phenom"
    ULTIPRO = "ultipro"
    SUCCESSFACTORS = "successfactors"
    DAYFORCE = "dayforce"
    COLLAGE = "collage"
    AMAZON = "amazon"
    OTHER_ATS = "other_ats"  # a known ATS host we do not support
    NONE = "none"  # company-hosted careers page, no ATS (JSON-LD / manual)
    UNKNOWN = "unknown"  # not checked yet, or detection failed


class LinkStatus(StrEnum):
    UNCHECKED = "unchecked"
    OK = "ok"
    REDIRECTED = "redirected"  # works, but the final URL differs from the sheet
    RECOVERED = "recovered"  # original link was dead, fallback found a new one
    STALE = "stale"  # dead and no fallback found
    NEEDS_REVIEW = "needs_review"  # reachable but we could not classify it
    BOT_BLOCKED = "bot_blocked"  # plain HTTP gets 401/403/429 or a bot wall: learned, fetched with the browser; NOT an error


class Remote(StrEnum):
    REMOTE = "remote"
    HYBRID = "hybrid"
    ONSITE = "onsite"
    UNKNOWN = "unknown"


class Stage(StrEnum):
    """Where a job sits in the pipeline. Only the user moves jobs past SCORED."""

    NEW = "new"  # fetched, not yet filtered
    FILTERED_OUT = "filtered_out"  # failed the rule filter (reason stored)
    PASSED_FILTER = "passed_filter"  # waiting for LLM scoring
    PROVISIONAL = "provisional"  # location missing or a placeholder: stored, never counted, never auto-applied
    SCORED = "scored"  # has a tier; waiting for the user
    SHORTLISTED = "shortlisted"  # user wants a packet
    SKIPPED = "skipped"  # user said no
    APPLIED = "applied"  # copied to the tracker


class QueueStatus(StrEnum):
    """Where a job is in the apply queue. Nothing here waits on a person: a job that needs one is parked."""

    NEEDS_HUMAN = "needs_human"  # stopped at a step only you can do (reason says which)
    READY_TO_REVIEW = "ready_to_review"  # filled up to the review page without help; you type submit/skip/hold
    SUBMITTED = "submitted"
    SKIPPED = "skipped"
    HELD = "held"  # you chose to finish by hand
    FAILED = "failed"  # the tool could not prepare or open it


# Reasons stored with NEEDS_HUMAN / FAILED
class QueueReason(StrEnum):
    LOGIN = "login"  # sign in or create an account
    CAPTCHA = "captcha"  # bot check or CAPTCHA
    NEEDS_INPUT = "needs_input"  # required answers the tool could not give
    FORM_ERRORS = "form_errors"  # the site rejected the step
    NO_FORM = "no_form"  # could not find the application form
    STUCK = "stuck"
    CLOSED = "closed"
    NO_URL = "no_url"
    PREPARE_FAILED = "prepare_failed"
    BROWSER_ERROR = "browser_error"  # the browser step raised; retried up to [auto] max_attempts


class Tier(StrEnum):
    FIT = "fit"
    STRETCH = "stretch"
    SKIP = "skip"


class ReqStatus(StrEnum):
    MET = "met"
    PARTIAL = "partial"
    GAP = "gap"


# ------------------------------------------------------------------------ companies


FETCH_MODE_KEY = "fetch_mode"  # ats_config key: "browser" = never try plain HTTP first (learned or from the sheet)
LEARNED_AT_KEY = "learned_at"


def browser_mode(company: "Company") -> bool:
    return str((company.ats_config or {}).get(FETCH_MODE_KEY, "")) == "browser"


@dataclass
class Company:
    company_id: str  # stable slug, e.g. "stripe"
    name: str
    careers_url: str = ""  # link from the user's sheet (embedded hyperlink or text)
    resolved_url: str = ""  # final URL after redirects / fallback
    ats_type: AtsType = AtsType.UNKNOWN
    # Everything a fetcher needs to call the ATS. Examples:
    #   greenhouse/lever/ashby: {"token": "stripe"}
    #   workday: {"host": "nvidia.wd5.myworkdayjobs.com", "tenant": "nvidia",
    #             "site": "NVIDIAExternalCareerSite"}
    ats_config: dict[str, str] = field(default_factory=dict)
    link_status: LinkStatus = LinkStatus.UNCHECKED
    last_checked: str = ""  # ISO date of the last validation run
    priority: str = ""  # A / B / C, the user's interest level
    industry: str = ""
    size: str = ""
    hq: str = ""
    remote_policy: str = ""
    why_interested: str = ""  # feeds cover notes and talking points
    source: str = ""  # where the user found the company
    notes: str = ""
    active: bool = True


# ----------------------------------------------------------------------------- jobs


@dataclass
class Job:
    """A posting normalized from any source. Fetchers return only this shape."""

    job_id: str  # globally unique, see make_id()
    company_id: str
    source: str  # an AtsType value, or "jsonld"
    source_job_id: str  # the ID the source uses (stable across runs)
    title: str
    location: str = ""
    remote: Remote = Remote.UNKNOWN
    url: str = ""  # human-facing posting page
    apply_url: str = ""  # direct application page when the source gives one
    posted_at: str = ""  # ISO 8601 when known, else ""
    description_text: str = ""  # plain text (HTML already stripped)
    department: str = ""
    employment_type: str = ""  # full-time, intern, contract ...
    # How the list query scoped the job: "canada_facet" = found through a Canada-only country facet, so a
    # missing/placeholder location is still Canada-scoped (filter.location_status honours it). "" = unknown.
    location_scope: str = ""
    # ISO date the posting stops accepting applications, where the ATS says so (Workday endDate, SmartRecruiters,
    # Greenhouse metadata); "" = no deadline shown. Never guessed.
    closes_at: str = ""

    @staticmethod
    def make_id(company_id: str, source: str, source_job_id: str) -> str:
        return f"{company_id}:{source}:{source_job_id}"


@dataclass
class JobState:
    """A Job plus everything the pipeline remembers about it (one DB row)."""

    job: Job
    first_seen: str = ""  # ISO timestamp
    last_seen: str = ""
    is_open: bool = True
    missed_runs: int = 0  # consecutive successful fetches where it was absent
    stage: Stage = Stage.NEW
    filter_reason: str = ""
    filter_code: str = ""  # stable code for filter_reason, e.g. YEARS_OVER_3, NON_CANADA
    tier: Tier | None = None
    match_pct: float | None = None
    score_json: str = ""  # serialized ScoreResult
    packet_path: str = ""
    user_notes: str = ""


# -------------------------------------------------------------------------- profile


@dataclass
class Bullet:
    id: str  # stable ID, e.g. "acme-1". Rewrites must cite it.
    text: str
    tags: list[str] = field(default_factory=list)  # skills / tech this proves
    metrics: list[str] = field(default_factory=list)  # numbers worth keeping


@dataclass
class Experience:
    id: str
    kind: str  # work | project | education | volunteer
    title: str
    org: str
    start: str = ""
    end: str = ""
    location: str = ""
    bullets: list[Bullet] = field(default_factory=list)
    tech: list[str] = field(default_factory=list)  # shown beside the title on the LaTeX resume
    url: str = ""  # a project's repository or demo link; the title becomes a link


@dataclass
class Profile:
    """The master resume. The single source of truth for every generated text."""

    name: str
    email: str = ""
    phone: str = ""
    location: str = ""
    links: dict[str, str] = field(default_factory=dict)  # linkedin, github, site
    summary: str = ""
    skills: dict[str, list[str]] = field(default_factory=dict)  # category -> items
    experiences: list[Experience] = field(default_factory=list)
    # Deterministic answers for application forms. Never LLM-generated.
    # Keys used by apply.mapper: work_authorization, sponsorship_required,
    # available_from, salary_expectation, willing_to_relocate, pronouns,
    # gender, race_ethnicity, veteran_status, disability_status.
    fixed_answers: dict[str, str] = field(default_factory=dict)

    def bullet_index(self) -> dict[str, tuple[Experience, Bullet]]:
        """Map bullet ID -> (experience, bullet), for evidence lookups."""
        return {b.id: (e, b) for e in self.experiences for b in e.bullets}

    def version_hash(self) -> str:
        """Changes whenever the profile changes. Part of every LLM cache key."""
        raw = json.dumps(asdict(self), sort_keys=True).encode()
        return hashlib.sha256(raw).hexdigest()[:16]


# ------------------------------------------------------------------------- criteria


@dataclass
class Criteria:
    """Rule-filter settings (no LLM) plus the tier thresholds."""

    title_include: list[str] = field(default_factory=list)  # any must match
    title_exclude: list[str] = field(default_factory=list)  # none may match
    # Technical-title rule (see config/criteria.toml). All empty = only title_include applies.
    title_strong: list[str] = field(default_factory=list)  # in the title => technical
    title_weak: list[str] = field(default_factory=list)  # ambiguous: technical only with description evidence
    nontech_family: list[str] = field(default_factory=list)  # clearly non-technical families => NOT_TECHNICAL
    tech_evidence: list[str] = field(default_factory=list)  # words counted as technical evidence in title+description
    evidence_min: int = 3  # distinct tech_evidence words a weak-title job needs
    locations_include: list[str] = field(default_factory=list)  # empty = any
    allowed_remote: list[Remote] = field(
        default_factory=lambda: [Remote.REMOTE, Remote.HYBRID, Remote.ONSITE, Remote.UNKNOWN]
    )
    description_exclude: list[str] = field(default_factory=list)  # e.g. "clearance"
    max_age_days: int = 0  # 0 = no age limit
    posted_on_or_after: str = ""  # YYYY-MM-DD fixed window start: older postings are dropped; "" = none
    min_posted_date: str = ""  # old name of posted_on_or_after, still read
    locations_ambiguous: list[str] = field(default_factory=list)  # city names that also exist outside Canada
    max_required_years: int = 0  # reject postings that require more years of experience than this; 0 = off
    fit_threshold: float = 0.8  # share of required items met for FIT
    stretch_threshold: float = 0.5  # share for STRETCH
    workday_search_terms: list[str] = field(default_factory=list)  # Workday searchText


# ------------------------------------------------------------------------- tracker


class AppStatus(StrEnum):
    DRAFT = "draft"  # packet ready, not submitted
    APPLIED = "applied"
    SCREEN = "screen"
    ASSESSMENT = "assessment"  # online assessment
    INTERVIEW = "interview"
    OFFER = "offer"
    REJECTED = "rejected"
    GHOSTED = "ghosted"
    WITHDRAWN = "withdrawn"


@dataclass
class Application:
    application_id: str  # same as job_id (one application per job)
    job_id: str
    company: str
    role: str
    url: str = ""
    date_applied: str = ""  # ISO date
    resume_version: str = ""  # path or short hash of the resume used
    packet_path: str = ""
    status: AppStatus = AppStatus.APPLIED
    referral: str = ""
    contact: str = ""
    next_action: str = ""
    next_action_date: str = ""  # ISO date; drives the digest's follow-up list
    notes: str = ""


# -------------------------------------------------------------------------- scoring
# LLM-facing: obey the rule at the top of this file.


@dataclass
class RequirementAssessment:
    requirement: str  # paraphrase of one requirement from the posting
    required: bool  # False = nice-to-have
    status: ReqStatus
    evidence_bullet_ids: list[str]  # bullet IDs from the profile; may be empty
    evidence: str  # one sentence: why met / partial / gap
    dealbreaker: bool  # a hard requirement the user clearly cannot meet


@dataclass
class ScoreAssessment:
    """What the model returns for one job. The tier is computed in code."""

    requirements: list[RequirementAssessment]
    summary: str  # 2-3 sentences
    red_flags: list[str]  # e.g. "requires 5+ years", "relocation required"


@dataclass
class ScoreResult:
    """ScoreAssessment plus the code-computed tier and provenance."""

    job_id: str
    assessment: ScoreAssessment
    tier: Tier
    match_pct: float  # share of required items met (partial counts 0.5)
    required_met: int
    required_partial: int
    required_gap: int
    model: str
    prompt_version: str
    profile_hash: str
