"""CLI helpers (to be registered in cli.py). Return printable text; never print the token or full URL."""
from __future__ import annotations

from . import sync


def _conn(db):
    return getattr(db, "conn", db)


def cmd_track_sync(db, env: dict, opener=None, now=None) -> str:
    conn = _conn(db)
    url, token = env.get("MAILTRACK_URL", ""), env.get("MAILTRACK_TOKEN", "")
    if not url or not token:
        return "mailtrack: MAILTRACK_URL and MAILTRACK_TOKEN must be set in the environment (.env)."
    try:
        items = sync.fetch_items(url, token, opener, now=now)
    except sync.MailTrackError as e:
        sync.record_failure(conn, e, now)
        return f"mailtrack sync FAILED [{e.kind}]: {sync._redact(str(e), token, url)}"
    r = sync.store(conn, items, now=now)
    return (f"mailtrack sync ok: {len(items)} items, {r['inserted']} new, {r['skipped']} already known, "
            f"{r['matched']} matched to jobs, {r['unmatched']} need review")


def cmd_track_review(db) -> str:
    s = sync.summary(_conn(db))
    lines = [f"Last sync: {s['last_sync']['status']} at {s['last_sync']['at'] or 'never'}"]
    if s["last_sync"]["error"]:
        lines.append(f"  error: {s['last_sync']['error']}")
    if not s["unmatched"]:
        lines.append("No unmatched mail events.")
    else:
        lines.append(f"{len(s['unmatched'])} unmatched event(s) (use: track-match <message_id> <job_id>):")
        for r in s["unmatched"]:
            lines.append(f"  {r['message_id']}  {r['received'][:10]}  {r['type']:<12} "
                         f"{r['company'] or '?'} / {r['role'] or '?'}  [{r['sender_domain']}]")
    return "\n".join(lines)


def cmd_track_match(db, message_id: str, job_id: str) -> str:
    ok = sync.set_match(_conn(db), message_id, job_id)
    return (f"mailtrack: linked {message_id} to job {job_id}" if ok
            else f"mailtrack: no such message id {message_id}")
