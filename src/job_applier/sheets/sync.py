"""Spreadsheet <-> database sync.

The database is the source of truth; the workbook is an editor on top of it.

* ``import_companies``: the user's company sheet (.xlsx or .csv) -> companies table.
* ``export_workbook``: DB -> workbook with Jobs / Applications / Companies tabs.
* ``import_decisions``: the user's edits in that workbook -> DB.

The CLI must call ``import_decisions`` BEFORE ``export_workbook``; export rewrites
the file, so any edit not imported first would be lost.

Everything read from a sheet is untrusted text: it only reaches the DB through
parameterized Database methods, values are stripped of our formula-escape
apostrophe with ``unescape_cell``, and URLs are limited to http/https.
"""

from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass, field, fields, replace
from datetime import date, timedelta
from pathlib import Path
from typing import Any

from ..db import Database
from ..models import (
    AppStatus,
    Application,
    AtsType,
    Company,
    JobState,
    LinkStatus,
    Stage,
    Tier,
)
from ..textutil import slugify
from . import csvio, xlsx
from .safety import unescape_cell
from .xlsx import Cell, Link

log = logging.getLogger(__name__)

# Fields the user owns in the company sheet; discovery owns the rest.
SHEET_FIELDS = (
    "name", "careers_url", "priority", "industry", "size", "hq",
    "remote_policy", "why_interested", "source", "notes", "active",
)

# Normalized header (lowercase, letters+digits only) -> canonical field name.
_ALIASES: dict[str, str] = {}
for _canon, _names in {
    "name": ["name", "company", "company name", "organization", "organisation", "employer"],
    "careers_url": [
        "official careers page", "careers url", "careers_url", "careers", "link", "url", "website", "job link",
        "careers page", "jobs page", "careers link", "jobs url",
    ],
    "priority": ["priority"],
    "industry": ["industry", "primary industry"],
    "size": ["size", "company profile"],
    "hq": ["hq", "location", "headquarters", "canada hubs likely markets", "hubs"],
    "remote_policy": ["remote", "remote policy"],
    "why_interested": ["why interested", "why", "interest", "notes on fit", "why it may fit"],
    "source": ["source"],
    "notes": ["notes"],
    "link_notes": ["link notes"],  # read for the 'needs browser fetcher' hint only; not stored
    "decision": ["decision"],
    "active": ["active"],
    # extra columns of the employer-target sheet; they are folded into `notes` on import
    "role_keywords": ["role keywords", "relevant role keywords"],
    "ats_hint": ["ats provider", "ats"],
}.items():
    for _n in _names:
        _ALIASES[re.sub(r"[^a-z0-9]", "", _n.lower())] = _canon


def _norm_header(h: str) -> str:
    return re.sub(r"[^a-z0-9]", "", h.lower())


# --------------------------------------------------------------------- company import


@dataclass
class ImportReport:
    added: int = 0
    updated: int = 0
    skipped: list[str] = field(default_factory=list)
    kept_inactive: list[str] = field(default_factory=list)  # inactive in the DB; the sheet did not clearly ask to reactivate
    manual_only: list[str] = field(default_factory=list)  # listed in manual_only.csv: held inactive
    browser_hint: list[str] = field(default_factory=list)  # sheet says 'needs browser fetcher': fetch_mode browser


def read_company_rows(path: str | Path) -> list[dict[str, str]]:
    """Read a company sheet into dicts keyed by canonical field name.

    Only columns present in the sheet appear as keys, so ``import_companies`` can
    leave other fields untouched. Fully empty rows are skipped.
    """
    path = Path(path)
    suffix = path.suffix.lower()
    if suffix == ".csv":
        return _rows_from_csv(path)
    if suffix in (".xlsx", ".xlsm"):
        return _rows_from_xlsx(path)
    raise ValueError(f"unsupported company sheet type {suffix!r} (use .xlsx or .csv)")


def _rows_from_csv(path: Path) -> list[dict[str, str]]:
    out: list[dict[str, str]] = []
    for raw in csvio.read_csv_dicts(path):
        row: dict[str, str] = {}
        for header, value in raw.items():
            canon = _ALIASES.get(_norm_header(header))
            if canon and (canon not in row or not row[canon]):
                row[canon] = unescape_cell(value).strip()
        if any(row.values()):
            out.append(_finalize_url(_compose_notes(row)))
    return out


