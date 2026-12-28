"""Load settings, criteria and the master profile (TOML, read with stdlib tomllib).

Secrets (API keys) are never stored in TOML. Settings name an *environment
variable* (``api_key_env``) and ``secret()`` reads it. A git-ignored ``.env``
file in the project root is loaded into the environment for convenience.
"""

from __future__ import annotations

import os
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .models import Criteria, Profile
from .validation import from_dict

ROOT_ENV = "JOB_APPLIER_HOME"


def project_root() -> Path:
    """$JOB_APPLIER_HOME, else the folder above src/ that holds config/."""
    if env := os.environ.get(ROOT_ENV):
        return Path(env).expanduser().resolve()
    here = Path(__file__).resolve()
    for parent in here.parents:
        if (parent / "config" / "settings.toml").exists():
            return parent
    raise FileNotFoundError("config/settings.toml not found; set JOB_APPLIER_HOME")


# ------------------------------------------------------------------------ settings


@dataclass
class ProviderSettings:
    model: str = ""
    base_url: str = ""
    api_key_env: str = ""  # name of the env var holding the key
    effort: str = ""  # Claude only: low | medium | high ...
    timeout: float = 120.0


@dataclass
class LLMSettings:
    provider: str = "fake"  # default backend for every task
    # Per-task override, e.g. {"packet": "anthropic"}; keys match task prefixes.
    task_providers: dict[str, str] = field(default_factory=dict)
    providers: dict[str, ProviderSettings] = field(default_factory=dict)
    # Cloud providers receive your resume text. They stay blocked until you
    # set this to true on purpose.
    allow_cloud_providers: bool = False
    requests_per_minute: int = 10
    requests_per_day: int = 500
    max_input_chars: int = 30000  # longer job descriptions are cut (and flagged)
    min_keyword_score: int = 0  # jobs with fewer profile-keyword hits are not sent to the LLM (0 = off)
    max_retry_seconds: float = 90.0  # total backoff per call on provider rate limits, then give up
    max_scored_per_run: int = 0  # cap on LLM-scored jobs per run, best keyword match first (0 = no cap)


@dataclass
class PathSettings:
    data_dir: str = "data"
    profile: str = "config/profile.toml"
    criteria: str = "config/criteria.toml"
    answer_bank: str = "config/answer_bank.csv"
    companies_source: str = "samples/companies_sample.xlsx"  # your sheet export
    workbook: str = "data/workbook.xlsx"  # generated Companies/Jobs/Applications
    packets_dir: str = "data/applications"
    digests_dir: str = "data/digests"
    manual_only: str = "data/manual_only.csv"  # companies that hire by email / contact page only (private, git-ignored)
    removed_companies: str = "data/removed_companies.csv"  # companies taken off the sheet, with the reason (private)


@dataclass
class HttpSettings:
    timeout: float = 20.0
    retries: int = 2
    min_interval_per_host: float = 0.5


