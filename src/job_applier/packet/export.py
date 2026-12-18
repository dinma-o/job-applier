"""One folder per job under resume_dir, so everything for an application lives together.

    resume/<company>/<role> (<ref>)/
        <Name>_<Company>_<Role>.pdf   recruiter-facing file name (recruiters see it)
        resume.tex, cover-note.txt, posting.txt, match.md, fill-plan.md, application.json

``job_folder`` is the ONLY place that decides this path. The trailing ``(<ref>)`` is the
same 8-char ref the CLI prints, so two jobs with the same title never share a folder and a
folder can always be found again from the job alone, even if the company name changes.
Nothing here deletes a file; overwritten text files keep a ``.prev`` copy.
"""

from __future__ import annotations

import hashlib
import json
import re
import shutil
import unicodedata
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable

from ..config import Settings
from ..models import Job, Profile, ReqStatus, ScoreResult
from ..textutil import slugify
from . import latex

REF_LEN = 8  # must match cli.REF_LEN
COVER_NAME = "cover-note.txt"
POSTING_NAME = "posting.txt"
MATCH_NAME = "match.md"
FILL_PLAN_NAME = "fill-plan.md"
APPLICATION_NAME = "application.json"
_FORBIDDEN = re.compile(r'[<>:"/\\|?*\x00-\x1f\x7f]')


def job_ref(job_id: str) -> str:
    """Short, stable handle for long job IDs (same value the CLI shows)."""
    return hashlib.sha1(job_id.encode()).hexdigest()[:REF_LEN]


def safe_name(value: str, max_len: int = 60, fallback: str = "unnamed") -> str:
    """A single path component: no slashes or control chars, no leading dots/spaces, length capped.
    Unicode letters are kept (NFKC-normalised); Windows-reserved characters become spaces."""
    v = unicodedata.normalize("NFKC", value or "")
    v = _FORBIDDEN.sub(" ", v)
    v = "".join(c for c in v if unicodedata.category(c) not in ("Cc", "Cf", "Zl", "Zp"))
    v = re.sub(r"\s+", " ", v).strip().lstrip(". ")
    v = v[:max_len].rstrip(". ")
    return v or fallback


def _part(value: str, max_len: int) -> str:
    return "-".join(w.capitalize() for w in slugify(value, max_len).split("-") if w)


def resume_basename(profile: Profile, company_name: str, job: Job) -> str:
    """e.g. Alex-Rivera_Adobe_Machine-Learning-Engineer"""
    return "_".join(p for p in (
        _part(profile.name, 40), _part(company_name, 30), _part(re.sub(r"\(.*?\)", "", job.title), 50)
    ) if p)


def _folder_in(resume_dir: Path, job: Job, company_name: str = "") -> Path:
    suffix = f" ({job_ref(job.job_id)})"
    # An existing folder for this ref wins, so lookups survive a renamed company or retitled role.
    if resume_dir.is_dir():
        for cdir in sorted(resume_dir.iterdir()):
            if cdir.is_dir() and not cdir.is_symlink():
                for d in sorted(cdir.iterdir()):
                    if d.is_dir() and not d.is_symlink() and d.name.endswith(suffix):
                        return d
    company = safe_name(company_name or job.company_id, 60, "unknown-company")
    role = safe_name(job.title, 80, "role")
    target = resume_dir / company / f"{role}{suffix}"
    if not target.resolve().is_relative_to(resume_dir.resolve()):  # defence in depth
        raise ValueError(f"job folder escapes {resume_dir}")
    return target


def job_folder(settings: Settings, job: Job, company_name: str = "") -> Path:
    """The per-job folder ``resume/<company>/<role> (<ref>)``. Pure lookup: creates nothing.
    Pass ``company_name`` for a human-friendly company directory (falls back to ``job.company_id``);
    an already-existing folder for the same ref is always returned as is."""
    return _folder_in(settings.path(settings.auto.resume_dir), job, company_name)


def named_pdf(settings: Settings, job: Job, profile: Profile, company_name: str = "") -> Path:
    """Where the recruiter-facing PDF lives (or will live)."""
    return job_folder(settings, job, company_name) / f"{resume_basename(profile, company_name or job.company_id, job)}.pdf"


# ------------------------------------------------------------------------- writing


