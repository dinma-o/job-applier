"""`./run autoapply`: packet -> critique/improve -> named resume -> browser fill -> approval.

Everything is automatic until the submit step. Submission happens only after you
type the word ``submit`` for that specific application.
"""

from __future__ import annotations

import dataclasses
import json
import logging
import re
from datetime import datetime, timedelta, timezone
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

from .config import Settings
from .db import Database
from .llm.base import JsonLLM
from .models import AppStatus, Criteria, JobState, Profile, Stage, Tier
from .packet import latex
from .packet.critique import RoundResult, critique_packet, improve_packet
from .packet.export import (COVER_NAME, resume_basename, export_resume, job_folder, named_pdf, write_application_json,
                            write_cover)
from .packet.generator import generate_packet
from .tracker import mark_applied, shortlist

log = logging.getLogger(__name__)


@dataclass
class Prepared:
    folder: Path
    pdf: str  # path of the PDF to upload ("" if no engine)
    exported: dict[str, Path] = field(default_factory=dict)
    rounds: list[RoundResult] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)


def normalize_title(title: str) -> str:
    """Lowercase, punctuation-free, single-spaced: 'Sr. Engineer (Remote)' == 'sr engineer remote'."""
    return " ".join(re.sub(r"[^a-z0-9]+", " ", (title or "").lower()).split())


def _iso(dt: datetime) -> str:
    return dt.replace(microsecond=0).isoformat()


class LimitGuard:
    """Decides whether one more application to an employer would break its published limit.

    Counts submitted queue rows in the window plus ready_to_review rows (pending), plus whatever this
    selection has already taken. ``check`` returns a skip reason, or "" when the job may go ahead."""

    def __init__(self, db: Database, settings: Settings, now: datetime | None = None):
        self.db, self.auto = db, settings.auto
        self.now = now or datetime.now(timezone.utc)
        self.taken: dict[str, int] = {}  # company_id -> jobs taken this selection
        self.taken_titles: dict[str, set[str]] = {}

    def usage(self, company_id: str):
        """(limit, rows counted in the window, submitted, pending) or None when the employer has no limit."""
        lim = self.auto.limit_for(company_id)
        if lim is None:
            return None
        since = _iso(self.now - timedelta(days=max(lim.days, lim.same_role_days)))
        rows = self.db.employer_queue_rows(company_id, since)
        cut = _iso(self.now - timedelta(days=lim.days))
        counted = [r for r in rows if r["status"] == "ready_to_review" or r["updated_at"] >= cut]
        pending = sum(r["status"] == "ready_to_review" for r in counted)
        return lim, rows, len(counted) - pending, pending

    def check(self, company_id: str, title: str) -> str:
        u = self.usage(company_id)
        if u is None:
            return ""
        lim, rows, submitted, pending = u
        if lim.same_role_days:
            cut = _iso(self.now - timedelta(days=lim.same_role_days))
            norm = normalize_title(title)
            if norm in self.taken_titles.get(company_id, set()) or any(
                    normalize_title(r["title"]) == norm and (r["status"] == "ready_to_review" or r["updated_at"] >= cut)
                    for r in rows):
                return f"{company_id}: already applied to this role within {lim.same_role_days} days"
        used = submitted + pending + self.taken.get(company_id, 0)
        if used >= lim.max:
            extra = f" ({pending} pending review)" if pending else ""
            return f"{company_id}: {used} of {lim.max} used in {lim.days} days{extra}"
        return ""

    def take(self, company_id: str, title: str) -> None:
        if self.auto.limit_for(company_id) is not None:
            self.taken[company_id] = self.taken.get(company_id, 0) + 1
            self.taken_titles.setdefault(company_id, set()).add(normalize_title(title))


def filter_explicit(db: Database, settings: Settings, states: list[JobState], *,
                    now: datetime | None = None) -> tuple[list[JobState], list[str]]:
    """Drop explicitly named jobs that would break an employer limit. Returns (kept, skip reasons)."""
    guard, kept, skips = LimitGuard(db, settings, now), [], []
    for st in states:
        why = guard.check(st.job.company_id, st.job.title)
        if why:
            skips.append(f"{st.job.title}: {why}")
        else:
            guard.take(st.job.company_id, st.job.title)
            kept.append(st)
    return kept, skips