@dataclass
class IngestSettings:
    close_after_missed_runs: int = 2  # absent this many successful fetches -> closed
    canary_drop_ratio: float = 0.0  # alert if a board drops to this share of its last count
    # --- speed: how the fetch stage is run (workers=1 is the plain sequential behaviour)
    workers: int = 1  # companies fetched at once
    workday_concurrency: int = 2  # Workday tenants hit at once (they answer bursts with HTTP 429)
    browser_workers: int = 3  # headless Chromium instances, each opening one tab per company
    enrich_workers: int = 3  # description downloads at once
    # most posting pages read per run for jobs on browser-only sites (JSON-LD/HTML/headless Chromium); keeps a daily run fast, the rest wait for the next run (0 = none)
    browser_enrich_per_run: int = 60
    # --- completeness: every run attempts every active company; these bound how long it may take
    company_timeout_seconds: int = 300  # one company's fetch (waiting for a Workday/browser slot not counted); 0 = no limit
    # a Workday list is read page by page (20 a page, paced, each page may be retried), so its whole-fetch limit is longer
    workday_company_timeout_seconds: int = 3600  # replaces company_timeout_seconds for Workday when larger
    workday_slow_company_timeout_seconds: int = 900  # replaces slow_company_timeout_seconds for Workday when larger
    max_run_seconds: int = 10800  # wall-clock cap for the whole fetch; companies it cuts off are listed as deferred (0 = none)
    # --- schedule: skip companies that cannot have changed much (off = every company, every run)
    scheduled: bool = False
    browser_days_p1: int = 2  # re-render a priority-1 careers site at most this often
    browser_days_p2: int = 4
    browser_days_p3: int = 7
    backoff_max_days: int = 14  # a site that keeps returning nothing is checked ever less often, up to this
    # --- network-outage guard (see netcheck.py): offline runs must never look like company failures
    wait_for_network_minutes: float = 20.0  # offline at the start: retry every 60 s this long, then skip the run
    outage_ratio: float = 0.5  # more than this share of the first `outage_sample` attempts failing on DNS/connection = outage
    outage_sample: int = 40
    outage_probe_seconds: float = 45.0  # while a confirmed outage stops a run: probe this often (up to wait_for_network_minutes), then resume
    # --- reliability: the Mac may sleep mid-run (A101). max_run_seconds counts awake time only; this caps real time.
    max_wall_seconds: int = 21600  # real-time cap for one fetch, sleep included; the rest is "not checked" (0 = none)
    lanes: bool = True  # fast API boards first, then Workday and browser sites (the two phases of the daily check)
    # --- speed-ups for the slow lanes (every company is still read every day)
    slow_first_budget_seconds: int = 60  # a Workday tenant that timed out last run gets this first-request budget ...
    slow_company_timeout_seconds: int = 150  # ... and this whole-fetch limit (a success brings the full budget back)
    browser_slow_timeout_ms: int = 20000  # a browser site that timed out last run: page timeout, no retry, no "load more"
    fast_empty_sites: bool = True  # browser sites that never showed a job skip the long waits ...
    fast_empty_min_streak: int = 5  # ... after this many empty reads in a row ...
    fast_full_render_days: int = 7  # ... and get the full render again this often
    workday_cluster_concurrency: int = 0  # 0 = off: one global Workday limit (workday_concurrency). N>0: N per host cluster
    workday_total_concurrency: int = 4  # Workday tenants at once across all clusters, only when the cluster limit is on
    workday_stop_at_known: bool = False  # D2: stop Workday paging at a full page of known postings (off until measured)
    # --- Maybe backlog: descriptions
    enrich_budget_minutes: int = 20  # one enrich pass stops cleanly after this long (0 = no limit)
    enrich_giveup_attempts: int = 4  # unresolved attempts after which a Maybe role is listed as "Gave up" (still pickable)
    workday_enrich_per_run: int = 200  # Workday detail reads per pass, so one tenant cannot eat the budget
    enrich_dynamic_cap: bool = True  # raise the browser read cap while the Maybe backlog is large


@dataclass
class SearchSettings:
    provider: str = "none"  # none | brave
    api_key_env: str = "BRAVE_API_KEY"


@dataclass
class EmailSettings:
    enabled: bool = False
    smtp_host: str = "smtp.gmail.com"
    smtp_port: int = 465
    username_env: str = "DIGEST_SMTP_USER"
    password_env: str = "DIGEST_SMTP_PASSWORD"  # an app password, never your real one
    to_address_env: str = "DIGEST_TO"


@dataclass
class NotifySettings:
    """Local status alerts: a macOS notification plus a status file; no account or email needed."""
    enabled: bool = False
    macos_notification: bool = True
    status_file: str = "data/status.md"  # overwritten after each run; open it or pin it in Notes
    # iPhone alerts through an Apple Reminders item that iCloud syncs: "off" or "reminders".
    iphone: str = "off"
    reminders_list: str = "Job applier"
    min_interval_minutes: int = 30  # at most one summary reminder per this many minutes
    quiet_hours: str = "22:00-07:00"  # no reminders in this window ("" = never quiet); items stay pending
    include_company: bool = True  # company and action only; never URLs, emails or answers


@dataclass
class HandoffSettings:
    """Keep the browser open at a human step (sign-in, CAPTCHA, consent, owner-only answers) instead of parking the job."""
    enabled: bool = False
    wait_minutes: int = 30  # how long one job may wait for you before it is parked as needs_human