def _rows_from_xlsx(path: Path) -> list[dict[str, str]]:
    sheets = xlsx.read_xlsx(path)
    if not sheets:
        return []
    sheet = sheets.get("Companies")
    if sheet is None:
        sheet = next((rows for n, rows in sheets.items() if n.lower() == "companies"), None)
    if sheet is None:
        sheet = next(iter(sheets.values()))
    if not sheet:
        return []

    columns: dict[int, str] = {}  # column index -> canonical name (first column wins)
    taken: set[str] = set()
    for i, cell in enumerate(sheet[0]):
        canon = _ALIASES.get(_norm_header(cell.value))
        if canon and canon not in taken:
            columns[i] = canon
            taken.add(canon)

    out: list[dict[str, str]] = []
    saw_embedded = False
    for cells in sheet[1:]:
        if not any(c.value.strip() or c.hyperlink for c in cells):
            continue
        row = {canon: "" for canon in columns.values()}
        for i, canon in columns.items():
            if i < len(cells):
                row[canon] = unescape_cell(cells[i].value).strip()
        url_idx = next((i for i, c in columns.items() if c == "careers_url"), None)
        url_cell = cells[url_idx] if url_idx is not None and url_idx < len(cells) else None
        # A hyperlink on the URL cell is the real target (the text may just say
        # "Careers"); otherwise fall back to a link on the name cell, then any cell.
        link = _http_link(url_cell.hyperlink) if url_cell else ""
        if not link and not row.get("careers_url"):
            name_idx = next((i for i, c in columns.items() if c == "name"), None)
            candidates = [cells[name_idx]] if name_idx is not None and name_idx < len(cells) else []
            link = next(
                (h for h in (_http_link(c.hyperlink) for c in candidates + list(cells)) if h), ""
            )
        if link:
            row["careers_url"] = link
            saw_embedded = True
        out.append(_finalize_url(_compose_notes(row)))
    if saw_embedded:
        for row in out:
            row.setdefault("careers_url", "")
    return out


def _http_link(url: str) -> str:
    return url if url.lower().startswith(("http://", "https://")) else ""


def _compose_notes(row: dict[str, str]) -> dict[str, str]:
    """Fold the sheet's role keywords and ATS hint into `notes` (they have no column of their own)."""
    keywords = row.pop("role_keywords", "").strip()
    hint = row.pop("ats_hint", "").strip()
    if keywords or hint:
        parts = [row.get("notes", "").strip()]
        if keywords:
            parts.append(f"Roles: {keywords}")
        if hint and hint.lower() not in ("unknown", "custom", "not found"):
            parts.append(f"ATS per sheet: {hint}")
        row["notes"] = " | ".join(p for p in parts if p)
    return row


def _finalize_url(row: dict[str, str]) -> dict[str, str]:
    """Accept only http(s); add https:// to bare domains like 'stripe.com/jobs'."""
    url = row.get("careers_url", "").strip()
    if url:
        if "://" not in url and re.match(r"^[\w-]+(\.[\w-]+)+(/\S*)?$", url):
            url = "https://" + url
        if not url.lower().startswith(("http://", "https://")):
            log.warning("ignoring non-http careers URL for %r", row.get("name", ""))
            url = ""
        row["careers_url"] = url
    return row


def _parse_active(value: str) -> bool:
    v = value.strip().lower()
    if v in ("", "yes", "y", "true", "1"):
        return True
    if v in ("no", "n", "false", "0"):
        return False
    log.warning("unrecognized active value %r, treating as active", value)
    return True


_EXPLICIT_YES = ("yes", "y", "true", "1")


