"""iPhone alerts through Apple Reminders (iCloud syncs the reminder, the phone alerts).

One summary reminder per run, never one per job. Text contains company, action and ATS
only: never URLs, emails, answers or resume text. The AppleScript never contains input:
title, body and list name are passed as ``osascript`` arguments. Nothing here raises.
"""

from __future__ import annotations

import json
import logging
import os
import re
import subprocess
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable

from .models import QueueReason, QueueStatus

log = logging.getLogger("job_applier")

TIMEOUT_SECONDS = 10
DEDUP_HOURS = 24
MAX_LINES = 12
STATE_FILE = "notify_state.json"

# Static script: values arrive as argv items, so no escaping is ever needed.
SCRIPT_LINES = [
    "on run argv",
    "set theTitle to item 1 of argv",
    "set theBody to item 2 of argv",
    "set listName to item 3 of argv",
    "set dueAt to (current date) + 60",
    'tell application "Reminders"',
    "if not (exists list listName) then make new list with properties {name:listName}",
    "tell list listName to make new reminder with properties "
    "{name:theTitle, body:theBody, due date:dueAt, remind me date:dueAt}",
    "end tell",
    "end run",
]

_CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_URL = re.compile(r"(?i)\b(?:https?://|www\.)\S+")
_EMAIL = re.compile(r"\S+@\S+")


@dataclass
class Result:
    status: str  # ok | denied | timeout | error
    detail: str = ""

    @property
    def ok(self) -> bool:
        return self.status == "ok"


def clean(text: Any, limit: int = 120) -> str:
    """Single-line safe text: control chars, URLs and emails removed."""
    t = _CONTROL.sub(" ", str(text))
    t = _URL.sub("", t)
    t = _EMAIL.sub("", t)
    return " ".join(t.split())[:limit]


def build_command(title: str, body: str, list_name: str) -> list[str]:
    cmd = ["osascript"]
    for line in SCRIPT_LINES:
        cmd += ["-e", line]
    return cmd + [_CONTROL.sub(" ", title), _CONTROL.sub(" ", body), _CONTROL.sub(" ", list_name)]


def reminders(title: str, body: str, *, list_name: str = "Job applier",
              runner: Callable[..., Any] = subprocess.run) -> Result:
    """Create a reminder due in one minute. Never raises."""
    try:
        cmd = build_command(title, body, list_name)
        proc = runner(cmd, capture_output=True, text=True, timeout=TIMEOUT_SECONDS, check=False)
        code = getattr(proc, "returncode", 0)
        if code == 0:
            return Result("ok")
        err = str(getattr(proc, "stderr", "") or "")
        if "-1743" in err or "not authorized" in err.lower() or "not allowed" in err.lower():
            return Result("denied", "macOS blocked control of Reminders (System Settings > Privacy > Automation)")
        return Result("error", f"osascript exit {code}")
    except subprocess.TimeoutExpired:
        return Result("timeout", f"no answer in {TIMEOUT_SECONDS}s (a permission dialog may be waiting)")
    except Exception as e:  # noqa: BLE001 - alerts must never break a run
        return Result("error", type(e).__name__)


# ---------------------------------------------------------------- quiet hours


def in_quiet_hours(spec: str, now: datetime) -> bool:
    m = re.fullmatch(r"\s*(\d{1,2}):(\d{2})\s*-\s*(\d{1,2}):(\d{2})\s*", spec or "")
    if not m:
        return False
    a, b = int(m[1]) * 60 + int(m[2]), int(m[3]) * 60 + int(m[4])
    cur = now.hour * 60 + now.minute
    if a == b:
        return False
    return a <= cur < b if a < b else (cur >= a or cur < b)


# ---------------------------------------------------------------- state


def _state_path(settings) -> Path:
    return settings.data_dir / STATE_FILE


def load_state(settings) -> dict:
    try:
        d = json.loads(_state_path(settings).read_text(encoding="utf-8"))
        if isinstance(d, dict):
            d.setdefault("sent", {})
            return d
    except (OSError, ValueError):
        pass
    return {"sent": {}, "last_sent": ""}


def save_state(settings, state: dict) -> None:
    path = _state_path(settings)
    tmp = path.with_suffix(".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(state, f, indent=1, sort_keys=True)
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)


