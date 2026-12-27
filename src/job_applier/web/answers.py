"""Answering a hand-off's open questions in the app (A116): what the app shows, what it accepts, what it remembers.

The fill flow (``collect_open_fields`` in the browser module) leaves the open questions on the waiting hand-off as plain
data. The app shows them as real controls and posts the answers back; they are checked here against that same list
(a select answer must be one of the page's own options), handed to the browser flow, which fills them into the real
page, and, if the owner asked, saved to the answer bank (private, git-ignored ``config/answer_bank.csv``)."""

from __future__ import annotations

import re

from ..apply import answer_bank as bank
from ..apply.fields import clean_text

MAX_ANSWER = 1000
_SALARY = re.compile(r"salary|compensation|\bpay\b|wage|remuneration", re.I)
SALARY_PATTERNS = ("salary range", "salary expectation", "expected salary", "desired salary")
_PUBLIC = ("id", "label", "kind", "options", "searchable", "required", "consent", "remember")


def public_fields(fields: list[dict]) -> list[dict]:
    """The fields as the pages and /api/needs carry them: no selectors, no internal types."""
    return [{k: f.get(k) for k in _PUBLIC} for f in fields or []]


def progress(steps_doc: dict) -> dict:
    """{line, done, total, current, steps} from the saved step log, or {} when nothing was logged."""
    steps = [s for s in (steps_doc or {}).get("steps", []) if isinstance(s, dict) and s.get("name")]
    if not steps:
        return {}
    total = len(steps)
    done = sum(1 for s in steps if s["state"] == "done")
    cur = next((s["name"] for s in steps if s["state"] == "current"), "")
    at = next((i + 1 for i, s in enumerate(steps) if s["state"] == "current"), done + 1)
    line = f"Step {min(at, total)} of {total}" + (f": {cur}" if cur else "") + (f". {done} done." if done else ".")
    return {"line": line, "done": done, "total": total, "current": cur, "steps": steps}


def validate(fields: list[dict], body: dict) -> tuple[dict, set, str]:
    """(answers by field id, ids to remember, error). A bad request returns ({}, set(), plain message)."""
    raw = body.get("answers")
    if not isinstance(raw, dict) or not raw:
        return {}, set(), "Answer at least one question."
    by_id = {f["id"]: f for f in fields}
    out: dict = {}
    for fid, val in raw.items():
        f = by_id.get(fid)
        if f is None:
            return {}, set(), "Those questions have changed. Reload the page."
        kind = f["kind"]
        if kind == "checkbox":
            if val is True:
                out[fid] = True
            elif val not in (False, None, ""):
                return {}, set(), "Tick or leave the box; nothing else."
            continue
        if not isinstance(val, str):
            return {}, set(), "Answers are text."
        val = clean_text(val, MAX_ANSWER) if kind != "textarea" else " ".join(val.split())[:MAX_ANSWER]
        if not val:
            continue
        if kind in ("select", "radio") and val not in f["options"]:
            return {}, set(), f"Pick one of the choices for: {f['label'][:80]}"
        out[fid] = val
    if not out:
        return {}, set(), "Answer at least one question."
    rem = body.get("remember")
    keep = {fid for fid, on in (rem.items() if isinstance(rem, dict) else []) if on is True and fid in out}
    return out, keep, ""


def remember(settings, company_name: str, job_id: str, fields: list[dict], answers: dict, keep: set) -> int:
    """Save the answers the owner asked to remember. Dropdown and radio answers are kept for this company (their
    option lists differ from site to site); typed answers are kept for every form. A salary answer also gets the
    general salary question patterns, so other forms' wording finds it. Returns how many entries were saved."""
    co = bank.normalize(company_name)
    entries: list[bank.BankEntry] = []
    for f in fields:
        fid = f["id"]
        if fid not in keep or fid not in answers:
            continue
        value = "yes" if answers[fid] is True else str(answers[fid])
        choice = f["kind"] in ("select", "radio")
        entries.append(bank.BankEntry(question_pattern=clean_text(f["label"], 200), answer=value, category=bank.LEARNED,
                                      approved=True, source_job=job_id, scope=co if choice else ""))
        if _SALARY.search(f["label"]) and f["kind"] != "checkbox":
            entries += [bank.BankEntry(question_pattern=p, answer=value, category=bank.LEARNED, approved=True,
                                       source_job=job_id, scope="") for p in SALARY_PATTERNS]
    if entries:
        path = settings.path(settings.paths.answer_bank)
        path.parent.mkdir(parents=True, exist_ok=True)
        bank.save_learned(path, entries)
    return len(entries)