def import_companies(db: Database, path: str | Path, *, manual_ids: set[str] | frozenset[str] = frozenset()) -> ImportReport:
    """Load a company sheet into the DB.

    Sheet-owned fields overwrite (only for columns the sheet actually has).
    Discovered fields (resolved_url, ats_type, ats_config, link_status,
    last_checked) are kept unless the careers_url changed, which resets them so the
    next validation run starts clean. ``updated`` counts every existing company
    that appeared in the sheet, changed or not.

    Guards: a company in ``manual_ids`` (data/manual_only.csv) is stored or kept INACTIVE whatever the sheet says; a
    company that is inactive in the DB is reactivated only when the sheet's Active column says yes explicitly (an empty
    cell does not count) AND it has a careers URL.
    """
    report = ImportReport()
    seen: dict[str, str] = {}
    for position, row in enumerate(read_company_rows(path), start=1):
        name = row.get("name", "").strip()
        if not name:
            report.skipped.append(f"row {position}: no company name")
            continue
        company_id = slugify(name)
        if company_id in seen:
            report.skipped.append(f"duplicate: {name!r} (same id as {seen[company_id]!r}, kept first)")
            continue
        seen[company_id] = name

        values: dict[str, Any] = {k: row[k] for k in SHEET_FIELDS if k in row and k != "active"}
        if "active" in row:
            values["active"] = _parse_active(row["active"])
        values["name"] = name

        hinted = ("needs browser fetcher" in row.get("link_notes", "").lower()
                  or row.get("decision", "").strip().lower() == "keep_browser")
        if hinted:
            report.browser_hint.append(name)
        existing = db.get_company(company_id)
        if company_id in manual_ids:
            values["active"] = False
            report.manual_only.append(name)
        if existing is None:
            fresh = Company(company_id=company_id, **values)
            db.upsert_company(_with_browser_hint(fresh) if hinted else fresh)
            report.added += 1
            continue
        if not existing.active and values.get("active"):
            explicit = row.get("active", "").strip().lower() in _EXPLICIT_YES
            if not (explicit and (values.get("careers_url") or existing.careers_url).strip()):
                values["active"] = False  # an old sheet must not bring back a company that was turned off
                report.kept_inactive.append(name)
        merged = replace(existing, **values)
        if "careers_url" in values and values["careers_url"] != existing.careers_url:
            merged = replace(
                merged,
                resolved_url="",
                ats_type=AtsType.UNKNOWN,
                ats_config={},
                link_status=LinkStatus.UNCHECKED,
                last_checked="",
            )
        db.upsert_company(_with_browser_hint(merged) if hinted else merged)
        report.updated += 1
    return report


def _with_browser_hint(c: Company) -> Company:
    """The sheet says this site needs the browser fetcher: remember it so no plain-HTTP attempt is made first."""
    cfg = {**c.ats_config, "fetch_mode": "browser", "learned_at": c.ats_config.get("learned_at") or date.today().isoformat()}
    return replace(c, ats_config=cfg, link_status=LinkStatus.BOT_BLOCKED)


# ------------------------------------------------------------------------- export

JOB_COLUMNS = [
    "job_id", "decision", "tier", "match_pct", "company", "title", "location", "remote",
    "posted_at", "first_seen", "stage", "url", "top_gaps", "summary", "packet_path", "user_notes",
]
_TIER_ORDER = {Tier.FIT: 0, Tier.STRETCH: 1, Tier.SKIP: 2}


def _score_details(state: JobState) -> tuple[str, str]:
    """(top_gaps, summary) parsed from score_json; empty strings when absent/invalid."""
    if not state.score_json:
        return "", ""
    try:
        assessment = json.loads(state.score_json).get("assessment", {})
        gaps = [
            str(r.get("requirement", "")).strip()
            for r in assessment.get("requirements", [])
            if isinstance(r, dict) and r.get("status") == "gap"
        ]
        return "; ".join([g for g in gaps if g][:3]), str(assessment.get("summary", ""))
    except (ValueError, AttributeError, TypeError):
        log.warning("could not parse score_json for %s", state.job.job_id)
        return "", ""


def _jobs_sheet(db: Database, include_filtered: bool) -> list[list[Any]]:
    names = {c.company_id: c.name for c in db.list_companies(active_only=False)}
    states = [
        s for s in db.list_jobs(open_only=True)
        if include_filtered or s.stage not in (Stage.FILTERED_OUT, Stage.PROVISIONAL)
    ]
    states.sort(key=lambda s: (
        _TIER_ORDER.get(s.tier, 3) if s.tier else 3,
        -(s.match_pct if s.match_pct is not None else -1.0),
        names.get(s.job.company_id, s.job.company_id).lower(),
        s.job.title.lower(),
    ))
    rows: list[list[Any]] = [list(JOB_COLUMNS)]
    for s in states:
        j = s.job
        gaps, summary = _score_details(s)
        rows.append([
            j.job_id,
            "",  # decision: the user fills this in
            s.tier.value if s.tier else "",
            round(s.match_pct * 100) if s.match_pct is not None else None,
            names.get(j.company_id, j.company_id),
            j.title,
            j.location,
            j.remote.value,
            j.posted_at[:10],
            s.first_seen[:10],
            s.stage.value,
            Link("open", j.url) if j.url else "",
            gaps,
            summary,
            s.packet_path,
            s.user_notes,
        ])
    return rows


def _applications_sheet(db: Database) -> list[list[Any]]:
    cols = [f.name for f in fields(Application)]
    rows: list[list[Any]] = [cols]
    for a in db.list_applications():
        row: list[Any] = []
        for name in cols:
            v = getattr(a, name)
            if name == "status":
                v = v.value
            elif name == "url":
                v = Link(v, v) if v else ""
            row.append(v)
        rows.append(row)
    return rows


