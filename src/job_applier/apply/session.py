"""Glue used by the CLI: store plans on disk, show them for review, learn answers.

Plans live at ``data/apply/<slug(job_id)>/fillplan.json``. The path is built
from ``slugify`` and then verified to resolve inside ``data/apply`` (symlinks
included), so a hostile job id such as "../../etc" cannot escape.
"""

from __future__ import annotations

import json
import logging
import os
from pathlib import Path

from ..config import Settings
from ..textutil import slugify
from ..validation import ValidationError, from_dict, to_jsonable
from .answer_bank import BankEntry, append_entries, load_bank, normalize
from .fields import FieldFill, FillPlan, clean_text

log = logging.getLogger(__name__)

MAX_PLAN_BYTES = 5_000_000
_VALUE_PREVIEW = 80


def plan_path(settings: Settings, job_id: str) -> Path:
    base = (settings.data_dir / "apply").resolve()
    path = (base / slugify(job_id) / "fillplan.json").resolve()
    if not path.is_relative_to(base):
        raise ValueError(f"plan path escapes {base}")
    return path


def save_plan(plan: FillPlan, settings: Settings) -> Path:
    """Write the plan as private (0600) JSON; it contains personal data."""
    path = plan_path(settings, plan.job_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".json.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(to_jsonable(plan), f, indent=2, ensure_ascii=False)
    os.replace(tmp, path)
    return path


def load_plan(settings: Settings, job_id: str) -> FillPlan:
    path = plan_path(settings, job_id)
    if not path.exists():
        raise FileNotFoundError(f"no fill plan at {path}; run `apply map` first")
    if path.stat().st_size > MAX_PLAN_BYTES:
        raise ValidationError(f"{path} is larger than {MAX_PLAN_BYTES} bytes")
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as e:
        raise ValidationError(f"{path} is not valid JSON") from e
    return from_dict(FillPlan, data)


# ------------------------------------------------------------------------- review


def _cell(text: str, limit: int) -> str:
    """One markdown table cell: single line, no pipes, truncated."""
    text = clean_text(text, 10_000).replace("|", "\\|")
    return text if len(text) <= limit else text[: limit - 3] + "..."


def review_table(plan: FillPlan) -> str:
    lines = [
        f"Fill plan for `{_cell(plan.job_id, 120)}`",
        "",
        "| Field | Value | Source | Needs review | Note |",
        "|---|---|---|---|---|",
    ]
    for f in plan.fills:
        lines.append(
            f"| {_cell(f.label, 60)} | {_cell(f.value, _VALUE_PREVIEW)} | {f.source} | "
            f"{'yes' if f.needs_review else 'no'} | {_cell(f.note, 120)} |"
        )
    if not plan.fills:
        lines.append("| (nothing to fill automatically) | | | | |")
    lines += ["", "You must do:"]
    for f in plan.manual:
        lines.append(f"- {_cell(f.label, 80)}: {_cell(f.note, 160)}")
    lines += [
        "- Review every orange field after filling",
        "- Complete any CAPTCHA",
        "- Click Submit yourself",
    ]
    return "\n".join(lines)


# ----------------------------------------------------------------------- learning


def _learnable(fill: FieldFill) -> bool:
    return fill.source == "llm" and fill.kind in ("text", "textarea") and bool(fill.value.strip())


def learn_from_plan(plan: FillPlan, settings: Settings) -> int:
    """Append LLM drafts to the answer bank as approved=no. Returns rows added.

    The user reviews the rows in the CSV and flips approved to yes; until then
    they are never used. Questions already in the bank are skipped.
    """
    path = settings.path(settings.paths.answer_bank)
    seen = {normalize(e.question_pattern) for e in load_bank(path)}
    new: list[BankEntry] = []
    for fill in plan.fills:
        if not _learnable(fill):
            continue
        key = normalize(fill.label)
        if not key or key in seen:
            continue
        seen.add(key)
        new.append(
            BankEntry(
                question_pattern=clean_text(fill.label, 200),
                answer=fill.value.strip(),
                category="learned",
                approved=False,
                source_job=plan.job_id,
            )
        )
    append_entries(path, new)
    return len(new)
