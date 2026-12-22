"""What the Review page shows, read from the job's packet folder, and the only way files are served from it.

Nothing here touches a browser. Files are served by name from the packet folder only (no paths, no symlinks,
fixed suffixes). Values of secret-looking fields are never shown."""

from __future__ import annotations

import json
import re
from pathlib import Path

from ..apply import session
from ..config import Settings
from ..models import JobState
from ..packet import export

STATE_NAME = "web-review.json"
SERVED = {".png": "image/png", ".pdf": "application/pdf", ".txt": "text/plain; charset=utf-8"}
_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9 _.()\-]{0,150}\.(png|pdf|txt)")
_SECRET = re.compile(r"pass(word|code)|\bsecret\b|\bpin\b|\botp\b|one[- ]time|security (code|answer)|\bssn\b|social (security|insurance)|\bsin\b|token|card number|cvv", re.I)
MAX_SHOTS = 6


def packet_folder(settings: Settings, state: JobState, company_name: str) -> Path:
    return export.job_folder(settings, state.job, company_name)


def safe_file(folder: Path, name: str) -> Path | None:
    """A file directly inside ``folder`` with an allowed suffix, or None. Traversal, subfolders and symlinks are refused."""
    if not _NAME.fullmatch(name or "") or ".." in name:
        return None
    try:
        base = folder.resolve()
        raw = folder / name
        if raw.is_symlink():
            return None
        path = raw.resolve()
    except OSError:
        return None
    if path.parent != base or not path.is_file() or path.suffix.lower() not in SERVED:
        return None
    return path


def is_secret(label: str, kind: str, name: str = "") -> bool:
    return kind == "password" or bool(_SECRET.search(f"{label} {name}"))


def write_state(folder: Path, data: dict) -> None:
    try:
        folder.mkdir(parents=True, exist_ok=True)
        (folder / STATE_NAME).write_text(json.dumps(data), encoding="utf-8")
    except OSError:
        pass


def read_state(folder: Path) -> dict:
    try:
        d = json.loads((folder / STATE_NAME).read_text(encoding="utf-8"))
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def load_view(settings: Settings, state: JobState, company_name: str) -> dict:
    """Plan rows (secrets hidden), left-for-you rows, files and the saved review state for one job."""
    folder = packet_folder(settings, state, company_name)
    rows, manual = [], []
    try:
        plan = session.load_plan(settings, state.job.job_id)
        for f in plan.fills:
            secret = is_secret(f.label, f.kind)
            rows.append({"label": f.label, "value": "(hidden)" if secret else f.value[:200], "source": f.source,
                         "review": bool(f.needs_review), "note": f.note})
        for f in plan.manual:
            manual.append({"label": f.label, "note": f.note or "Needs your answer"})
    except Exception:  # noqa: BLE001 - no plan yet: the page says so
        plan = None
    files = {"shots": [], "resume": "", "cover": ""}
    if folder.is_dir():
        for p in sorted(folder.iterdir()):
            if not p.is_file() or p.is_symlink() or safe_file(folder, p.name) is None:
                continue
            low = p.name.lower()
            if low.endswith(".png") and len(files["shots"]) < MAX_SHOTS:
                files["shots"].append(p.name)
            elif low.endswith(".pdf") and ".prev" not in low and not files["resume"]:
                files["resume"] = p.name
            elif low == export.COVER_NAME:
                files["cover"] = p.name
    return {"plan": plan is not None, "rows": rows, "manual": manual, "files": files, "state": read_state(folder)}