def _companies_sheet(db: Database) -> list[list[Any]]:
    cols = [f.name for f in fields(Company)]
    rows: list[list[Any]] = [cols]
    for c in db.list_companies(active_only=False):
        row: list[Any] = []
        for name in cols:
            v = getattr(c, name)
            if name in ("ats_type", "link_status"):
                v = v.value
            elif name == "ats_config":
                v = json.dumps(v, sort_keys=True, separators=(",", ":")) if v else ""
            elif name == "active":
                v = "yes" if v else "no"
            elif name in ("careers_url", "resolved_url"):
                v = Link(v, v) if v else ""
            row.append(v)
        rows.append(row)
    return rows


def _orphan_decision_rows(db: Database, path: Path) -> list[list[Any]]:
    """Rows of the existing workbook that carry a user decision/notes for a job the DB no
    longer stores. Rewriting the file must not silently destroy those; rows without a
    decision are dropped (the job is gone, nothing of the user's is lost)."""
    if not path.exists():
        return []
    try:
        jobs = _find_sheet(xlsx.read_xlsx(path), "Jobs")
    except (xlsx.XlsxError, OSError):
        return []
    if not jobs:
        return []
    header = [_norm_header(c.value) for c in jobs[0]]
    index = {h: i for i, h in enumerate(header) if h}
    id_col = index.get("jobid")
    if id_col is None:
        return []
    keep: list[list[Any]] = []
    seen: set[str] = set()
    for cells in jobs[1:]:
        def cell(name: str) -> Cell | None:
            i = index.get(name)
            return cells[i] if i is not None and i < len(cells) else None

        jid_cell = cell("jobid")
        jid = unescape_cell(jid_cell.value).strip() if jid_cell else ""
        if not jid or jid in seen or db.get_job(jid) is not None:
            continue
        if not any((c := cell(n)) and c.value.strip() for n in ("decision", "usernotes")):
            continue
        seen.add(jid)
        row: list[Any] = []
        for col in JOB_COLUMNS:
            c = cell(_norm_header(col))
            if c is None or not c.value and not c.hyperlink:
                row.append("")
            elif c.hyperlink:
                row.append(Link(unescape_cell(c.value), c.hyperlink))
            else:
                row.append(unescape_cell(c.value))
        keep.append(row)
    return keep


def export_workbook(db: Database, path: str | Path, *, include_filtered: bool = False) -> None:
    """Write the Jobs / Applications / Companies workbook (see module docstring).

    Rows for jobs no longer stored are dropped unless they carry a user decision or notes.
    """
    jobs_rows = _jobs_sheet(db, include_filtered)
    jobs_rows.extend(_orphan_decision_rows(db, Path(path)))
    xlsx.write_xlsx(path, {
        "Jobs": jobs_rows,
        "Applications": _applications_sheet(db),
        "Companies": _companies_sheet(db),
    })


# ------------------------------------------------------------------ decision import


@dataclass
class DecisionReport:
    shortlisted: int = 0
    skipped: int = 0
    applied: int = 0
    notes_updated: int = 0
    apps_updated: int = 0
    unknown: list[str] = field(default_factory=list)  # lines worth showing to the user
    stale_ids: list[str] = field(default_factory=list)  # de-duplicated ids of jobs no longer stored (verbose)
    stale_with_decision: list[str] = field(default_factory=list)  # subset carrying a decision/notes


_DECISIONS = {
    "shortlist": Stage.SHORTLISTED, "s": Stage.SHORTLISTED,
    "skip": Stage.SKIPPED, "x": Stage.SKIPPED,
    "applied": Stage.APPLIED, "a": Stage.APPLIED,
}


def _sheet_dicts(rows: list[list[Cell]]) -> list[dict[str, str]]:
    """Rows as {normalized header: unescaped value}; skips rows with no cells."""
    if not rows:
        return []
    header = [_norm_header(c.value) for c in rows[0]]
    out = []
    for cells in rows[1:]:
        d = {h: unescape_cell(cells[i].value) if i < len(cells) else ""
             for i, h in enumerate(header) if h}
        if any(v.strip() for v in d.values()):
            out.append(d)
    return out


def _find_sheet(sheets: dict[str, list[list[Cell]]], name: str) -> list[list[Cell]] | None:
    return next((rows for n, rows in sheets.items() if n.strip().lower() == name.lower()), None)