def select_jobs(db: Database, settings: Settings, *, min_match: float, limit: int, max_years: int = 0,
                ignore_limits: bool = False, skipped: list[str] | None = None,
                now: datetime | None = None) -> list[JobState]:
    """Open jobs worth applying to that you have not applied to: FIT at or above ``min_match``, and (unless
    turned off) STRETCH at or above the stretch minimum. FIT comes first, best match first. There is no cap
    per employer except a published limit (see ``[auto.employer_limits]``): an employer at its limit is
    skipped (reason appended to ``skipped``), and because jobs are taken best match first, a capped employer
    gets its top N, not N arbitrary ones. ``max_years`` drops postings that require more years of
    experience than that (0 = off)."""
    from .pipeline.filter import required_years

    auto = settings.auto
    out = []
    for s in db.list_jobs(stages=[Stage.SCORED, Stage.SHORTLISTED]):
        if not s.job.description_text.strip():
            continue  # never apply on a score made without the posting text
        if db.get_application(s.job.job_id):
            continue
        pct = s.match_pct or 0
        if s.tier == Tier.FIT:
            if pct < min_match:
                continue
        elif s.tier == Tier.STRETCH and auto.include_stretch:
            if pct < auto.stretch_min_match_pct:
                continue
        else:
            continue
        if max_years and required_years(s.job.description_text) > max_years:
            continue  # a reach is fine; a posting that wants 8 years is not
        out.append(s)
    out.sort(key=lambda s: (s.tier != Tier.FIT, -(s.match_pct or 0)))
    if ignore_limits:
        return out[:limit]
    guard, picked, seen = LimitGuard(db, settings, now), [], set()
    for s in out:
        if len(picked) >= limit:
            break
        why = guard.check(s.job.company_id, s.job.title)
        if why:
            if skipped is not None and why not in seen:
                seen.add(why)
                skipped.append(why)
            continue
        guard.take(s.job.company_id, s.job.title)
        picked.append(s)
    return picked


def limits_report(db: Database, settings: Settings, now: datetime | None = None) -> list[dict]:
    """One row per employer with a limit: used, pending, max, window, and when the oldest counted
    submission ages out ('' when only pending rows count)."""
    guard = LimitGuard(db, settings, now)
    ids = set(settings.auto.employer_limits)
    if settings.auto.default_employer_limit > 0:
        ids |= set(db.employer_ids_with_queue_use())
    rows = []
    for cid in sorted(ids):
        lim, qrows, submitted, pending = guard.usage(cid)
        cut = _iso(guard.now - timedelta(days=lim.days))
        subs = [r["updated_at"] for r in qrows if r["status"] == "submitted" and r["updated_at"] >= cut]
        ages = ""
        if subs:
            ages = _iso(datetime.fromisoformat(min(subs)) + timedelta(days=lim.days))[:10]
        rows.append({"company_id": cid, "submitted": submitted, "pending": pending, "max": lim.max,
                     "days": lim.days, "same_role_days": lim.same_role_days, "oldest_ages_out": ages})
    return rows


def application_url(job, company) -> str:
    """Where the form lives: the per-posting page, not a shared list URL. Greenhouse goes straight to the
    hosted board (job-boards.greenhouse.io); HiBob / UKG / Collage list URLs and a bare /apply are rewritten
    by the enrichment helper (fetchers.browser.posting_url) so the two stay in step."""
    if job.source == "greenhouse" and company is not None:
        token = str((company.ats_config or {}).get("token", "")).strip()
        if token.replace("-", "").replace("_", "").isalnum() and job.source_job_id.isdigit():
            return f"https://job-boards.greenhouse.io/{token}/jobs/{job.source_job_id}"
    url = job.apply_url or job.url
    if not url:
        return url
    m = re.match(r"^(https?://)(?:boards|job-boards)\.greenhouse\.io(/[^/?#]+/jobs/\d+)(?:[/?#].*)?$", url)
    if m:
        return f"https://job-boards.greenhouse.io{m.group(2)}"
    from .fetchers.browser import posting_url
    try:
        rewritten = posting_url(dataclasses.replace(job, url=url), company)
    except Exception:  # noqa: BLE001 - a list URL or unknown shape: keep what the job has
        rewritten = url
    return rewritten


