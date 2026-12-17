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
    # --- schedule: skip companies that cannot have changed much (off = every company, every run)
    scheduled: bool = False
    browser_days_p1: int = 2  # re-render a priority-1 careers site at most this often
    browser_days_p2: int = 4
    browser_days_p3: int = 7
    backoff_max_days: int = 14  # a site that keeps returning nothing is checked ever less often, up to this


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
class EmployerLimit:
    """An employer's published cap: at most ``max`` applications per ``days`` days; ``same_role_days`` > 0 also
    forbids re-applying to the same role (same normalised title) within that many days."""

    max: int
    days: int = 90
    same_role_days: int = 0


def _pos_int(value: Any, default: int, *, allow_zero: bool = False) -> int:
    """An int from config, or ``default`` when it is missing, a bool, non-numeric or out of range."""
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        return default
    try:
        n = int(value)
    except (TypeError, ValueError):
        return default
    return n if (n > 0 or (allow_zero and n == 0)) else default


def parse_employer_limits(raw: Any, default_days: int = 90) -> dict[str, EmployerLimit]:
    """Parse ``[auto.employer_limits]`` defensively: a bad entry is dropped, a bad field falls back."""
    out: dict[str, EmployerLimit] = {}
    if not isinstance(raw, dict):
        return out
    for key, entry in raw.items():
        if not isinstance(entry, dict) or not str(key).strip():
            continue
        mx = _pos_int(entry.get("max"), 0)
        if mx <= 0:
            continue  # no usable cap: treat as no limit rather than guess
        out[str(key).strip().lower()] = EmployerLimit(
            max=mx, days=_pos_int(entry.get("days"), default_days),
            same_role_days=_pos_int(entry.get("same_role_days"), 0, allow_zero=True))
    return out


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
    default_employer_limit: int = 0  # applications per window for employers without their own entry (0 = none)
    default_employer_window_days: int = 90
    employer_limits: dict[str, EmployerLimit] = field(default_factory=dict)  # company_id -> published limit

    def limit_for(self, company_id: str) -> EmployerLimit | None:
        own = self.employer_limits.get((company_id or "").lower())
        if own:
            return own
        if self.default_employer_limit > 0:
            return EmployerLimit(self.default_employer_limit, self.default_employer_window_days)
        return None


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
    resume: ResumeSettings = field(default_factory=ResumeSettings)
    guidance: GuidanceSettings = field(default_factory=GuidanceSettings)
    auto: AutoSettings = field(default_factory=AutoSettings)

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
    auto_raw = dict(raw.get("auto", {}))
    window = _pos_int(auto_raw.pop("default_employer_window_days", 90), 90)
    default_cap = _pos_int(auto_raw.pop("default_employer_limit", 0), 0, allow_zero=True)
    limits_raw = auto_raw.pop("employer_limits", {})
    auto = from_dict(AutoSettings, auto_raw, path="auto")
    auto.default_employer_limit, auto.default_employer_window_days = default_cap, window
    auto.employer_limits = parse_employer_limits(limits_raw, window)
    return Settings(
        root=root,
        paths=from_dict(PathSettings, raw.get("paths", {}), path="paths"),
        llm=llm,
        http=from_dict(HttpSettings, raw.get("http", {}), path="http"),
        ingest=from_dict(IngestSettings, raw.get("ingest", {}), path="ingest"),
        search=from_dict(SearchSettings, raw.get("search", {}), path="search"),
        email=from_dict(EmailSettings, raw.get("email", {}), path="email"),
        notify=from_dict(NotifySettings, raw.get("notify", {}), path="notify"),
        resume=from_dict(ResumeSettings, raw.get("resume", {}), path="resume"),
        guidance=from_dict(GuidanceSettings, raw.get("guidance", {}), path="guidance"),
        auto=auto,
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


def _read_toml(path: Path) -> dict[str, Any]:
    with path.open("rb") as f:
        return tomllib.load(f)
