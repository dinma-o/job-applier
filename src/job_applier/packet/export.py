"""Copy the built resume into the resume folder under a descriptive name."""

from __future__ import annotations

import re
import shutil
from pathlib import Path

from ..config import Settings
from ..models import Job, Profile
from ..textutil import slugify
from . import latex


def _part(value: str, max_len: int) -> str:
    return "-".join(w.capitalize() for w in slugify(value, max_len).split("-") if w)


def resume_basename(profile: Profile, company_name: str, job: Job) -> str:
    """e.g. Alex-Rivera_Adobe_Machine-Learning-Engineer"""
    return "_".join(p for p in (
        _part(profile.name, 40), _part(company_name, 30), _part(re.sub(r"\(.*?\)", "", job.title), 50)
    ) if p)


def export_resume(settings: Settings, folder: Path, profile: Profile, company_name: str, job: Job) -> dict[str, Path]:
    """Copy resume.pdf / resume.tex / cover note into resume_dir. Returns what was written."""
    out_dir = settings.path(settings.auto.resume_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    base = resume_basename(profile, company_name, job)
    written: dict[str, Path] = {}
    for key, src_name, suffix in (("pdf", latex.PDF_NAME, ".pdf"), ("tex", latex.TEX_NAME, ".tex")):
        src = folder / src_name
        if src.is_file():
            dst = out_dir / f"{base}{suffix}"
            shutil.copyfile(src, dst)
            written[key] = dst
    return written