@dataclass
class AccountsSettings:
    """Employer accounts. ``auto_create`` supersedes the per-host ``account-consent`` prompt (D44 reversed by the owner,
    2026-12-17): the tool creates the account, saves the generated password to the Keychain first and signs in later."""
    allowed: bool = True  # false = never touch sign-in or create-account forms
    keychain_signin: bool = True  # A112: sign in from the macOS Keychain and reuse saved sessions (exact host only)
    auto_create: bool = True  # D44 reversed 2026-12-17: create accounts completely; false = ask once per employer first (create_account_confirm)
    max_new_per_day: int = 10  # safety brake: new-account attempts per rolling 24 h


@dataclass
class ResumeSettings:
    # Off by default in code so tests and library use are unaffected; the shipped
    # config/settings.toml turns it on.
    latex: bool = False  # also write resume.tex into each packet
    template: str = "config/resume_template.tex"
    # auto = first engine found on PATH; or name one: pdflatex xelatex lualatex tectonic
    engine: str = "auto"
    compile: bool = True  # compile resume.tex to resume.pdf when an engine exists
    timeout: float = 120.0  # seconds before a compile is killed
    page_limit: int = 1  # warn when the PDF has more pages (0 = no check)


@dataclass
class GuidanceSettings:
    """Writing guidance for resume bullets and the cover note (see packet/guidance.py)."""

    file: str = "config/writing_guidance.md"  # your standing preferences (optional)
    urls: list[str] = field(default_factory=list)  # public guides; fetched only by `./run guidance fetch`
    max_chars_per_source: int = 2500  # cap per guide excerpt sent to the model
    max_total_chars: int = 9000  # cap for everything combined


@dataclass
class AutoSettings:
    """`./run autoapply`: automated packet building, resume export and browser filling."""

    resume_dir: str = "resume"  # one folder per job: <company>/<role> (<ref>)/
    min_match_pct: float = 0.8  # FIT jobs at or above this match are auto-applied
    include_stretch: bool = True  # also apply to STRETCH jobs (a reach costs nothing)
    stretch_min_match_pct: float = 0.5  # ...at or above this match
    critique_rounds: int = 2  # extra rewrite rounds after the first draft
    critique_min_score: int = 8  # stop improving once the critic gives at least this (1-10)
    browser_profile: str = "data/browser-profile"  # dedicated profile, never your real Chrome
    max_per_run: int = 10  # applications opened per run
    max_attempts: int = 3  # unattended runs stop retrying a FAILED job after this many tries


@dataclass
class ApplySettings:
    """How the browser behaves while filling and reading pages."""

    # hidden: new headless Chromium, retried once in a minimized headed window on a bot wall or CAPTCHA;
    # minimized (alias offscreen): always a headed window, minimized at once; visible: a normal window (the old behaviour)
    browser_window: str = "hidden"


@dataclass
class ScoringSettings:
    """Whether the AI score decides anything. In code the defaults keep the old behaviour (library use and tests);
    the shipped config/settings.toml sets gate = false and enabled = false."""

    gate: bool = True  # true: only FIT / STRETCH jobs are tailored and queued; false: every job that passed the rules
    enabled: bool = True  # false: the daily run makes no scoring calls (`./run score` still works on request)


@dataclass
class PaceSettings:
    """How fast new jobs are tailored when the score does not gate (see pipeline/tailor_queue.py)."""

    max_tailored_per_day: int = 40  # new packets per local day (0 = no cap)
    max_queued_unreviewed: int = 120  # pause new tailoring while this many items wait for you (0 = never pause)
    mode: str = "auto"  # "selected": only jobs you picked in the web app are tailored and applied; "auto": every eligible job (code default; the shipped settings.toml sets "selected")