def _parse(ts: str) -> datetime | None:
    try:
        d = datetime.fromisoformat(ts)
        return d if d.tzinfo else d.replace(tzinfo=timezone.utc)
    except (TypeError, ValueError):
        return None


# ---------------------------------------------------------------- summary


@dataclass
class Item:
    key: str  # job id + reason
    now: bool  # True = needs you now, False = ready to review
    line: str


_NOW_LABEL = {
    QueueReason.LOGIN.value: "Sign in",
    QueueReason.CAPTCHA.value: "Captcha",
    "blocked": "Blocked",
    QueueReason.NEEDS_INPUT.value: "Your answers needed",
    QueueReason.NO_FORM.value: "Form not found",
}
_ORDER = list(_NOW_LABEL)


def collect_items(db, settings) -> list[Item]:
    cfg = settings.notify
    rows = db.list_queue([QueueStatus.NEEDS_HUMAN, QueueStatus.READY_TO_REVIEW])
    items: list[tuple[int, Item]] = []
    for r in rows:
        job_id, status, reason = r["job_id"], r["status"], r["reason"] or ""
        state = db.get_job(job_id)
        company = ats = title = ""
        if state:
            title = clean(state.job.title, 80)
            ats = clean(state.job.source, 30)
            c = db.get_company(state.job.company_id)
            company = clean(c.name if c else state.job.company_id, 60)
        who = company if cfg.include_company and company else ""
        if status == QueueStatus.READY_TO_REVIEW.value:
            text = "Ready to review"
            if who:
                text += f": {who}" + (f" - {title}" if title else "")
            items.append((len(_ORDER) + 1, Item(f"{job_id}|ready_to_review", False, text)))
            continue
        label = _NOW_LABEL.get(reason, "Needs you")
        text = label
        if who:
            text += f": {who}"
            if reason == QueueReason.LOGIN.value and ats:
                text += f" ({ats})"
            elif reason == QueueReason.NEEDS_INPUT.value:
                m = re.search(r"(\d+)\s+(?:required\s+)?(?:field|question|answer)", r["detail"] or "")
                if m:
                    text += f" ({m[1]} fields)"
        rank = _ORDER.index(reason) if reason in _ORDER else len(_ORDER)
        items.append((rank, Item(f"{job_id}|{reason}", True, text)))
    items.sort(key=lambda x: x[0])  # stable: queue order kept inside a rank
    return [i for _, i in items]


def build_summary(items: list[Item]) -> tuple[str, str]:
    now = sum(i.now for i in items)
    ready = len(items) - now
    parts = []
    if now:
        parts.append(f"{now} need you now")
    if ready:
        parts.append(f"{ready} ready to review")
    title = "Job applier: " + ", ".join(parts)
    lines = [i.line for i in items[:MAX_LINES]]
    if len(items) > MAX_LINES:
        lines.append(f"+{len(items) - MAX_LINES} more")
    return title, "\n".join(lines)


def pending_summary(db, settings, *, state: dict | None = None, now: datetime | None = None):
    """(new_items, title, body) for what has not been alerted within 24 h. Reads only."""
    now = now or datetime.now(timezone.utc)
    state = state if state is not None else load_state(settings)
    sent = state.get("sent", {})
    new = []
    for it in collect_items(db, settings):
        t = _parse(sent.get(it.key, ""))
        if t and now - t < timedelta(hours=DEDUP_HOURS):
            continue
        new.append(it)
    if not new:
        return [], "", ""
    title, body = build_summary(new)
    return new, title, body


