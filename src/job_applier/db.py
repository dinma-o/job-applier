"""SQLite storage: the source of truth for companies, jobs and applications.

Spreadsheets are views/editors on top of this (see sheets/sync.py). All SQL lives
here so the rest of the code works with dataclasses only. Every query uses
parameters (never string formatting) so data from job boards cannot inject SQL.
"""

from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from dataclasses import asdict, fields, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterator

from .models import (
    AppStatus,
    Application,
    AtsType,
    FETCH_MODE_KEY,
    LEARNED_AT_KEY,
    Company,
    Job,
    JobState,
    LinkStatus,
    Remote,
    ScoreResult,
    Stage,
    Tier,
)
from .netcheck import is_outage_error, outage_sql
from .pipeline.filter import is_placeholder_location, reason_code
from .validation import to_jsonable

EMPTY_FETCH = "empty"  # fetch_runs.error note on an ok run that returned zero jobs
EMPTY_STREAK_WARN = 3  # this many empty fetches in a row are worth listing even if the board never had jobs
SUSPECT_ZERO = "suspect-zero"  # fetch_runs.error prefix for a board that suddenly returned nothing

SCHEMA = """
CREATE TABLE IF NOT EXISTS companies (
    company_id     TEXT PRIMARY KEY,
    name           TEXT NOT NULL,
    careers_url    TEXT NOT NULL DEFAULT '',
    resolved_url   TEXT NOT NULL DEFAULT '',
    ats_type       TEXT NOT NULL DEFAULT 'unknown',
    ats_config     TEXT NOT NULL DEFAULT '{}',      -- JSON object
    link_status    TEXT NOT NULL DEFAULT 'unchecked',
    last_checked   TEXT NOT NULL DEFAULT '',
    priority       TEXT NOT NULL DEFAULT '',
    industry       TEXT NOT NULL DEFAULT '',
    size           TEXT NOT NULL DEFAULT '',
    hq             TEXT NOT NULL DEFAULT '',
    remote_policy  TEXT NOT NULL DEFAULT '',
    why_interested TEXT NOT NULL DEFAULT '',
    source         TEXT NOT NULL DEFAULT '',
    notes          TEXT NOT NULL DEFAULT '',
    active         INTEGER NOT NULL DEFAULT 1
);

CREATE TABLE IF NOT EXISTS jobs (
    job_id           TEXT PRIMARY KEY,
    company_id       TEXT NOT NULL REFERENCES companies(company_id),
    source           TEXT NOT NULL,
    source_job_id    TEXT NOT NULL,
    title            TEXT NOT NULL,
    location         TEXT NOT NULL DEFAULT '',
    remote           TEXT NOT NULL DEFAULT 'unknown',
    url              TEXT NOT NULL DEFAULT '',
    apply_url        TEXT NOT NULL DEFAULT '',
    posted_at        TEXT NOT NULL DEFAULT '',
    description_text TEXT NOT NULL DEFAULT '',
    department       TEXT NOT NULL DEFAULT '',
    employment_type  TEXT NOT NULL DEFAULT '',
    location_scope   TEXT NOT NULL DEFAULT '',      -- 'canada_facet' when the list query was Canada-only
    closes_at        TEXT NOT NULL DEFAULT '',      -- application deadline when the ATS gives one
    first_seen       TEXT NOT NULL,
    last_seen        TEXT NOT NULL,
    is_open          INTEGER NOT NULL DEFAULT 1,
    missed_runs      INTEGER NOT NULL DEFAULT 0,
    closed_at        TEXT,                          -- set when a job is closed; NULL while open
    stage            TEXT NOT NULL DEFAULT 'new',
    filter_reason    TEXT NOT NULL DEFAULT '',
    filter_code      TEXT NOT NULL DEFAULT '',      -- stable code for filter_reason (YEARS_OVER_3, NON_CANADA ...)
    needs_refilter   INTEGER NOT NULL DEFAULT 0,    -- set when a re-seen job's title/location/description changed
    tier             TEXT,
    match_pct        REAL,
    score_json       TEXT NOT NULL DEFAULT '',
    packet_path      TEXT NOT NULL DEFAULT '',
    user_notes       TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS jobs_company ON jobs(company_id, is_open);
CREATE INDEX IF NOT EXISTS jobs_stage ON jobs(stage);

CREATE TABLE IF NOT EXISTS fetch_runs (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    company_id  TEXT NOT NULL,
    started_at  TEXT NOT NULL,
    finished_at TEXT NOT NULL,
    ok          INTEGER NOT NULL,
    job_count   INTEGER NOT NULL DEFAULT 0,
    error       TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS fetch_runs_company ON fetch_runs(company_id, id);

CREATE TABLE IF NOT EXISTS fetch_run_summaries (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    started_at        TEXT NOT NULL,
    finished_at       TEXT NOT NULL,
    scope             TEXT NOT NULL DEFAULT 'all',   -- all | scheduled | subset
    active            INTEGER NOT NULL DEFAULT 0,    -- active companies at the start
    attempted         INTEGER NOT NULL DEFAULT 0,
    ok                INTEGER NOT NULL DEFAULT 0,
    empty             INTEGER NOT NULL DEFAULT 0,
    failed            INTEGER NOT NULL DEFAULT 0,
    skipped_no_source INTEGER NOT NULL DEFAULT 0,
    deferred          INTEGER NOT NULL DEFAULT 0,
    detail_json       TEXT NOT NULL DEFAULT '{}'     -- id lists and reasons
);

-- one row per company per fetch run: what happened to it and, in plain words, why it was not read
CREATE TABLE IF NOT EXISTS fetch_company_results (
    run_id     INTEGER NOT NULL,              -- fetch_run_summaries.id
    company_id TEXT NOT NULL,
    status     TEXT NOT NULL,                 -- ok | empty | failed | not_checked | no_source
    kind       TEXT NOT NULL DEFAULT '',      -- '' | retry | need_link (only for the unread statuses)
    message    TEXT NOT NULL DEFAULT '',      -- the plain reason shown to the owner
    seconds    REAL NOT NULL DEFAULT 0,
    at         TEXT NOT NULL,
    detail     TEXT NOT NULL DEFAULT '',      -- the raw error, trimmed (never shown)
    PRIMARY KEY (run_id, company_id)
);
CREATE INDEX IF NOT EXISTS fetch_company_results_company ON fetch_company_results(company_id, run_id);

-- "Snooze 7 days" on a company that needs a new link: hidden from Needs you, the badge and the banner until then
CREATE TABLE IF NOT EXISTS company_snoozes (
    company_id TEXT PRIMARY KEY,
    until      TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS applications (
    application_id   TEXT PRIMARY KEY,
    job_id           TEXT NOT NULL,
    company          TEXT NOT NULL,
    role             TEXT NOT NULL,
    url              TEXT NOT NULL DEFAULT '',
    date_applied     TEXT NOT NULL DEFAULT '',
    resume_version   TEXT NOT NULL DEFAULT '',
    packet_path      TEXT NOT NULL DEFAULT '',
    status           TEXT NOT NULL DEFAULT 'applied',
    referral         TEXT NOT NULL DEFAULT '',
    contact          TEXT NOT NULL DEFAULT '',
    next_action      TEXT NOT NULL DEFAULT '',
    next_action_date TEXT NOT NULL DEFAULT '',
    notes            TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS apply_queue (
    job_id      TEXT PRIMARY KEY,
    status      TEXT NOT NULL,
    reason      TEXT NOT NULL DEFAULT '',
    detail      TEXT NOT NULL DEFAULT '',
    attempts    INTEGER NOT NULL DEFAULT 0,
    updated_at  TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS apply_queue_status ON apply_queue(status);

CREATE TABLE IF NOT EXISTS selections (
    job_id      TEXT PRIMARY KEY,
    selected_at TEXT NOT NULL,
    status      TEXT NOT NULL DEFAULT 'selected',
    message     TEXT NOT NULL DEFAULT '',
    updated_at  TEXT NOT NULL,
    forced_reason TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS enrich_attempts (
    job_id          TEXT PRIMARY KEY,
    attempts        INTEGER NOT NULL DEFAULT 0,
    last_attempt_at TEXT NOT NULL DEFAULT ''
);
"""