def prepare(
    db: Database, llm: JsonLLM, state: JobState, profile: Profile, criteria: Criteria,
    settings: Settings, *, critique: bool = True, log_fn: Callable[[str], None] = print,
) -> Prepared:
    job_id = state.job.job_id
    if state.stage != Stage.SHORTLISTED:
        shortlist(db, job_id)  # the model rated it FIT; automation shortlists it
    company = db.get_company(state.job.company_id)
    name = company.name if company else state.job.company_id

    def gen(feedback: str) -> Path:
        return generate_packet(db, llm, job_id, profile, criteria, settings, force=True, feedback=feedback)

    if critique:
        path, rounds = improve_packet(
            generate=gen,
            critique=lambda p: critique_packet(llm, p.parent, state.job, company,
                                               max_input_chars=settings.llm.max_input_chars),
            max_rounds=settings.auto.critique_rounds, min_score=settings.auto.critique_min_score,
        )
        for r in rounds:
            log_fn(f"  critique round {r.round}: {r.score}/10" + (f" - {r.problems[0]}" if r.problems else ""))
    else:
        path, rounds = gen(""), []

    folder = path.parent
    notes: list[str] = []
    pdf = ""
    if settings.resume.latex and (folder / latex.TEX_NAME).is_file():
        result = latex.fit_to_page(settings, folder, profile)
        if result.ok:
            pdf = str(folder / latex.PDF_NAME)
            notes.extend(result.warnings)
        else:
            notes.append(f"LaTeX not built: {result.message}")
    exported = export_resume(settings, folder, profile, name, state.job)
    if "pdf" in exported:
        pdf = str(exported["pdf"])
    cover = _cover_text(folder)
    if cover:
        exported["cover"] = write_cover(settings, state.job, name, cover)
    sync_status(db, settings, state, name)
    return Prepared(folder, pdf, exported, rounds, notes)


def sync_status(db: Database, settings: Settings, state: JobState, company_name: str = "") -> Path:
    """(Re)write the job folder's application.json from the queue row and application record.
    Call after any queue status change. Never marks applied=True from the queue alone."""
    job = state.job
    if not company_name:
        company = db.get_company(job.company_id)
        company_name = company.name if company else job.company_id
    q = db.get_queue(job.job_id)
    app = db.get_application(job.job_id)
    return write_application_json(
        settings, job, company_name, queue_status=(q["status"] if q else ""),
        queue_reason=(q["reason"] if q else ""), queue_detail=(q["detail"] if q else ""),
        applied=bool(app and app.status not in (AppStatus.DRAFT, AppStatus.WITHDRAWN)))


def load_prepared(db: Database, state: JobState, settings: Settings, profile: Profile | None = None) -> Prepared | None:
    """Rebuild a ``Prepared`` from what is already on disk, with no LLM call and no file written.

    Returns None unless the packet folder exists and holds the resume PDF, so review only
    reuses work that is complete and never overwrites a resume you may have edited."""
    fresh = db.get_job(state.job.job_id) or state
    if not fresh.packet_path:
        return None
    folder = Path(fresh.packet_path).parent
    if not (folder / latex.PDF_NAME).is_file():
        return None
    pdf = str(folder / latex.PDF_NAME)
    exported: dict[str, Path] = {}
    if profile is not None:
        company = db.get_company(state.job.company_id)
        name = company.name if company else state.job.company_id
        out = job_folder(settings, state.job, name)
        flat = settings.path(settings.auto.resume_dir)  # old layout: files directly in resume_dir
        base = resume_basename(profile, name, state.job)
        for key, f, old in (("pdf", named_pdf(settings, state.job, profile, name), flat / f"{base}.pdf"),
                            ("tex", out / "resume.tex", flat / f"{base}.tex"),
                            ("cover", out / COVER_NAME, flat / f"{base}_cover-note.txt")):
            for cand in (f, old):
                if cand.is_file():
                    exported[key] = cand
                    break
        if "pdf" in exported:
            pdf = str(exported["pdf"])
    return Prepared(folder, pdf, exported)


def _cover_text(folder: Path) -> str:
    try:
        return ((json.loads((folder / "packet.json").read_text(encoding="utf-8")).get("cover") or {})
                .get("cover_note", ""))
    except (OSError, ValueError):
        return ""


def record_applied(db: Database, state: JobState, prepared: Prepared, note: str) -> None:
    version = prepared.pdf and f"{prepared.pdf}"
    mark_applied(db, state.job.job_id, resume_version=version or "", notes=note)
