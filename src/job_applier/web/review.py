"""What the Review page shows, read from the job's packet folder, and the only way files are served from it.

Nothing here touches a browser. Files are served by name from the packet folder only (no paths, no symlinks,
fixed suffixes). Values of secret-looking fields are never shown."""

from __future__ import annotations

import hashlib
import json
import re
from html import escape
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


# Answers that did not come from your profile or your saved answers: each must be ticked "I checked this".
_LOW_TAGS = ("[src:default", "[src:model", "[src:learned")
_TRUSTED_SOURCES = ("profile", "answer_bank", "resume", "cover")  # resume/cover: attachments the tool generated

SOURCE_WORDS = {"profile": "Your profile", "answer_bank": "Your saved answers", "fixed_answer": "Your saved answers",
                "learned": "Your saved answers", "resume": "Tailored resume", "cover": "Cover note", "default": "Default",
                "default-decline": "Default", "llm": "Suggested by the app", "model": "Suggested by the app",
                "manual": "Left for you"}
_TAG = re.compile(r"\[src:([a-z_\-]+)\]")
_NOTE_WORDS = {"needs_model": "needs an answer", "profile_missing": "not in your profile"}


def source_label(source: str, note: str = "") -> str:
    """Plain words for a plan row's source (never an internal key). A [src:...] tag in the note is more exact."""
    m = _TAG.search(note or "")
    key = m.group(1) if m and m.group(1) in SOURCE_WORDS else (source or "").strip().lower()
    return SOURCE_WORDS.get(key) or key.replace("_", " ").replace("-", " ").capitalize()


def plain_note(note: str) -> str:
    """A row's note with the internal [src:...] tag and snake_case words removed."""
    t = _TAG.sub("", note or "")
    for k, v in _NOTE_WORDS.items():
        t = t.replace(k, v)
    t = re.sub(r"\b([a-z]+)_([a-z_]+)\b", lambda m: m.group(0).replace("_", " "), t)
    return re.sub(r"\s*;\s*(?=;|$)", "", t).strip(" ;")


def field_id(f) -> str:
    """A short id for one plan row: selector + label + VALUE. A changed value is a different row, so a tick given
    to the old answer never covers the new one. The same on the page and on the server."""
    return hashlib.sha1(f"{f.selector}|{f.label}|{f.value}".encode()).hexdigest()[:10]


def plan_hash(plan) -> str:
    """One hash of everything the owner sees in the plan (every answer, by id, and the rows left for them)."""
    parts = sorted(field_id(f) for f in getattr(plan, "fills", [])) + ["|"] + sorted(
        f"{f.selector}|{f.label}" for f in getattr(plan, "manual", []))
    return hashlib.sha256("\n".join(parts).encode()).hexdigest()[:16]


class PlanUnavailable(Exception):
    """The saved fill plan cannot be loaded or parsed: nothing can be checked, so nothing is submitted."""


NOT_OPEN = "This form isn't open anymore; re-open it first."
INTERRUPTED_MSG = "The form closed when the app restarted. Start it again to pick up where it left off."
NO_FORM_LINE = "We couldn't find the application form on this page."
LOST_LINE = "The form isn't open anymore. Start it again to pick up where it left off."
REOPEN_LINE = "This form isn't open anymore. Re-open it to fill and review it again."

PLAN_UNAVAILABLE = "The saved answers for this form could not be read, so nothing can be submitted. Hold this job and finish it yourself."


def load_plan_checked(settings: Settings, job_id: str):
    try:
        return session.load_plan(settings, job_id)
    except Exception as e:  # noqa: BLE001 - missing, too large, bad JSON, bad shape: all the same to the owner
        raise PlanUnavailable(type(e).__name__) from e


def needs_ack(f) -> bool:
    """True for a filled answer that is a default, a model guess, flagged for review or not from profile/answer bank."""
    note = f.note or ""
    return bool(f.needs_review or f.source not in _TRUSTED_SOURCES or any(t in note for t in _LOW_TAGS))


def ack_items(plan) -> list[dict]:
    return [{"id": field_id(f), "label": f.label, "source": f.source, "note": f.note,
             "value": "(hidden)" if is_secret(f.label, f.kind) else f.value[:200]}
            for f in getattr(plan, "fills", []) if needs_ack(f)]


def unacknowledged(settings: Settings, job_id: str, acked, plan=None) -> list[str]:
    """Labels of risky fields the owner has not ticked. Run on the server (worker), not only in the browser.
    Raises PlanUnavailable when the plan cannot be read (fail closed)."""
    if plan is None:
        plan = load_plan_checked(settings, job_id)
    have = {str(x) for x in (acked or [])}
    return [i["label"] for i in ack_items(plan) if i["id"] not in have]


def ack_panel(items: list[dict]) -> str:
    """HTML fragment: one 'I checked this' box per risky field (put it above the Submit button)."""
    if not items:
        return ""
    rows = "".join(
        f'<li><label class="chk"><input type="checkbox" data-ackid="{escape(i["id"])}"><span>I checked this: <b>{escape(i["label"])}</b> = '
        f'{escape(i["value"])} <span class="mut">({escape(i["note"] or i["source"])})</span></span></label></li>' for i in items)
    return f'<div class="gate" id="ackpanel"><p class="warn"><b>Check each of these answers yourself before you submit:</b></p><ul>{rows}</ul></div>'


def load_view(settings: Settings, state: JobState, company_name: str) -> dict:
    """Plan rows (secrets hidden), left-for-you rows, files and the saved review state for one job."""
    folder = packet_folder(settings, state, company_name)
    rows, manual = [], []
    try:
        plan = session.load_plan(settings, state.job.job_id)
        changed = {str(x) for x in read_state(folder).get("changed") or []}
        for f in plan.fills:
            secret = is_secret(f.label, f.kind)
            rows.append({"id": field_id(f), "changed": f.label in changed, "ack": needs_ack(f), "label": f.label, "value": "(hidden)" if secret else f.value[:200], "source": f.source,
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
    return {"plan": plan is not None, "plan_hash": plan_hash(plan) if plan is not None else "", "rows": rows, "manual": manual, "acks": ack_items(plan) if plan is not None else [], "files": files, "state": read_state(folder)}