# Round 0 tables (eng-plan sections 1-5). Created idempotently by _migrate.
_EXTRA_SCHEMA = """
CREATE TABLE IF NOT EXISTS daily_runs (          -- one breadcrumb per daily launch, whatever happened
    id      INTEGER PRIMARY KEY AUTOINCREMENT,
    at      TEXT NOT NULL,
    trigger TEXT NOT NULL DEFAULT '',            -- launchd | web | cli
    pid     INTEGER NOT NULL DEFAULT 0,
    outcome TEXT NOT NULL DEFAULT '',            -- ran | skipped: already running | skipped: offline | ...
    note    TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS apply_url_overrides (  -- the owner's own link to one job's application form (A114)
    job_id  TEXT PRIMARY KEY,
    url     TEXT NOT NULL,
    set_at  TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS hidden_jobs (         -- owner's persistent Hide, keyed by job
    job_id    TEXT PRIMARY KEY,
    hidden_at TEXT NOT NULL,
    reason    TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS rescues (             -- owner rescued a rejected role
    job_id      TEXT PRIMARY KEY,
    rescued_at  TEXT NOT NULL,
    code        TEXT NOT NULL DEFAULT '',
    phrase      TEXT NOT NULL DEFAULT '',
    note        TEXT NOT NULL DEFAULT '',
    title       TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS meta (
    k TEXT PRIMARY KEY,
    v TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS lead_suggestions (    -- suggested companies from public lead lists (never auto-added)
    name_key    TEXT PRIMARY KEY,
    name        TEXT NOT NULL,
    reason      TEXT NOT NULL DEFAULT '',
    ats         TEXT NOT NULL DEFAULT '',
    apply_url   TEXT NOT NULL DEFAULT '',
    source      TEXT NOT NULL DEFAULT '',
    role_count  INTEGER NOT NULL DEFAULT 0,
    sample_json TEXT NOT NULL DEFAULT '[]',
    suggested_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS lead_dismissed (
    name_key     TEXT PRIMARY KEY,
    dismissed_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS application_events (  -- every status change of an application (UI reorg P0b)
    id              INTEGER PRIMARY KEY,
    application_id  TEXT NOT NULL,
    at              TEXT NOT NULL,
    from_status     TEXT,
    to_status       TEXT NOT NULL,
    source          TEXT NOT NULL,               -- web | mail | cli | auto | manual
    mail_message_id TEXT,
    note            TEXT,
    undone          INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS application_events_app ON application_events(application_id, at);
CREATE TABLE IF NOT EXISTS calendar_events (
    id              INTEGER PRIMARY KEY,
    application_id  TEXT,
    job_id          TEXT,
    kind            TEXT,                        -- interview | assessment | deadline | custom
    title           TEXT,
    starts_at       TEXT,
    ends_at         TEXT,
    all_day         INTEGER,
    approx          INTEGER,
    source          TEXT,                        -- mail | manual
    mail_message_id TEXT,
    done            INTEGER DEFAULT 0
);
CREATE TABLE IF NOT EXISTS skills (
    skill_id TEXT PRIMARY KEY,
    name     TEXT,
    category TEXT
);
CREATE TABLE IF NOT EXISTS skill_aliases (
    alias    TEXT PRIMARY KEY,
    skill_id TEXT
);
CREATE TABLE IF NOT EXISTS job_skills (
    job_id   TEXT,
    skill_id TEXT,
    source   TEXT,
    status   TEXT,
    required INTEGER,
    PRIMARY KEY (job_id, skill_id, source)
);
CREATE INDEX IF NOT EXISTS job_skills_skill ON job_skills(skill_id);
CREATE TABLE IF NOT EXISTS profile_skills (
    skill_id  TEXT PRIMARY KEY,
    bucket    TEXT,
    on_resume INTEGER
);
CREATE TABLE IF NOT EXISTS link_adds (            -- jobs the owner added by link (source 'manual_link'): advisory notes only
    job_id        TEXT PRIMARY KEY,
    added_at      TEXT NOT NULL,
    url           TEXT NOT NULL DEFAULT '',
    norm_url      TEXT NOT NULL DEFAULT '',
    ats_key       TEXT NOT NULL DEFAULT '',        -- ats:token:id, for duplicate detection
    readable      INTEGER NOT NULL DEFAULT 1,
    warnings_json TEXT NOT NULL DEFAULT '[]',
    notes         TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS link_adds_norm ON link_adds(norm_url);
"""

# Columns added to existing tables after they shipped: (table, column, DDL). Applied only if the table exists.
_ADDED_COLUMNS = (
    ("applications", "closed_at", "TEXT"),
    ("applications", "last_event_at", "TEXT"),
    ("applications", "outcome", "TEXT DEFAULT ''"),
    ("applications", "source", "TEXT DEFAULT 'tool'"),
    ("mail_events", "application_id", "TEXT"),
    ("mail_events", "needs_review", "INTEGER DEFAULT 0"),
    ("mail_events", "applied_at", "TEXT"),
    ("mail_events", "subtype", "TEXT DEFAULT ''"),
    # a read that returned only part of the board (page or rate cap): how many jobs it did read, and why it was cut short
    ("fetch_company_results", "partial", "INTEGER NOT NULL DEFAULT 0"),
    ("fetch_company_results", "jobs", "INTEGER NOT NULL DEFAULT 0"),
)

# Jobs the owner picked in the web app. selected = waiting for the worker; the rest follow the work.
SELECTION_STATUSES = ("selected", "tailoring", "filling", "needs_you", "interrupted", "ready_to_review", "submitted",
                      "held", "skipped", "failed", "cancelled")  # interrupted: its page was lost (A110)