@dataclass
class WebSettings:
    """The private web app (``./run web``). It listens on 127.0.0.1 only; phone access is Tailscale Serve."""

    port: int = 8765
    app_url: str = ""  # your https://<mac>.<tailnet>.ts.net URL, used in alerts (optional)
    max_open_reviews: int = 3  # filled applications that may keep a browser page open while waiting for review
    worker: bool = True  # run the background worker (tailor + fill) inside ./run web
    max_review_age_hours: float = 2.0  # a parked review older than this must be refreshed and re-checked before submit
    followup_days: int = 7  # a submitted application gets a follow-up nudge this many days after it was applied
    weekly_target: int = 5  # applications per week target shown on Home/Insights; set in settings.toml [web]
    greeting_name: str = ""  # shown as "Good morning, <name>"; set it in config/settings.local.toml (git-ignored)


@dataclass
class BoardsSettings:
    """Daily self-healing of job-board sources (``job_applier.boards``). Off in code; the shipped settings.toml turns it on."""

    enabled: bool = False
    empty_streak: int = 3  # a confirmed board empty this many runs in a row is re-checked (then 'no openings' or repaired)
    max_requests: int = 1500  # hard cap on HTTP requests per run (detection, probes and verification together)
    max_minutes: float = 25.0  # wall-clock cap; the rest resumes next run, oldest-attempted first
    max_slug_probes: int = 6  # slug guesses per company (one GET each)
    max_browser_verifies: int = 5  # candidates verified through the browser fetcher per run (it is the slow one)
    request_timeout: float = 15.0  # seconds per detection or probe request
    min_interval: float = 1.0  # seconds between any two requests of the repair step (global throttle)
    block_hours: int = 24  # a host that answers 403/429/Cloudflare is left alone this long
    repair_search: bool = True  # allow the model web-search step for companies nothing else could resolve
    max_searches_per_day: int = 40  # model searches per day (also counted by the LLM budget)
    search_retry_days: int = 3  # never search for the same company twice within this many days
    max_retry_seconds: float = 60.0  # total back-off per search call on provider rate limits


@dataclass
class LeadsSettings:
    """Public lead lists that only SUGGEST companies (``job_applier.leads``). Off by default. The source URLs live only
    in the private, git-ignored config/settings.local.toml; the repo ships none."""

    enabled: bool = False
    sources: list[str] = field(default_factory=list)  # raw.githubusercontent.com / api.github.com URLs only
    weekly: bool = False  # also fetch once a week from the daily run (needs enabled = true)


@dataclass
class Settings:
    root: Path
    paths: PathSettings = field(default_factory=PathSettings)
    llm: LLMSettings = field(default_factory=LLMSettings)
    http: HttpSettings = field(default_factory=HttpSettings)
    ingest: IngestSettings = field(default_factory=IngestSettings)
    search: SearchSettings = field(default_factory=SearchSettings)
    email: EmailSettings = field(default_factory=EmailSettings)
    notify: NotifySettings = field(default_factory=NotifySettings)
    handoff: HandoffSettings = field(default_factory=HandoffSettings)
    accounts: AccountsSettings = field(default_factory=AccountsSettings)
    resume: ResumeSettings = field(default_factory=ResumeSettings)
    guidance: GuidanceSettings = field(default_factory=GuidanceSettings)
    auto: AutoSettings = field(default_factory=AutoSettings)
    apply: ApplySettings = field(default_factory=ApplySettings)
    boards: BoardsSettings = field(default_factory=BoardsSettings)
    scoring: ScoringSettings = field(default_factory=ScoringSettings)
    pace: PaceSettings = field(default_factory=PaceSettings)
    web: WebSettings = field(default_factory=WebSettings)
    leads: LeadsSettings = field(default_factory=LeadsSettings)

    def path(self, rel: str) -> Path:
        """Resolve a path from settings relative to the project root."""
        p = Path(rel).expanduser()
        return p if p.is_absolute() else self.root / p

    @property
    def data_dir(self) -> Path:
        d = self.path(self.paths.data_dir)
        d.mkdir(parents=True, exist_ok=True)
        return d