def import_decisions(db: Database, path: str | Path, criteria=None) -> DecisionReport:
    """Apply the user's edits from the workbook (decisions, notes, tracker fields)."""
    report = DecisionReport()
    path = Path(path)
    if not path.exists():
        return report
    sheets = xlsx.read_xlsx(path)
    jobs = _find_sheet(sheets, "Jobs")
    if jobs:
        _apply_job_rows(db, _sheet_dicts(jobs), report, criteria)
        _summarize_stale(report)
    apps = _find_sheet(sheets, "Applications")
    if apps:
        _apply_application_rows(db, _sheet_dicts(apps), report)
    return report


def _summarize_stale(report: DecisionReport) -> None:
    """One summary line for rows whose job is gone, plus one line if any carry a decision."""
    if report.stale_ids:
        report.unknown.append(
            f"{len(report.stale_ids)} workbook rows refer to jobs no longer stored; ignored"
        )
    if report.stale_with_decision:
        report.unknown.append(
            f"{len(report.stale_with_decision)} of those carry a decision or notes that could not "
            "be applied; the rows are kept in the workbook"
        )


def _apply_job_rows(db: Database, rows: list[dict[str, str]], report: DecisionReport, criteria=None) -> None:
    today = date.today()
    stale: set[str] = set()
    for row in rows:
        job_id = row.get("jobid", "").strip()
        if not job_id:
            continue
        state = db.get_job(job_id)
        if state is None:
            if job_id not in stale:
                stale.add(job_id)
                report.stale_ids.append(job_id)
            if (row.get("decision", "").strip() or row.get("usernotes", "").strip()) \
                    and job_id not in report.stale_with_decision:
                report.stale_with_decision.append(job_id)
            continue

        decision = row.get("decision", "").strip().lower()
        if decision:
            stage = _DECISIONS.get(decision)
            if stage is None:
                report.unknown.append(f"job {job_id}: unrecognized decision {decision!r}")
            else:
                _apply_decision(db, state, stage, today, report, criteria)

        if "usernotes" in row:
            new_notes = row["usernotes"].strip()
            if new_notes != state.user_notes.strip():
                db.set_user_notes(job_id, new_notes)
                report.notes_updated += 1


def _apply_decision(
    db: Database, state: JobState, stage: Stage, today: date, report: DecisionReport, criteria=None
) -> None:
    job = state.job
    changed = state.stage != stage
    if stage == Stage.SHORTLISTED and changed and criteria is not None:
        from ..pipeline.filter import rule_block

        if block := rule_block(job, criteria, rescued=job.job_id in db.rescued_ids()):  # a sheet decision cannot bring back a rule-excluded job
            report.unknown.append(f"job {job.job_id}: not shortlisted, {block} (`./run shortlist --force <ref>` overrides)")
            return
    if changed:
        db.set_stage(job.job_id, stage)
    if stage == Stage.SHORTLISTED and changed:
        report.shortlisted += 1
    elif stage == Stage.SKIPPED and changed:
        report.skipped += 1
    elif stage == Stage.APPLIED:
        if db.get_application(job.job_id) is None:
            company = db.get_company(job.company_id)
            db.upsert_application(Application(
                application_id=job.job_id,
                job_id=job.job_id,
                company=company.name if company else job.company_id,
                role=job.title,
                url=job.url,
                date_applied=today.isoformat(),
                packet_path=state.packet_path,
                status=AppStatus.APPLIED,
                next_action="Follow up",
                next_action_date=(today + timedelta(days=7)).isoformat(),
            ))
            report.applied += 1
        elif changed:
            report.applied += 1


_APP_EDITABLE = {
    "referral": "referral", "contact": "contact", "nextaction": "next_action",
    "nextactiondate": "next_action_date", "notes": "notes",
}


def _apply_application_rows(db: Database, rows: list[dict[str, str]], report: DecisionReport) -> None:
    for row in rows:
        app_id = row.get("applicationid", "").strip()
        if not app_id:
            continue
        app = db.get_application(app_id)
        if app is None:
            report.unknown.append(f"application {app_id}: not in database")
            continue
        changes: dict[str, Any] = {}
        status_text = row.get("status", "").strip().lower()
        if status_text:
            try:
                status = AppStatus(status_text)
            except ValueError:
                report.unknown.append(f"application {app_id}: invalid status {status_text!r}")
            else:
                if status != app.status:
                    changes["status"] = status
        for header, attr in _APP_EDITABLE.items():
            if header in row:
                value = row[header].strip()
                if value != getattr(app, attr).strip():
                    changes[attr] = value
        if changes:
            db.upsert_application(replace(app, **changes))
            report.apps_updated += 1