def alert_pending(db, settings, *, runner: Callable[..., Any] = subprocess.run,
                  now: datetime | None = None) -> Result | None:
    """Send one summary reminder for new pending items. Never raises; None = nothing sent."""
    try:
        cfg = settings.notify
        if cfg.iphone != "reminders":
            return None
        now = now or datetime.now(timezone.utc)
        local = now.astimezone() if now.tzinfo else now
        if in_quiet_hours(cfg.quiet_hours, local):
            log.info("iphone alert skipped: quiet hours")
            return None
        state = load_state(settings)
        last = _parse(state.get("last_sent", ""))
        if last and now - last < timedelta(minutes=cfg.min_interval_minutes):
            log.info("iphone alert skipped: sent less than %s min ago", cfg.min_interval_minutes)
            return None
        new, title, body = pending_summary(db, settings, state=state, now=now)
        if not new:
            return None
        res = reminders(title, body, list_name=cfg.reminders_list, runner=runner)
        if res.ok:
            stamp = now.replace(microsecond=0).isoformat()
            sent = {k: v for k, v in state["sent"].items()
                    if (t := _parse(v)) and now - t < timedelta(days=7)}
            for it in new:
                sent[it.key] = stamp
            state["sent"], state["last_sent"] = sent, stamp
            save_state(settings, state)
        else:
            log.warning("iphone alert not sent: %s %s", res.status, res.detail)
        return res
    except Exception as e:  # noqa: BLE001
        log.warning("iphone alert failed: %s", type(e).__name__)
        return None


# ---------------------------------------------------------------- hand-off alert (one per waiting job)

_HANDOFF_ACTIONS = {
    "login": "sign in or create the account",
    "captcha": "complete the check",
    "consent": "tick the consent boxes",
    "needs_input": "answer the open questions",
    "verify": "verify your email",
    "sign_in_needed": "save your login",
    "sign_in_failed": "the saved login was rejected",
    "create_account_confirm": "confirm creating an account",
    "consent_boxes": "tick the consent boxes",
    "email_code": "enter the emailed code",
}


def handoff_needed(settings, company: str, reason: str, *, runner: Callable[..., Any] = subprocess.run,
                   now: datetime | None = None) -> Result | None:
    """One reminder for one job waiting at a human step. Company and action only; never a URL, email or answer.
    Respects ``[notify] iphone`` and quiet hours. Never raises; None = nothing sent."""
    try:
        cfg = settings.notify
        if cfg.iphone != "reminders":
            return None
        now = now or datetime.now(timezone.utc)
        local = now.astimezone() if now.tzinfo else now
        if in_quiet_hours(cfg.quiet_hours, local):
            log.info("iphone hand-off alert skipped: quiet hours")
            return None
        who = clean(company, 60) if cfg.include_company and company else "a job"
        action = _HANDOFF_ACTIONS.get(reason, "needs you")
        body = f"Verify email: {who}" if reason == "verify" else f"{who}: {action}"
        return reminders("Job applier: needs you now", body, list_name=cfg.reminders_list, runner=runner)
    except Exception as e:  # noqa: BLE001
        log.warning("iphone hand-off alert failed: %s", type(e).__name__)
        return None


# ---------------------------------------------------------------- web app alert (needs you / ready to review)


def web_alert(settings, company: str, action: str, path: str, key: str, *, runner: Callable[..., Any] = subprocess.run,
              now: datetime | None = None) -> Result | None:
    """One reminder for one job that needs you in the web app. Body: company and a plain-words action, plus the
    app's own link (``[web] app_url`` + ``path``) when set; never a job URL, email or answer. Respects
    ``[notify] iphone``, quiet hours and a 24 h dedup per ``key``. Never raises; None = nothing sent."""
    try:
        cfg = settings.notify
        if cfg.iphone != "reminders":
            return None
        now = now or datetime.now(timezone.utc)
        local = now.astimezone() if now.tzinfo else now
        if in_quiet_hours(cfg.quiet_hours, local):
            log.info("iphone web alert skipped: quiet hours")
            return None
        state = load_state(settings)
        prev = _parse(state["sent"].get(key, ""))
        if prev and now - prev < timedelta(hours=DEDUP_HOURS):
            return None
        who = clean(company, 60) if cfg.include_company and company else "a job"
        text = clean(action, 100)
        body = text if who.lower() in text.lower() or who == "a job" and not text else f"{who}: {text}"
        base = (getattr(settings.web, "app_url", "") or "").rstrip("/")
        if base.startswith("https://") and path.startswith("/"):
            body += "\n" + base + path
        res = reminders("Job applier: needs you" if "review" not in path else "Job applier: ready to review", body,
                        list_name=cfg.reminders_list, runner=runner)
        if res.ok:
            state["sent"][key] = now.replace(microsecond=0).isoformat()
            save_state(settings, state)
        return res
    except Exception as e:  # noqa: BLE001
        log.warning("iphone web alert failed: %s", type(e).__name__)
        return None