def load_settings(root: Path | None = None) -> Settings:
    root = root or project_root()
    load_dotenv(root / ".env")
    raw = _read_toml(root / "config" / "settings.toml")
    local = root / "config" / "settings.local.toml"  # git-ignored overlay for private values (e.g. [web] app_url)
    if local.is_file():
        raw = _merge(raw, _read_toml(local))
    llm_raw: dict[str, Any] = dict(raw.get("llm", {}))
    providers = {
        name: from_dict(ProviderSettings, cfg, path=f"llm.{name}")
        for name, cfg in llm_raw.items()
        if isinstance(cfg, dict) and name not in ("tasks", "limits")
    }
    limits = llm_raw.get("limits", {})
    llm = LLMSettings(
        provider=llm_raw.get("provider", "fake"),
        task_providers=dict(llm_raw.get("tasks", {})),
        providers=providers,
        allow_cloud_providers=bool(llm_raw.get("allow_cloud_providers", False)),
        requests_per_minute=int(limits.get("requests_per_minute", 10)),
        requests_per_day=int(limits.get("requests_per_day", 500)),
        max_input_chars=int(limits.get("max_input_chars", 30000)),
        min_keyword_score=int(limits.get("min_keyword_score", 0)),
        max_scored_per_run=int(limits.get("max_scored_per_run", 0)),
        max_retry_seconds=float(llm_raw.get("max_retry_seconds", 90.0)),
    )
    apply_settings = from_dict(ApplySettings, raw.get("apply", {}), path="apply")
    from . import browser_launch
    browser_launch.configure(apply_settings.browser_window)
    return Settings(
        root=root,
        paths=from_dict(PathSettings, raw.get("paths", {}), path="paths"),
        llm=llm,
        http=from_dict(HttpSettings, raw.get("http", {}), path="http"),
        ingest=from_dict(IngestSettings, raw.get("ingest", {}), path="ingest"),
        search=from_dict(SearchSettings, raw.get("search", {}), path="search"),
        email=from_dict(EmailSettings, raw.get("email", {}), path="email"),
        notify=from_dict(NotifySettings, raw.get("notify", {}), path="notify"),
        handoff=from_dict(HandoffSettings, raw.get("handoff", {}), path="handoff"),
        accounts=from_dict(AccountsSettings, raw.get("accounts", {}), path="accounts"),
        resume=from_dict(ResumeSettings, raw.get("resume", {}), path="resume"),
        guidance=from_dict(GuidanceSettings, raw.get("guidance", {}), path="guidance"),
        auto=from_dict(AutoSettings, raw.get("auto", {}), path="auto"),
        apply=apply_settings,
        boards=from_dict(BoardsSettings, raw.get("boards", {}), path="boards"),
        scoring=from_dict(ScoringSettings, raw.get("scoring", {}), path="scoring"),
        pace=from_dict(PaceSettings, raw.get("pace", {}), path="pace"),
        web=from_dict(WebSettings, raw.get("web", {}), path="web"),
        leads=from_dict(LeadsSettings, raw.get("leads", {}), path="leads"),
    )


def load_criteria(settings: Settings) -> Criteria:
    return from_dict(Criteria, _read_toml(settings.path(settings.paths.criteria)), path="criteria")


def load_profile(settings: Settings) -> Profile:
    path = settings.path(settings.paths.profile)
    if not path.exists():
        raise FileNotFoundError(
            f"{path} not found. Copy config/profile.example.toml to config/profile.toml "
            "and fill in your real experience."
        )
    return from_dict(Profile, _read_toml(path), path="profile")


def secret(env_name: str) -> str | None:
    """Read a secret from the environment. Returns None when unset/empty."""
    if not env_name:
        return None
    return os.environ.get(env_name) or None


def load_dotenv(path: Path) -> None:
    """Minimal .env loader: KEY=VALUE lines, # comments. Never overrides real env vars."""
    if not path.exists():
        return
    for line in path.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key, value = key.strip(), value.strip().strip("'\"")
        if key and key not in os.environ:
            os.environ[key] = value


def _merge(base: dict[str, Any], over: dict[str, Any]) -> dict[str, Any]:
    """Tables merge key by key; any other value in ``over`` replaces the one in ``base``."""
    out = dict(base)
    for k, v in over.items():
        out[k] = _merge(out[k], v) if isinstance(v, dict) and isinstance(out.get(k), dict) else v
    return out


def _read_toml(path: Path) -> dict[str, Any]:
    with path.open("rb") as f:
        return tomllib.load(f)