def write_text(path: Path, text: str, *, keep_prev: bool = True) -> Path:
    """Write ``text``; when it replaces different content, keep the old file as ``<stem>.prev<suffix>``."""
    path.parent.mkdir(parents=True, exist_ok=True)
    if keep_prev and path.is_file():
        try:
            if path.read_text(encoding="utf-8") != text:
                shutil.copyfile(path, path.with_name(f"{path.stem}.prev{path.suffix}"))
        except (OSError, UnicodeDecodeError):
            pass
    path.write_text(text, encoding="utf-8")
    return path


def _copy(src: Path, dst: Path, keep_prev: bool) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    if keep_prev and dst.is_file() and dst.read_bytes() != src.read_bytes():
        shutil.copyfile(dst, dst.with_name(f"{dst.stem}.prev{dst.suffix}"))
    shutil.copyfile(src, dst)


def export_resume(settings: Settings, folder: Path, profile: Profile, company_name: str, job: Job) -> dict[str, Path]:
    """Copy the built PDF (under its recruiter-facing name) and resume.tex into the job folder."""
    out = job_folder(settings, job, company_name)
    base = resume_basename(profile, company_name, job)
    written: dict[str, Path] = {}
    for key, src_name, dst_name, prev in (
        ("pdf", latex.PDF_NAME, f"{base}.pdf", False), ("tex", latex.TEX_NAME, "resume.tex", True),
    ):
        src = folder / src_name
        if src.is_file():
            dst = out / dst_name
            _copy(src, dst, prev)
            written[key] = dst
    return written


def write_cover(settings: Settings, job: Job, company_name: str, cover: str) -> Path:
    return write_text(job_folder(settings, job, company_name) / COVER_NAME, cover)


def render_posting(job: Job, company_name: str) -> str:
    head = [f"Title: {job.title}", f"Company: {company_name or job.company_id}", f"URL: {job.url}"]
    if job.apply_url and job.apply_url != job.url:
        head.append(f"Apply URL: {job.apply_url}")
    head += [f"Location: {job.location}", f"Remote: {job.remote}", f"Posted: {job.posted_at}",
             f"Job ID: {job.job_id}", f"Ref: {job_ref(job.job_id)}"]
    return "\n".join(head) + "\n\n" + (job.description_text or "").strip() + "\n"


def render_match(score: ScoreResult, job: Job, company_name: str, max_gaps: int = 5) -> str:
    a = score.assessment
    gaps = sorted((r for r in a.requirements if r.status == ReqStatus.GAP),
                  key=lambda r: (not r.dealbreaker, not r.required))[:max_gaps]
    lines = [f"# Match: {job.title} at {company_name or job.company_id}", "",
             f"- Score: {score.match_pct:.0%}", f"- Tier: {score.tier}",
             f"- Required: {score.required_met} met, {score.required_partial} partial, {score.required_gap} gap", "",
             a.summary.strip(), "", "## Top gaps"]
    lines += [f"- {r.requirement}" + (" (dealbreaker)" if r.dealbreaker else "") + (f": {r.evidence}" if r.evidence else "")
              for r in gaps] or ["- none"]
    if a.red_flags:
        lines += ["", "## Red flags"] + [f"- {f}" for f in a.red_flags]
    return "\n".join(lines) + "\n"


def render_fill_plan(plan) -> str:
    """Field label -> where its answer came from. Values are deliberately NOT written (they can be
    personal or secret); fill-plan.md is safe to open on a shared screen."""
    def row(f) -> str:
        label = str(getattr(f, "label", "") or getattr(f, "selector", "")).replace("\n", " ")[:120]
        flag = " (needs review)" if getattr(f, "needs_review", False) else ""
        return f"- {label} -> {getattr(f, 'source', '?')}{flag}"
    lines = ["# Form fill summary", "", f"Page: {getattr(plan, 'page_url', '')}", "", "## Filled"]
    lines += [row(f) for f in plan.fills] or ["- none"]
    lines += ["", "## Left for you"] + ([row(f) for f in plan.manual] or ["- none"])
    return "\n".join(lines) + "\n"