def unchecked_alert(settings, db, *, runner: Callable[..., Any] = subprocess.run, now: datetime | None = None) -> Result | None:
    """One reminder when a run left companies unread. Only when notifications are already on ([notify] enabled and
    iphone = "reminders"); respects quiet hours and sends at most once per run. Never raises; None = nothing sent."""
    try:
        cfg = settings.notify
        if not cfg.enabled or cfg.iphone != "reminders":
            return None
        from . import checks

        st = checks.status(db)
        if st["state"] not in ("amber", "red") or not st["unread"]:
            return None
        now = now or datetime.now(timezone.utc)
        local = now.astimezone() if now.tzinfo else now
        if in_quiet_hours(cfg.quiet_hours, local):
            return None
        key = f"unchecked-{st['run_id']}"
        state = load_state(settings)
        if key in state["sent"]:
            return None
        n = st["unread"]
        text = (f"The check stopped early: {n} companies weren't checked" if st["state"] == "red"
                else f"{n} companies weren't checked" + (f" ({st['link_n']} need a new link)" if st["link_n"] else ""))
        base = (getattr(settings.web, "app_url", "") or "").rstrip("/")
        body = clean(text, 100) + ("\n" + base + "/needs#unchecked" if base.startswith("https://") else "")
        res = reminders("Job applier: needs you", body, list_name=cfg.reminders_list, runner=runner)
        if res.ok:
            state["sent"][key] = now.replace(microsecond=0).isoformat()
            save_state(settings, state)
        return res
    except Exception as e:  # noqa: BLE001
        log.warning("unchecked-companies alert failed: %s", type(e).__name__)
        return None


# ---------------------------------------------------------------- the daily check finished


def finished_text(report) -> str:
    """Plain, company-free text: how many new roles and how many problems. No names, no links."""
    new = int(getattr(report, "new_jobs", 0) or 0)
    problems = (len(getattr(report, "companies_failed", []) or []) + len(getattr(report, "deferred", []) or [])
                + len(getattr(report, "stopped_ids", []) or []))
    head = f"Daily check finished: {new} new role{'s' if new != 1 else ''}"
    return head + (f", {problems} site{'s' if problems != 1 else ''} not read" if problems else ", no problems")


def check_finished_alert(settings, db, report, *, runner: Callable[..., Any] = subprocess.run,
                         now: datetime | None = None) -> Result | None:
    """Once per run, when the slow phase ends: a local macOS notification (when [notify] enabled and
    macos_notification) and, when ``iphone = "reminders"`` is already on, one reminder for the phone. Both stay
    silent in quiet hours. Nothing is switched on by this. Never raises; None = nothing sent."""
    try:
        cfg = settings.notify
        if not cfg.enabled:
            return None
        if getattr(report, "stopped", False) or getattr(report, "outage_aborted", False):
            return None  # the owner stopped it, or the network was down: nothing worth announcing
        now = now or datetime.now(timezone.utc)
        local = now.astimezone() if now.tzinfo else now
        if in_quiet_hours(cfg.quiet_hours, local):
            return None
        key = f"finished-{getattr(report, 'summary_id', 0) or now.date().isoformat()}"
        state = load_state(settings)
        if key in state["sent"]:
            return None
        text = clean(finished_text(report), 100)
        res: Result | None = None
        if cfg.macos_notification:
            script = f"display notification {json.dumps(text)} with title {json.dumps('Job applier')}"
            try:
                runner(["osascript", "-e", script], capture_output=True, text=True, timeout=TIMEOUT_SECONDS, check=False)
                res = Result("ok", "local")
            except Exception as e:  # noqa: BLE001
                res = Result("error", type(e).__name__)
        if cfg.iphone == "reminders":
            res = reminders("Job applier: check finished", text, list_name=cfg.reminders_list, runner=runner)
        if res is not None and res.ok:
            state["sent"][key] = now.replace(microsecond=0).isoformat()
            save_state(settings, state)
        return res
    except Exception as e:  # noqa: BLE001
        log.warning("check-finished alert failed: %s", type(e).__name__)
        return None