SELECTION_ACTIVE = ("tailoring", "filling")  # the worker is on it right now

_JOB_FIELDS = [f.name for f in fields(Job)]
_COMPANY_FIELDS = [f.name for f in fields(Company)]
_APP_FIELDS = [f.name for f in fields(Application)]


def now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


now_iso_ = now_iso


class Database:
    def __init__(self, path: Path | str):
        self.path = Path(path)
        if str(path) != ":memory:":
            self.path.parent.mkdir(parents=True, exist_ok=True)
        # A103: wait up to 30 s for a competing writer instead of failing with "database is locked"; WAL lets
        # readers and one writer work at once (a no-op on :memory:).
        self.conn = sqlite3.connect(str(path), timeout=30)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA busy_timeout = 30000")
        self.conn.execute("PRAGMA journal_mode = WAL")
        self.conn.execute("PRAGMA foreign_keys = ON")
        self.conn.executescript(SCHEMA)
        self._migrate()

    def _migrate(self) -> None:
        """Additive migrations for databases created before a column existed (old rows stay NULL)."""
        cols = {r["name"] for r in self.conn.execute("PRAGMA table_info(jobs)")}
        if "closed_at" not in cols:
            self.conn.execute("ALTER TABLE jobs ADD COLUMN closed_at TEXT")
        if "filter_code" not in cols:
            self.conn.execute("ALTER TABLE jobs ADD COLUMN filter_code TEXT NOT NULL DEFAULT ''")
            for r in self.conn.execute("SELECT job_id, filter_reason FROM jobs WHERE filter_reason != ''").fetchall():
                self.conn.execute("UPDATE jobs SET filter_code = ? WHERE job_id = ?",
                                  (reason_code(r["filter_reason"]), r["job_id"]))
        if "needs_refilter" not in cols:
            self.conn.execute("ALTER TABLE jobs ADD COLUMN needs_refilter INTEGER NOT NULL DEFAULT 0")
        if "location_scope" not in cols:
            self.conn.execute("ALTER TABLE jobs ADD COLUMN location_scope TEXT NOT NULL DEFAULT ''")
        if "closes_at" not in cols:
            self.conn.execute("ALTER TABLE jobs ADD COLUMN closes_at TEXT NOT NULL DEFAULT ''")
        scols = {r["name"] for r in self.conn.execute("PRAGMA table_info(selections)")}
        if "forced_reason" not in scols:
            self.conn.execute("ALTER TABLE selections ADD COLUMN forced_reason TEXT NOT NULL DEFAULT ''")
        self.conn.executescript(_EXTRA_SCHEMA)
        fcols = {r["name"] for r in self.conn.execute("PRAGMA table_info(fetch_run_summaries)")}
        for name, ddl in (("trigger", "TEXT NOT NULL DEFAULT ''"), ("phase", "INTEGER NOT NULL DEFAULT 0"),
                          ("slept_seconds", "INTEGER NOT NULL DEFAULT 0"), ("state", "TEXT NOT NULL DEFAULT 'done'")):
            if name not in fcols:
                self.conn.execute(f"ALTER TABLE fetch_run_summaries ADD COLUMN {name} {ddl}")
        ecols = {r["name"] for r in self.conn.execute("PRAGMA table_info(enrich_attempts)")}
        if "reason" not in ecols:
            self.conn.execute("ALTER TABLE enrich_attempts ADD COLUMN reason TEXT NOT NULL DEFAULT ''")
        if "first_attempt_at" not in ecols:
            self.conn.execute("ALTER TABLE enrich_attempts ADD COLUMN first_attempt_at TEXT NOT NULL DEFAULT ''")
        for table, col, ddl in _ADDED_COLUMNS:
            have = {r["name"] for r in self.conn.execute(f"PRAGMA table_info({table})")}
            if have and col not in have:  # no columns = the table does not exist (mail_events is made by mailtrack)
                self.conn.execute(f"ALTER TABLE {table} ADD COLUMN {col} {ddl}")
        self.conn.commit()
        from .app_events import backfill  # cheap (one indexed anti-join), idempotent: runs on every open
        backfill(self)

    def close(self) -> None:
        self.conn.close()

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        """Commit on success, roll back on any exception."""
        try:
            yield self.conn
            self.conn.commit()
        except BaseException:
            self.conn.rollback()
            raise

    # ----------------------------------------------------------------- companies

    def upsert_company(self, c: Company) -> None:
        row = asdict(c)
        row["ats_config"] = json.dumps(c.ats_config, sort_keys=True)
        row["active"] = int(c.active)
        row["ats_type"] = c.ats_type.value
        row["link_status"] = c.link_status.value
        cols = ", ".join(_COMPANY_FIELDS)
        marks = ", ".join(f":{k}" for k in _COMPANY_FIELDS)
        updates = ", ".join(f"{k}=excluded.{k}" for k in _COMPANY_FIELDS if k != "company_id")
        with self.transaction() as tx:
            tx.execute(
                f"INSERT INTO companies ({cols}) VALUES ({marks}) "
                f"ON CONFLICT(company_id) DO UPDATE SET {updates}",
                row,
            )

    def get_company(self, company_id: str) -> Company | None:
        r = self.conn.execute("SELECT * FROM companies WHERE company_id = ?", (company_id,)).fetchone()
        return _row_to_company(r) if r else None

    def learn_bot_blocked(self, company_id: str, *, today: str | None = None) -> bool:
        """Remember that this company's site refuses plain HTTP: fetch it with the browser from now on, and give it the
        'bot_blocked' link status (a learned fact, not an error). True when something was learned (False = already known)."""
        c = self.get_company(company_id)
        if c is None or c.ats_config.get(FETCH_MODE_KEY) == "browser" and c.link_status == LinkStatus.BOT_BLOCKED:
            return False
        cfg = {**c.ats_config, FETCH_MODE_KEY: "browser", LEARNED_AT_KEY: today or now_iso()[:10]}
        self.upsert_company(replace(c, ats_config=cfg, link_status=LinkStatus.BOT_BLOCKED))
        return True

    def list_companies(self, *, active_only: bool = True) -> list[Company]:
        sql = "SELECT * FROM companies" + (" WHERE active = 1" if active_only else "")
        return [_row_to_company(r) for r in self.conn.execute(sql + " ORDER BY name")]

    # ---------------------------------------------------------------------- jobs

    def upsert_seen_jobs(self, jobs: list[Job], *, now: str | None = None) -> tuple[list[str], list[str]]:
        """Insert new jobs (stage NEW) and refresh existing ones.

        Re-seen jobs are marked open again, ``missed_runs`` resets, and pipeline
        fields (stage, tier, notes) are left alone. Returns (new_ids, existing_ids).
        """
        now = now or now_iso()
        new_ids: list[str] = []
        existing_ids: list[str] = []
        with self.transaction() as tx:
            for job in jobs:
                row = asdict(job)
                row["remote"] = job.remote.value
                old = tx.execute("SELECT * FROM jobs WHERE job_id = ?", (job.job_id,)).fetchone()
                if old:
                    # Merge rules: an empty incoming value never overwrites a stored one (a listing-only fetch
                    # carries no text); a placeholder location never replaces a real one; posted_at keeps the
                    # EARLIEST known date, so "30+ days ago" approximations and updated_at fallbacks cannot
                    # make an old posting look new forever.
                    for k in ("description_text", "location", "apply_url", "url", "department", "employment_type",
                              "location_scope", "closes_at"):
                        if not (row[k] or "").strip():
                            row[k] = old[k]
                    if (old["location"] or "").strip() and _is_placeholder(row["location"]):
                        row["location"] = old["location"]
                    row["posted_at"] = _earliest(old["posted_at"], row["posted_at"])
                    changed = any((old[k] or "") != (row[k] or "") for k in ("title", "location", "description_text"))
                    sets = ", ".join(f"{k}=:{k}" for k in _JOB_FIELDS if k != "job_id")
                    tx.execute(
                        f"UPDATE jobs SET {sets}, last_seen=:now, is_open=1, missed_runs=0, closed_at=NULL, "
                        "needs_refilter = needs_refilter OR :changed WHERE job_id=:job_id",
                        {**row, "now": now, "changed": int(changed)},
                    )
                    existing_ids.append(job.job_id)
                else:
                    cols = ", ".join(_JOB_FIELDS)
                    marks = ", ".join(f":{k}" for k in _JOB_FIELDS)
                    tx.execute(
                        f"INSERT INTO jobs ({cols}, first_seen, last_seen, stage) "
                        f"VALUES ({marks}, :now, :now, 'new')",
                        {**row, "now": now},
                    )
                    new_ids.append(job.job_id)
        return new_ids, existing_ids

    def mark_missing(self, company_id: str, seen_ids: set[str], *, close_after: int) -> list[str]:
        """Bump ``missed_runs`` for open jobs of ``company_id`` not in ``seen_ids``.

        Call ONLY after a successful fetch. Jobs reaching ``close_after`` misses
        are closed. Returns the IDs closed by this call.
        """
        closed: list[str] = []
        with self.transaction() as tx:
            rows = tx.execute(
                "SELECT job_id, missed_runs FROM jobs WHERE company_id = ? AND is_open = 1 AND source != 'manual_link'",
                (company_id,),
            ).fetchall()
            for r in rows:
                if r["job_id"] in seen_ids:
                    continue
                missed = r["missed_runs"] + 1
                is_open = 0 if missed >= close_after else 1
                tx.execute(
                    "UPDATE jobs SET missed_runs = ?, is_open = ?, closed_at = ? WHERE job_id = ?",
                    (missed, is_open, None if is_open else now_iso(), r["job_id"]),
                )
                if not is_open:
                    closed.append(r["job_id"])
        if closed:
            self.retire_closed(closed)
        return closed

    CLOSED_NOTE = "This posting has closed."

    def retire_closed(self, job_ids: list[str] | None = None) -> list[str]:
        """Move closed postings out of the owner's queues: an apply_queue row waiting on the owner (needs_human,
        ready_to_review) or a pick not yet running becomes 'skipped' with reason 'posting_closed'. Rows are kept, so
        it is reversible: pick the job again if it reopens. A job the worker is running right now is left to the
        worker's own check. ``job_ids`` limits it to those jobs; None checks every closed job. Returns the ids moved."""
        ids = list(job_ids) if job_ids is not None else None
        scope = ""
        args: list = []
        if ids is not None:
            if not ids:
                return []
            scope = f" AND job_id IN ({','.join('?' * len(ids))})"
            args = ids
        moved: set[str] = set()
        closed = "job_id IN (SELECT job_id FROM jobs WHERE is_open = 0)"
        now = now_iso()
        with self.transaction() as tx:
            for r in tx.execute(f"SELECT job_id FROM apply_queue WHERE status IN ('needs_human','ready_to_review') AND {closed}{scope}", args).fetchall():
                tx.execute("UPDATE apply_queue SET status='skipped', reason='posting_closed', detail=?, updated_at=? WHERE job_id=?",
                           (self.CLOSED_NOTE, now, r["job_id"]))
                moved.add(r["job_id"])
            for r in tx.execute(f"SELECT job_id FROM selections WHERE status IN ('selected','needs_you','interrupted','ready_to_review') AND {closed}{scope}", args).fetchall():
                tx.execute("UPDATE selections SET status='skipped', message=?, updated_at=? WHERE job_id=?",
                           (self.CLOSED_NOTE, now, r["job_id"]))
                moved.add(r["job_id"])
        return sorted(moved)

    def get_job(self, job_id: str) -> JobState | None:
        r = self.conn.execute("SELECT * FROM jobs WHERE job_id = ?", (job_id,)).fetchone()
        return _row_to_state(r) if r else None

    def list_jobs(
        self,
        *,
        stages: list[Stage] | None = None,
        open_only: bool = True,
        company_id: str | None = None,
        since: str | None = None,  # first_seen >= since (ISO)
    ) -> list[JobState]:
        sql, args = "SELECT * FROM jobs WHERE 1=1", []
        if stages:
            sql += f" AND stage IN ({', '.join('?' * len(stages))})"
            args += [s.value for s in stages]
        if open_only:
            sql += " AND is_open = 1"
        if company_id:
            sql += " AND company_id = ?"
            args.append(company_id)
        if since:
            sql += " AND first_seen >= ?"
            args.append(since)
        sql += " ORDER BY COALESCE(match_pct, -1) DESC, first_seen DESC"
        return [_row_to_state(r) for r in self.conn.execute(sql, args)]

    def set_stage(self, job_id: str, stage: Stage, *, filter_reason: str = "") -> None:
        """Move a job to ``stage``. Also stores the stable code of ``filter_reason`` and clears needs_refilter
        (whoever sets a stage has just looked at the job's current content)."""
        with self.transaction() as tx:
            tx.execute(
                "UPDATE jobs SET stage = ?, filter_reason = ?, filter_code = ?, needs_refilter = 0 WHERE job_id = ?",
                (stage.value, filter_reason, reason_code(filter_reason), job_id),
            )

    def jobs_needing_refilter(self) -> list[JobState]:
        """Open jobs whose title, location or description changed since the rules last looked at them."""
        rows = self.conn.execute("SELECT * FROM jobs WHERE needs_refilter = 1 AND is_open = 1").fetchall()
        return [_row_to_state(r) for r in rows]

    def clear_needs_refilter(self, job_id: str) -> None:
        with self.transaction() as tx:
            tx.execute("UPDATE jobs SET needs_refilter = 0 WHERE job_id = ?", (job_id,))

    def save_score(self, result: ScoreResult) -> None:
        """Store a score. Moves PASSED_FILTER -> SCORED; never overrides a user decision."""
        with self.transaction() as tx:
            tx.execute(
                "UPDATE jobs SET tier = ?, match_pct = ?, score_json = ?, "
                "stage = CASE WHEN stage IN ('passed_filter', 'new') THEN 'scored' ELSE stage END "
                "WHERE job_id = ?",
                (result.tier.value, result.match_pct, json.dumps(to_jsonable(result)), result.job_id),
            )

    def clear_score(self, job_id: str) -> None:
        """Drop a stored score; an auto-scored job returns to PASSED_FILTER, a decided one keeps its stage."""
        with self.transaction() as tx:
            tx.execute(
                "UPDATE jobs SET tier = NULL, match_pct = NULL, score_json = '', "
                "stage = CASE WHEN stage = 'scored' THEN 'passed_filter' ELSE stage END WHERE job_id = ?",
                (job_id,),
            )

    def set_packet_path(self, job_id: str, path: str) -> None:
        with self.transaction() as tx:
            tx.execute("UPDATE jobs SET packet_path = ? WHERE job_id = ?", (path, job_id))

    def set_user_notes(self, job_id: str, notes: str) -> None:
        with self.transaction() as tx:
            tx.execute("UPDATE jobs SET user_notes = ? WHERE job_id = ?", (notes, job_id))

    # ------------------------------------------------------------------ fetch runs

    def record_fetch_run(
        self, company_id: str, *, started_at: str, ok: bool, job_count: int = 0, error: str = ""
    ) -> None:
        with self.transaction() as tx:
            tx.execute(
                "INSERT INTO fetch_runs (company_id, started_at, finished_at, ok, job_count, error) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (company_id, started_at, now_iso(), int(ok), job_count, error[:500]),
            )

    def record_fetch_summary(self, *, started_at: str, scope: str, active: int, attempted: int, ok: int, empty: int,
                             failed: int, skipped_no_source: int, deferred: int, detail: dict) -> int:
        with self.transaction() as tx:
            cur = tx.execute(
                "INSERT INTO fetch_run_summaries (started_at, finished_at, scope, active, attempted, ok, empty, failed,"
                " skipped_no_source, deferred, detail_json) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (started_at, now_iso(), scope, active, attempted, ok, empty, failed, skipped_no_source, deferred,
                 json.dumps(detail)))
            return int(cur.lastrowid or 0)

    def start_fetch_summary(self, *, started_at: str, scope: str, trigger: str = "", phase: int = 0,
                            active: int = 0) -> int:
        """Insert a 'running' summary row at the start of a run (finished_at stays '') and return its id."""
        with self.transaction() as tx:
            cur = tx.execute(
                "INSERT INTO fetch_run_summaries (started_at, finished_at, scope, active, trigger, phase, state)"
                " VALUES (?, '', ?, ?, ?, ?, 'running')", (started_at, scope, active, trigger, int(phase)))
            return int(cur.lastrowid or 0)

    def finish_fetch_summary(self, run_id: int, *, state: str = "done", attempted: int = 0, ok: int = 0,
                             empty: int = 0, failed: int = 0, skipped_no_source: int = 0, deferred: int = 0,
                             slept_seconds: int = 0, detail: dict | None = None) -> None:
        with self.transaction() as tx:
            tx.execute(
                "UPDATE fetch_run_summaries SET finished_at = ?, state = ?, attempted = ?, ok = ?, empty = ?,"
                " failed = ?, skipped_no_source = ?, deferred = ?, slept_seconds = ?, detail_json = ? WHERE id = ?",
                (now_iso(), state, attempted, ok, empty, failed, skipped_no_source, deferred, int(slept_seconds),
                 json.dumps(detail or {}), run_id))

    def add_slept_seconds(self, run_id: int, seconds: int) -> None:
        with self.transaction() as tx:
            tx.execute("UPDATE fetch_run_summaries SET slept_seconds = slept_seconds + ? WHERE id = ?",
                       (int(seconds), run_id))

    def abandon_running_summaries(self, *, except_id: int | None = None) -> int:
        """Close rows still 'running' (their process is gone) as 'abandoned'; returns how many."""
        with self.transaction() as tx:
            cur = tx.execute(
                "UPDATE fetch_run_summaries SET state = 'abandoned', finished_at = ? WHERE state = 'running'"
                " AND id != ?", (now_iso(), except_id or 0))
            return cur.rowcount

    # ---- daily launch breadcrumbs

    def add_daily_run(self, *, trigger: str, outcome: str, pid: int = 0, note: str = "", at: str | None = None) -> int:
        with self.transaction() as tx:
            cur = tx.execute("INSERT INTO daily_runs (at, trigger, pid, outcome, note) VALUES (?,?,?,?,?)",
                             (at or now_iso(), trigger, int(pid), outcome[:200], note[:500]))
            return int(cur.lastrowid or 0)

    def recent_daily_runs(self, limit: int = 20) -> list[dict]:
        return [dict(r) for r in self.conn.execute("SELECT * FROM daily_runs ORDER BY id DESC LIMIT ?", (limit,))]

    # ---- hide (persistent, keyed by job)

    def hide_job(self, job_id: str, reason: str = "") -> None:
        with self.transaction() as tx:
            tx.execute("INSERT OR IGNORE INTO hidden_jobs (job_id, hidden_at, reason) VALUES (?,?,?)",
                       (job_id, now_iso(), reason[:200]))

    def unhide_job(self, job_id: str) -> None:
        with self.transaction() as tx:
            tx.execute("DELETE FROM hidden_jobs WHERE job_id = ?", (job_id,))

    def hidden_ids(self) -> set[str]:
        return {r["job_id"] for r in self.conn.execute("SELECT job_id FROM hidden_jobs")}

    # ---- rescue (owner overrides a rejection)

    def add_rescue(self, job_id: str, *, code: str = "", phrase: str = "", note: str = "", title: str = "") -> None:
        with self.transaction() as tx:
            tx.execute("INSERT OR IGNORE INTO rescues (job_id, rescued_at, code, phrase, note, title) "
                       "VALUES (?,?,?,?,?,?)", (job_id, now_iso(), code, phrase[:200], note[:300], title[:300]))

    def rescued_ids(self) -> set[str]:
        return {r["job_id"] for r in self.conn.execute("SELECT job_id FROM rescues")}

    def list_rescues(self) -> list[dict]:
        return [dict(r) for r in self.conn.execute("SELECT * FROM rescues ORDER BY rescued_at, job_id")]

    def remove_rescue(self, job_id: str) -> bool:
        """Delete the rescue row (the Undo on the Rejected page). True when a row was removed. The caller re-judges the job."""
        with self.transaction() as tx:
            return tx.execute("DELETE FROM rescues WHERE job_id = ?", (job_id,)).rowcount > 0

    # ---- meta key/value (e.g. criteria fingerprint)

    def get_meta(self, key: str, default: str = "") -> str:
        r = self.conn.execute("SELECT v FROM meta WHERE k = ?", (key,)).fetchone()
        return r["v"] if r else default

    def set_meta(self, key: str, value: str) -> None:
        with self.transaction() as tx:
            tx.execute("INSERT INTO meta (k, v) VALUES (?, ?) ON CONFLICT(k) DO UPDATE SET v = excluded.v",
                       (key, value))

    # ---- lead suggestions (suggest only; never adds a company)

    def upsert_lead_suggestion(self, name_key: str, name: str, *, reason: str = "", ats: str = "",
                               apply_url: str = "", source: str = "", role_count: int = 0,
                               sample: list | None = None) -> None:
        with self.transaction() as tx:
            tx.execute(
                "INSERT INTO lead_suggestions (name_key, name, reason, ats, apply_url, source, role_count,"
                " sample_json, suggested_at) VALUES (?,?,?,?,?,?,?,?,?) ON CONFLICT(name_key) DO UPDATE SET"
                " name = excluded.name, reason = excluded.reason, ats = excluded.ats, apply_url = excluded.apply_url,"
                " source = excluded.source, role_count = excluded.role_count, sample_json = excluded.sample_json",
                (name_key, name[:200], reason[:300], ats[:40], apply_url[:500], source[:200], int(role_count),
                 json.dumps(sample or []), now_iso()))

    def lead_suggestions(self) -> list[dict]:
        """Open suggestions (not dismissed), most roles first. ``sample`` is the parsed sample list."""
        from .sheets.dedupe import name_key

        tracked = {name_key(r["name"]) for r in self.conn.execute("SELECT name FROM companies")}
        out = []
        for r in self.conn.execute(
                "SELECT * FROM lead_suggestions WHERE name_key NOT IN (SELECT name_key FROM lead_dismissed)"
                " ORDER BY role_count DESC, name"):
            if r["name_key"] in tracked:  # already a company here: nothing to suggest
                continue
            d = dict(r)
            d["sample"] = json.loads(d.pop("sample_json") or "[]")
            out.append(d)
        return out

    def set_apply_override(self, job_id: str, url: str) -> None:
        """Remember the link the owner gave for this job's application form (A114). The apply flow opens it first."""
        with self.transaction() as tx:
            tx.execute("INSERT INTO apply_url_overrides (job_id, url, set_at) VALUES (?,?,?) "
                       "ON CONFLICT(job_id) DO UPDATE SET url = excluded.url, set_at = excluded.set_at",
                       (job_id, url[:500], now_iso()))

    def get_apply_override(self, job_id: str) -> str:
        r = self.conn.execute("SELECT url FROM apply_url_overrides WHERE job_id = ?", (job_id,)).fetchone()
        return r["url"] if r else ""

    def dismiss_lead(self, name_key: str) -> None:
        with self.transaction() as tx:
            tx.execute("INSERT OR IGNORE INTO lead_dismissed (name_key, dismissed_at) VALUES (?,?)",
                       (name_key, now_iso()))

    def undismiss_lead(self, name_key: str) -> None:
        """Put a dismissed suggestion back (the batch Undo)."""
        with self.transaction() as tx:
            tx.execute("DELETE FROM lead_dismissed WHERE name_key = ?", (name_key,))

    def delete_unused_company(self, company_id: str) -> bool:
        """Remove a company that has never been fetched (no jobs, no check history). False when it has any."""
        with self.transaction() as tx:
            for t in ("jobs", "fetch_runs", "fetch_company_results", "company_snoozes"):
                try:
                    if tx.execute(f"SELECT 1 FROM {t} WHERE company_id = ? LIMIT 1", (company_id,)).fetchone():
                        return False
                except Exception:  # noqa: BLE001 - a table this build does not have
                    continue
            return tx.execute("DELETE FROM companies WHERE company_id = ?", (company_id,)).rowcount > 0

    def dismissed_leads(self) -> set[str]:
        return {r["name_key"] for r in self.conn.execute("SELECT name_key FROM lead_dismissed")}

    def clear_lead_suggestions(self) -> None:
        with self.transaction() as tx:
            tx.execute("DELETE FROM lead_suggestions")

    def record_company_results(self, run_id: int, rows: list[tuple]) -> None:
        """rows: (company_id, status, kind, message, seconds, detail[, partial, jobs]). Replaces any earlier row of the
        same run. ``partial`` (0/1) and ``jobs`` say a read returned only part of the board and how many jobs it read."""
        at = now_iso()
        full = [(tuple(r) + (0, 0))[:8] for r in rows]
        with self.transaction() as tx:
            tx.executemany(
                "INSERT OR REPLACE INTO fetch_company_results (run_id, company_id, status, kind, message, seconds, at, detail, "
                "partial, jobs) VALUES (?,?,?,?,?,?,?,?,?,?)",
                [(run_id, c, st, k, m[:200], float(sec or 0), at, d[:300], int(bool(p)), int(j or 0))
                 for c, st, k, m, sec, d, p, j in full])

    def snooze_company(self, company_id: str, until_iso: str) -> None:
        with self.transaction() as tx:
            tx.execute("INSERT OR REPLACE INTO company_snoozes (company_id, until) VALUES (?, ?)", (company_id, until_iso))

    def snoozed_ids(self, now_iso: str | None = None) -> set[str]:
        return {r["company_id"] for r in self.conn.execute(
            "SELECT company_id FROM company_snoozes WHERE until > ?", (now_iso or now_iso_(),))}

    def recent_company_statuses(self, company_id: str, limit: int, *, before_run: int | None = None,
                                scopes: tuple[str, ...] = ("all", "scheduled")) -> list[str]:
        """The company's newest statuses in full/scheduled runs (newest first)."""
        marks = ",".join("?" for _ in scopes)
        sql = (f"SELECT r.status FROM fetch_company_results r JOIN fetch_run_summaries s ON s.id = r.run_id "
               f"WHERE r.company_id = ? AND s.scope IN ({marks})" + (" AND r.run_id < ?" if before_run else "")
               + " ORDER BY r.run_id DESC LIMIT ?")
        args = [company_id, *scopes] + ([before_run] if before_run else []) + [limit]
        return [r["status"] for r in self.conn.execute(sql, args)]

    def last_fetch_summary(self, *, scope: str | None = None) -> dict | None:
        """The newest run summary as a dict (``detail`` parsed), or None. ``scope`` filters (e.g. 'all')."""
        sql = "SELECT * FROM fetch_run_summaries" + (" WHERE scope = ?" if scope else "") + " ORDER BY id DESC LIMIT 1"
        r = self.conn.execute(sql, (scope,) if scope else ()).fetchone()
        if not r:
            return None
        d = dict(r)
        try:
            d["detail"] = json.loads(d.pop("detail_json") or "{}")
        except ValueError:
            d["detail"] = {}
        return d

    def last_successful_job_count(self, company_id: str) -> int | None:
        r = self.conn.execute(
            "SELECT job_count FROM fetch_runs WHERE company_id = ? AND ok = 1 AND error NOT LIKE 'canary-drop%' "
            "ORDER BY id DESC LIMIT 1",
            (company_id,),
        ).fetchone()
        return r["job_count"] if r else None

    def suspect_zero_streak(self, company_id: str) -> int:
        """How many of the latest runs in a row were 'returned 0 jobs although it had some' (see ingest)."""
        rows = self.conn.execute(
            "SELECT error FROM fetch_runs WHERE company_id = ? ORDER BY id DESC LIMIT 10", (company_id,)
        ).fetchall()
        streak = 0
        for r in rows:
            if is_outage_error(r["error"]):
                continue  # an offline run says nothing about the board
            if not r["error"].startswith(SUSPECT_ZERO):
                break
            streak += 1
        return streak

    def error_prefix_streak(self, company_id: str, prefix: str) -> int:
        """How many of the latest runs in a row have a ``fetch_runs.error`` starting with ``prefix``."""
        rows = self.conn.execute(
            "SELECT error FROM fetch_runs WHERE company_id = ? ORDER BY id DESC LIMIT 10", (company_id,)
        ).fetchall()
        streak = 0
        for r in rows:
            if is_outage_error(r["error"]):
                continue
            if not r["error"].startswith(prefix):
                break
            streak += 1
        return streak

    def empty_fetch_streak(self, company_id: str) -> int:
        """How many of the latest runs in a row returned zero jobs (ok-and-empty, or a suspect-zero run)."""
        rows = self.conn.execute(
            "SELECT ok, job_count, error FROM fetch_runs WHERE company_id = ? ORDER BY id DESC LIMIT 50",
            (company_id,),
        ).fetchall()
        streak = 0
        for r in rows:
            if not r["ok"] and is_outage_error(r["error"]):
                continue  # offline run: neither extends nor breaks the streak
            if r["error"].startswith(SUSPECT_ZERO) or (r["ok"] and r["job_count"] == 0):
                streak += 1
            else:
                break
        return streak

    def empty_fetch_streaks(self, min_runs: int = EMPTY_STREAK_WARN) -> list[tuple[str, int]]:
        """(company_id, consecutive empty fetches) for companies at or over ``min_runs``, worst first. Read-only."""
        ids = [r[0] for r in self.conn.execute("SELECT DISTINCT company_id FROM fetch_runs").fetchall()]
        out = [(c, n) for c in ids if (n := self.empty_fetch_streak(c)) >= min_runs]
        return sorted(out, key=lambda t: (-t[1], t[0]))

    def recent_fetch_outcomes(self, company_id: str, n: int = 3) -> list[tuple[bool, int]]:
        """(ok, job_count) of the latest ``n`` runs, newest first."""
        clause, params = outage_sql()
        rows = self.conn.execute(
            f"SELECT ok, job_count FROM fetch_runs WHERE company_id = ? AND {clause} ORDER BY id DESC LIMIT ?",
            (company_id, *params, n)).fetchall()
        return [(bool(r["ok"]), r["job_count"]) for r in rows]

    def last_fetch_started(self, company_id: str) -> str:
        clause, params = outage_sql()
        r = self.conn.execute(
            f"SELECT started_at FROM fetch_runs WHERE company_id = ? AND {clause} ORDER BY id DESC LIMIT 1",
            (company_id, *params)).fetchone()
        return r["started_at"] if r else ""

    def recent_fetch_failures(self, since: str) -> list[sqlite3.Row]:
        clause, params = outage_sql()
        return self.conn.execute(
            f"SELECT company_id, started_at, error FROM fetch_runs WHERE ok = 0 AND started_at >= ? AND {clause} "
            "ORDER BY id DESC",
            (since, *params),
        ).fetchall()

    def recent_outage_failures(self, since: str) -> int:
        """How many recorded failures since ``since`` were really network outages (legacy rows; not company failures)."""
        rows = self.conn.execute("SELECT error FROM fetch_runs WHERE ok = 0 AND started_at >= ?", (since,)).fetchall()
        return sum(1 for r in rows if is_outage_error(r["error"]))

    # ---------------------------------------------------------------- applications

    # ---- apply queue: one row per job, so nothing waits on a person and a retry never starts over blind

    def set_queue(self, job_id: str, status: str, *, reason: str = "", detail: str = "") -> None:
        with self.transaction() as tx:
            tx.execute(
                """INSERT INTO apply_queue (job_id, status, reason, detail, attempts, updated_at)
                   VALUES (?, ?, ?, ?, 1, ?)
                   ON CONFLICT(job_id) DO UPDATE SET status = excluded.status, reason = excluded.reason,
                       detail = excluded.detail, attempts = apply_queue.attempts + 1, updated_at = excluded.updated_at""",
                (job_id, str(status), reason, detail[:500], now_iso()))

    def get_queue(self, job_id: str) -> sqlite3.Row | None:
        return self.conn.execute("SELECT * FROM apply_queue WHERE job_id = ?", (job_id,)).fetchone()

    # ---- selections (web app): the jobs the owner picked; the worker processes them oldest first

    def select_job(self, job_id: str, *, message: str = "", forced_reason: str = "") -> None:
        """Pick a job (or pick it again after it ended failed / cancelled / skipped). ``forced_reason`` records that
        the owner picked a Maybe role the rules could not confirm yet (the override), and why."""
        now = now_iso()
        with self.transaction() as tx:
            tx.execute(
                """INSERT INTO selections (job_id, selected_at, status, message, updated_at, forced_reason) VALUES (?, ?, 'selected', ?, ?, ?)
                   ON CONFLICT(job_id) DO UPDATE SET selected_at = excluded.selected_at, status = 'selected',
                       message = excluded.message, updated_at = excluded.updated_at, forced_reason = excluded.forced_reason""",
                (job_id, now, message[:500], now, forced_reason[:200]))

    def set_selection(self, job_id: str, status: str, message: str = "") -> None:
        if status not in SELECTION_STATUSES:
            raise ValueError(f"unknown selection status {status!r}")
        with self.transaction() as tx:
            tx.execute("UPDATE selections SET status = ?, message = ?, updated_at = ? WHERE job_id = ?",
                       (status, message[:500], now_iso(), job_id))

    def get_selection(self, job_id: str) -> sqlite3.Row | None:
        return self.conn.execute("SELECT * FROM selections WHERE job_id = ?", (job_id,)).fetchone()

    def list_selections(self, statuses: list[str] | None = None) -> list[sqlite3.Row]:
        """Oldest pick first."""
        if not statuses:
            return self.conn.execute("SELECT * FROM selections ORDER BY selected_at, rowid").fetchall()
        marks = ",".join("?" * len(statuses))
        return self.conn.execute(f"SELECT * FROM selections WHERE status IN ({marks}) ORDER BY selected_at, rowid",
                                 list(statuses)).fetchall()

    # ---- jobs added by link (web app "Add jobs by link"): the advisory warnings and the owner's note, per job

    def save_link_add(self, job_id: str, *, url: str, norm_url: str, ats_key: str, readable: bool,
                      warnings: list[str], notes: str = "") -> None:
        with self.transaction() as tx:
            tx.execute(
                """INSERT INTO link_adds (job_id, added_at, url, norm_url, ats_key, readable, warnings_json, notes)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT(job_id) DO UPDATE SET url = excluded.url, norm_url = excluded.norm_url, ats_key = excluded.ats_key,
                       readable = excluded.readable, warnings_json = excluded.warnings_json, notes = excluded.notes""",
                (job_id, now_iso(), url[:500], norm_url[:500], ats_key[:300], int(readable),
                 json.dumps([str(w)[:80] for w in warnings][:8]), notes[:300]))

    def link_adds(self) -> dict[str, dict]:
        """job_id -> {url, norm_url, ats_key, readable, warnings, notes, added_at}."""
        out: dict[str, dict] = {}
        for r in self.conn.execute("SELECT * FROM link_adds"):
            try:
                warns = json.loads(r["warnings_json"] or "[]")
            except ValueError:
                warns = []
            out[r["job_id"]] = {"url": r["url"], "norm_url": r["norm_url"], "ats_key": r["ats_key"], "readable": bool(r["readable"]),
                                "warnings": [w for w in warns if isinstance(w, str)], "notes": r["notes"], "added_at": r["added_at"]}
        return out

    # ---- enrich backoff: a provisional role whose last description read did not resolve it waits before the next try

    def record_enrich_attempt(self, job_id: str, when: str | None = None, reason: str = "") -> None:
        at = when or now_iso()
        with self.transaction() as tx:
            tx.execute("""INSERT INTO enrich_attempts (job_id, attempts, last_attempt_at, reason, first_attempt_at)
                          VALUES (?, 1, ?, ?, ?)
                          ON CONFLICT(job_id) DO UPDATE SET attempts = attempts + 1,
                              last_attempt_at = excluded.last_attempt_at, reason = excluded.reason,
                              first_attempt_at = CASE WHEN first_attempt_at = '' THEN excluded.first_attempt_at
                                                      ELSE first_attempt_at END""",
                       (job_id, at, reason, at))

    def enrich_attempt_info(self, job_id: str) -> dict | None:
        """{attempts, last_attempt_at, first_attempt_at, reason} for the job, or None if never attempted."""
        r = self.conn.execute("SELECT attempts, last_attempt_at, first_attempt_at, reason FROM enrich_attempts "
                              "WHERE job_id = ?", (job_id,)).fetchone()
        return dict(r) if r else None

    def recent_enrich_attempts(self, since_iso: str) -> set[str]:
        """Job ids whose last enrich attempt was at or after ``since_iso``."""
        return {r["job_id"] for r in self.conn.execute(
            "SELECT job_id FROM enrich_attempts WHERE last_attempt_at >= ?", (since_iso,))}

    def enrich_attempts(self, job_id: str) -> int:
        r = self.conn.execute("SELECT attempts FROM enrich_attempts WHERE job_id = ?", (job_id,)).fetchone()
        return int(r["attempts"]) if r else 0

    def reset_queue(self, job_id: str) -> None:
        """Delete the queue row (and so its attempt count): the job is new again."""
        with self.transaction() as tx:
            tx.execute("DELETE FROM apply_queue WHERE job_id = ?", (job_id,))

    def list_queue(self, statuses: list[str] | None = None) -> list[sqlite3.Row]:
        if not statuses:
            return self.conn.execute("SELECT * FROM apply_queue ORDER BY updated_at").fetchall()
        marks = ",".join("?" * len(statuses))
        return self.conn.execute(f"SELECT * FROM apply_queue WHERE status IN ({marks}) ORDER BY updated_at",
                                 [str(x) for x in statuses]).fetchall()

    def upsert_application(self, app: Application) -> None:
        row = asdict(app)
        row["status"] = app.status.value
        cols = ", ".join(_APP_FIELDS)
        marks = ", ".join(f":{k}" for k in _APP_FIELDS)
        updates = ", ".join(f"{k}=excluded.{k}" for k in _APP_FIELDS if k != "application_id")
        with self.transaction() as tx:
            tx.execute(
                f"INSERT INTO applications ({cols}) VALUES ({marks}) "
                f"ON CONFLICT(application_id) DO UPDATE SET {updates}",
                row,
            )

    def get_application(self, application_id: str) -> Application | None:
        r = self.conn.execute(
            "SELECT * FROM applications WHERE application_id = ?", (application_id,)
        ).fetchone()
        return _row_to_app(r) if r else None

    def list_applications(self) -> list[Application]:
        return [
            _row_to_app(r)
            for r in self.conn.execute("SELECT * FROM applications ORDER BY date_applied DESC")
        ]


