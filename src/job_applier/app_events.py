"""Application events: one row per status change of an application, plus manual capture.

``application_events`` is the history behind the Applications page, Insights and the mail integration.
Writing an event also stamps ``applications.last_event_at`` (and ``closed_at`` for a closed status).
"""

from __future__ import annotations

import hashlib
from datetime import date, datetime, timezone

from .db import Database
from .models import AppStatus, Application

CLOSED_STATUSES = (AppStatus.REJECTED.value, AppStatus.WITHDRAWN.value, AppStatus.GHOSTED.value)
SOURCES = ("web", "mail", "cli", "auto", "manual")


def _now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def record_event(db: Database, application_id: str, to_status: str, *, from_status: str | None = None,
                 source: str, note: str = "", mail_message_id: str | None = None, at: str | None = None) -> int:
    """Append an event and update the application's last_event_at / closed_at. Returns the event id."""
    to_status = getattr(to_status, "value", to_status)
    from_status = getattr(from_status, "value", from_status)
    at = at or _now()
    cur = db.conn.execute(
        "INSERT INTO application_events(application_id, at, from_status, to_status, source, mail_message_id, note) "
        "VALUES(?,?,?,?,?,?,?)", (application_id, at, from_status, to_status, source, mail_message_id, note or ""))
    closed = at if to_status in CLOSED_STATUSES else None
    db.conn.execute("UPDATE applications SET last_event_at = ?, closed_at = ? WHERE application_id = ?",
                    (at, closed, application_id))
    db.conn.commit()
    return int(cur.lastrowid)


def list_events(db: Database, application_id: str, *, include_undone: bool = True) -> list[dict]:
    sql = "SELECT * FROM application_events WHERE application_id = ?"
    if not include_undone:
        sql += " AND undone = 0"
    return [dict(r) for r in db.conn.execute(sql + " ORDER BY at, id", (application_id,))]


def backfill(db: Database) -> int:
    """Seed one 'auto' event per non-draft application that has none (at = date applied). Idempotent. It runs at
    the end of Database._migrate, so every open does one anti-join and writes nothing once seeded."""
    rows = db.conn.execute(
        "SELECT application_id, status, date_applied FROM applications a WHERE status != 'draft' AND NOT EXISTS "
        "(SELECT 1 FROM application_events e WHERE e.application_id = a.application_id)").fetchall()
    for r in rows:
        at = r["date_applied"] or _now()
        closed = at if r["status"] in CLOSED_STATUSES else None
        db.conn.execute("INSERT INTO application_events(application_id, at, from_status, to_status, source, note) "
                        "VALUES(?,?,?,?, 'auto', 'backfilled')", (r["application_id"], at, None, r["status"]))
        db.conn.execute("UPDATE applications SET last_event_at = ?, closed_at = COALESCE(closed_at, ?) "
                        "WHERE application_id = ?", (at, closed, r["application_id"]))
    if rows:
        db.conn.commit()
    return len(rows)


def add_manual_application(db: Database, company: str, title: str, url: str = "", date_applied: str | None = None,
                           status: str = "applied") -> Application:
    """Capture an application made outside the tool. No job row is needed (applications has no foreign key to
    jobs): application_id = job_id = 'manual-<10 hex>'. Sets applications.source = 'manual' and writes one
    'manual' event dated date_applied (default today, YYYY-MM-DD). Raises ValueError on a blank company/title,
    a bad date or an unknown status."""
    company, title = (company or "").strip(), (title or "").strip()
    if not company or not title:
        raise ValueError("company and title are required")
    day = date_applied or date.today().isoformat()
    date.fromisoformat(day)  # ValueError on a bad date
    st = AppStatus(getattr(status, "value", status))
    if st == AppStatus.DRAFT:
        raise ValueError("a manual application cannot be a draft")
    seed = f"{company}|{title}|{url}|{day}|{_now()}|{db.conn.execute('SELECT COUNT(*) FROM applications').fetchone()[0]}"
    app_id = "manual-" + hashlib.sha1(seed.encode()).hexdigest()[:10]
    app = Application(application_id=app_id, job_id=app_id, company=company, role=title, url=url.strip(),
                      date_applied=day, status=st)
    db.upsert_application(app)
    db.conn.execute("UPDATE applications SET source = 'manual' WHERE application_id = ?", (app_id,))
    record_event(db, app_id, st.value, source="manual", note="added by hand", at=day)
    return app