def write_job_summary(settings: Settings, job: Job, company_name: str, score: ScoreResult | None = None) -> Path:
    """posting.txt (+ match.md when scored) in the job folder. Returns the folder."""
    out = job_folder(settings, job, company_name)
    write_text(out / POSTING_NAME, render_posting(job, company_name))
    if score is not None:
        write_text(out / MATCH_NAME, render_match(score, job, company_name))
    return out


def _manual_row(f) -> str:
    """A 'Left for you' line with the reason the field stayed manual (never the answer value)."""
    label = str(getattr(f, "label", "") or getattr(f, "selector", "")).replace("\n", " ")[:120]
    note = " ".join(str(getattr(f, "note", "") or "").split())[:240]
    flag = " (needs review)" if getattr(f, "needs_review", False) else ""
    return f"- {label} -> manual{flag}: {note}" if note else f"- {label} -> {getattr(f, 'source', 'manual')}{flag}"


def write_fill_plan(settings: Settings, job: Job, company_name: str, plan) -> Path:
    text = render_fill_plan(plan)
    head, sep, _ = text.partition("## Left for you\n")
    if sep:
        text = head + sep + "\n".join([_manual_row(f) for f in plan.manual] or ["- none"]) + "\n"
    return write_text(job_folder(settings, job, company_name) / FILL_PLAN_NAME, text)


def write_application_json(
    settings: Settings, job: Job, company_name: str, *, queue_status: str = "", queue_reason: str = "",
    queue_detail: str = "", applied: bool | None = None,
) -> Path:
    """Status record. ``applied`` is sticky: once True a later rewrite never resets it to False."""
    path = job_folder(settings, job, company_name) / APPLICATION_NAME
    old: dict = {}
    if path.is_file():
        try:
            old = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            old = {}
    data = {
        "ref": job_ref(job.job_id), "job_id": job.job_id, "company": company_name or job.company_id,
        "title": job.title, "url": job.url, "apply_url": job.apply_url, "location": job.location,
        "applied": bool(applied) or bool(old.get("applied")),
        "queue_status": str(queue_status or old.get("queue_status", "")),
        "queue_reason": str(queue_reason) if queue_status else old.get("queue_reason", ""),
        "queue_detail": queue_detail if queue_status else old.get("queue_detail", ""),
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return path


# ------------------------------------------------------------------------ migration


@dataclass
class Move:
    src: Path
    dst: Path
    status: str  # "move" (dry run), "moved", "conflict" (dst exists, left alone), "ambiguous", "unmatched"


_FLAT_SUFFIXES = ((".pdf", None), (".tex", "resume.tex"), ("_cover-note.txt", COVER_NAME))


def migrate_flat_files(
    resume_dir: Path, jobs: Iterable[tuple[Job, str]] = (), profile: Profile | None = None, *, dry_run: bool = True,
) -> list[Move]:
    """Move old flat ``resume_dir/<Name>_<Company>_<Role>.{pdf,tex}`` and ``..._cover-note.txt`` into job folders.

    ``jobs`` is (Job, company_name) pairs and ``profile`` supplies the name used in the old file names.
    A flat file moves only when exactly ONE job produces its base name; otherwise it is reported as
    ambiguous/unmatched and left where it is. Existing destinations are never overwritten and nothing
    is deleted. ``dry_run`` (the default) only reports."""
    resume_dir = Path(resume_dir)
    if not resume_dir.is_dir():
        return []
    by_base: dict[str, list[tuple[Job, str]]] = {}
    if profile is not None:
        for job, cname in jobs:
            by_base.setdefault(resume_basename(profile, cname, job), []).append((job, cname))
    out: list[Move] = []
    for f in sorted(p for p in resume_dir.iterdir() if p.is_file() and not p.is_symlink()):
        hit = next(((f.name[: -len(suf)], new) for suf, new in _FLAT_SUFFIXES if f.name.endswith(suf)), None)
        if hit is None:
            continue
        base, new_name = hit
        cands = by_base.get(base, [])
        if len(cands) != 1:
            out.append(Move(f, f, "ambiguous" if cands else "unmatched"))
            continue
        job, cname = cands[0]
        dst = _folder_in(resume_dir, job, cname) / (new_name or f.name)
        if dst.exists():
            out.append(Move(f, dst, "conflict"))
        elif dry_run:
            out.append(Move(f, dst, "move"))
        else:
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(f), str(dst))
            out.append(Move(f, dst, "moved"))
    return out