# ---------------------------------------------------------------- row converters


def _row_to_company(r: sqlite3.Row) -> Company:
    d = dict(r)
    d["ats_type"] = AtsType(d["ats_type"])
    d["link_status"] = LinkStatus(d["link_status"])
    d["ats_config"] = json.loads(d["ats_config"] or "{}")
    d["active"] = bool(d["active"])
    return Company(**d)


def _is_placeholder(location: str) -> bool:
    return is_placeholder_location(location)


def _parse_when(text: str) -> datetime | None:
    try:
        d = datetime.fromisoformat((text or "").strip())
    except ValueError:
        return None
    return d if d.tzinfo else d.replace(tzinfo=timezone.utc)


def _earliest(old: str, new: str) -> str:
    """The earlier of two posted dates. Empty or unreadable values never win over a readable one."""
    if not (new or "").strip():
        return old or ""
    if not (old or "").strip():
        return new
    a, b = _parse_when(old), _parse_when(new)
    if a is None:
        return new if b is not None else old
    if b is None:
        return old
    return old if a <= b else new


def _row_to_state(r: sqlite3.Row) -> JobState:
    d = dict(r)
    job = Job(**{k: d[k] for k in _JOB_FIELDS})
    job.remote = Remote(job.remote)
    return JobState(
        job=job,
        first_seen=d["first_seen"],
        last_seen=d["last_seen"],
        is_open=bool(d["is_open"]),
        missed_runs=d["missed_runs"],
        stage=Stage(d["stage"]),
        filter_reason=d["filter_reason"],
        filter_code=d["filter_code"],
        tier=Tier(d["tier"]) if d["tier"] else None,
        match_pct=d["match_pct"],
        score_json=d["score_json"],
        packet_path=d["packet_path"],
        user_notes=d["user_notes"],
    )


def _row_to_app(r: sqlite3.Row) -> Application:
    d = {k: r[k] for k in _APP_FIELDS}  # extra columns (closed_at, source, ...) are read with SQL, not the dataclass
    d["status"] = AppStatus(d["status"])
    return Application(**d)
