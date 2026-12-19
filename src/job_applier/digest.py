"""Daily digest: markdown summary, written to disk and optionally emailed.

Email is opt-in (settings.email.enabled) and uses only stdlib smtplib over SSL.
Credentials come from environment variables via ``config.secret`` and are never
logged.
"""

from __future__ import annotations

import json
import logging
import smtplib
import ssl
from email.message import EmailMessage
from pathlib import Path

from .config import Settings, secret
from .db import Database
from .models import JobState, ScoreResult, Stage, Tier
from .textutil import slugify
from .tracker import due_followups
from .validation import ValidationError, from_dict

log = logging.getLogger(__name__)


def _score_of(state: JobState) -> ScoreResult | None:
    try:
        return from_dict(ScoreResult, json.loads(state.score_json)) if state.score_json else None
    except (ValueError, ValidationError):
        return None


def _top_gaps(state: JobState, n: int = 2) -> str:
    score = _score_of(state)
    if not score:
        return "n/a"
    gaps = [r.requirement for r in score.assessment.requirements if r.status.value == "gap"]
    return "; ".join(gaps[:n]) or "none"


def _job_line(state: JobState, company_name: str) -> str:
    pct = f"{(state.match_pct or 0):.0%}"
    link = state.job.url or state.job.apply_url or "no link"
    return (
        f"- {state.job.title} - {company_name} - {pct} - "
        f"{state.job.location or 'location n/a'} - {link} - gaps: {_top_gaps(state)}"
    )


def build_digest(
    db: Database,
    *,
    since: str,
    today: str,
    extra_sections: list[tuple[str, list[str]]] | None = None,
    pace: dict | None = None,
) -> str:
    names: dict[str, str] = {}

    def company_name(cid: str) -> str:
        if cid not in names:
            c = db.get_company(cid)
            names[cid] = c.name if c else cid
        return names[cid]

    out: list[str] = [f"# Job digest {today}", ""]

    if pace:  # the score does not gate: say what is passing the rules and what is waiting
        from .pipeline.tailor_queue import summary_text

        out += ["## Tailoring", "", f"- {summary_text(pace)}", ""]
    scored = db.list_jobs(stages=[Stage.SCORED], since=since)
    out += ["## Scored matches (optional ranking)" if pace else "## Top matches", ""]
    any_match = False
    for tier, label in ((Tier.FIT, "Fit"), (Tier.STRETCH, "Stretch")):
        group = [s for s in scored if s.tier == tier]
        if not group:
            continue
        any_match = True
        out += [f"### {label}", ""]
        out += [_job_line(s, company_name(s.job.company_id)) for s in group]  # already best first
        out.append("")
    if not any_match:
        out += ["None", ""]

    waiting = len(db.list_jobs(stages=[Stage.PASSED_FILTER]))
    filtered = len(db.list_jobs(stages=[Stage.FILTERED_OUT], since=since))
    out += [
        "## Pipeline", "",
        (f"- Passed rules, not scored: {waiting}" if pace else f"- Waiting for scoring: {waiting}"),
        f"- Newly filtered out: {filtered}",
        "",
    ]

    out += ["## Follow-ups due", ""]
    due = due_followups(db, today)
    if due:
        out += [
            f"- {a.company} - {a.role} - {a.next_action or 'Follow up'} (due {a.next_action_date})"
            for a in due
        ]
    else:
        out.append("None")
    out.append("")

    out += ["## Fetch problems", ""]
    failures = db.recent_fetch_failures(since)
    if failures:
        out += [
            f"- {company_name(r['company_id'])} at {r['started_at']}: {r['error'] or 'unknown error'}"
            for r in failures
        ]
    else:
        out.append("None")
    out.append("")

    from .boards.repair import report_sections  # counts and company names only; [] without an overrides file

    for title, lines in [*report_sections(db, since), *(extra_sections or [])]:
        out += [f"## {title}", ""]
        out += [f"- {line}" for line in lines] if lines else ["None"]
        out.append("")
    return "\n".join(out)


def write_digest(text: str, settings: Settings, today: str) -> Path:
    base = settings.path(settings.paths.digests_dir).resolve()
    base.mkdir(parents=True, exist_ok=True)
    path = (base / f"digest-{slugify(today)}.md").resolve()
    if not path.is_relative_to(base):
        raise ValueError(f"digest path escapes digests dir: {path}")
    path.write_text(text, encoding="utf-8")
    return path


def send_digest_email(settings: Settings, text: str, today: str) -> bool:
    cfg = settings.email
    if not cfg.enabled:
        return False
    user = secret(cfg.username_env)
    password = secret(cfg.password_env)
    to_addr = secret(cfg.to_address_env)
    if not (user and password and to_addr):
        log.warning(
            "digest email enabled but credentials are missing; set %s, %s and %s",
            cfg.username_env, cfg.password_env, cfg.to_address_env,
        )
        return False
    msg = EmailMessage()
    msg["Subject"] = f"Job digest {today}"
    msg["From"] = user
    msg["To"] = to_addr
    msg.set_content(text)
    try:
        with smtplib.SMTP_SSL(cfg.smtp_host, cfg.smtp_port, context=ssl.create_default_context()) as smtp:
            smtp.login(user, password)
            smtp.send_message(msg)
    except (smtplib.SMTPException, OSError) as e:
        # Log the exception type only: messages can echo server replies.
        log.warning("digest email failed: %s", type(e).__name__)
        return False
    return True


def notify_local(settings: Settings, text: str, today: str, digest_path: Path) -> bool:
    """Local alert: rewrite the status file and show a macOS notification. No network, no account."""
    cfg = settings.notify
    if not cfg.enabled:
        return False
    import subprocess

    fit = sum(1 for _ in _section_lines(text, "Fit"))
    stretch = sum(1 for _ in _section_lines(text, "Stretch"))
    problems = len([l for l in _section_lines(text, "Fetch problems")])
    tailoring = [l[2:] for l in _section_lines(text, "Tailoring")]
    if tailoring:
        tiers = f"; {fit} Fit, {stretch} Stretch scored" if fit or stretch else ""
        summary = f"{tailoring[0]}{tiers}; {problems} fetch problem(s)"
    else:
        summary = f"{fit} Fit, {stretch} Stretch new; {problems} fetch problem(s)"
    status = settings.path(cfg.status_file)
    status.parent.mkdir(parents=True, exist_ok=True)
    status.write_text(f"# Job applier status {today}\n\n{summary}\n\nFull digest: {digest_path}\n\n{text}", encoding="utf-8")
    if cfg.macos_notification:
        script = f'display notification {json.dumps(summary)} with title "Job applier {today}"'
        try:
            subprocess.run(["osascript", "-e", script], check=False, timeout=10, capture_output=True)
        except (OSError, subprocess.SubprocessError) as e:
            log.warning("notification failed: %s", type(e).__name__)
    return True


def _section_lines(text: str, heading: str):
    """Bullet lines under a '## ' or '### ' heading, excluding 'None'."""
    active = False
    for line in text.splitlines():
        if line.startswith("#"):
            active = line.lstrip("# ").strip() == heading
        elif active and line.startswith("- "):
            yield line
