"""Small read-only query functions behind the Board's "This week" section. Each one takes plain data (rows or a
Database) and an explicit ``now`` / ``today`` so it is easy to test. Nothing here writes."""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone

from .. import dashboard
from ..db import Database
from ..models import AppStatus

WEEKDAYS = "SMTWTFS"  # Sunday first, like the design


def _local_day(iso: str) -> date | None:
    t = dashboard._parse(iso or "")
    return t.astimezone().date() if t is not None else None


def first_seen_counts(rows: list[dict]) -> dict[date, int]:
    """New roles per local day, from each counted role's first-seen time. ``rows`` are dashboard role dicts."""
    out: dict[date, int] = {}
    for r in rows:
        d = _local_day(getattr(r.get("state"), "first_seen", "") or "")
        if d is not None:
            out[d] = out.get(d, 0) + 1
    return out


def week_start(today: date) -> date:
    """The Sunday on or before ``today``."""
    return today - timedelta(days=(today.weekday() + 1) % 7)


def week_compare(per_day: dict[date, int], today: date) -> dict:
    """This week (Sunday to today) against last week, same weekdays. ``days`` always has 7 entries; days after
    today have ``this`` None."""
    start = week_start(today)
    days = []
    for i in range(7):
        d = start + timedelta(days=i)
        last = d - timedelta(days=7)
        days.append({"date": d.isoformat(), "letter": WEEKDAYS[i], "num": d.day, "today": d == today,
                     "this": per_day.get(d, 0) if d <= today else None, "last": per_day.get(last, 0)})
    this_total = sum(x["this"] or 0 for x in days)
    last_total = sum(per_day.get(start - timedelta(days=7) + timedelta(days=i), 0) for i in range(7))
    return {"days": days, "today_n": per_day.get(today, 0), "this_total": this_total, "last_total": last_total}


def heat_grid(per_day: dict[date, int], applied: set[date], today: date, weeks: int = 5) -> list[dict]:
    """``weeks`` rows of 7 cells (Sunday first), the last row holding today. ``level`` is 0..4 for the colour step."""
    first = week_start(today) - timedelta(days=7 * (weeks - 1))
    peak = max([per_day.get(first + timedelta(days=i), 0) for i in range(7 * weeks)] + [1])
    out = []
    for w in range(weeks):
        cells = []
        for i in range(7):
            d = first + timedelta(days=7 * w + i)
            n = per_day.get(d, 0)
            level = 0 if n == 0 else min(4, 1 + (3 * (n - 1)) // max(1, peak - 1)) if peak > 1 else 1
            cells.append({"date": d.isoformat(), "num": d.day, "n": n, "level": level, "applied": d in applied,
                          "future": d > today, "today": d == today})
        out.append({"label": f"{first + timedelta(days=7 * w):%b} {(first + timedelta(days=7 * w)).day}", "cells": cells})
    return out


def applied_days(db: Database) -> set[date]:
    """Local dates on which an application was sent."""
    out = set()
    for r in db.conn.execute("SELECT date_applied FROM applications WHERE status != 'draft' AND date_applied != ''"):
        try:
            out.add(date.fromisoformat(str(r["date_applied"])[:10]))
        except ValueError:
            continue
    return out


STAGE_GROUPS = (("applied", "Sent", (AppStatus.APPLIED,)), ("assessment", "Online test", (AppStatus.ASSESSMENT,)),
                ("interview", "Interview", (AppStatus.SCREEN, AppStatus.INTERVIEW)), ("offer", "Offer", (AppStatus.OFFER,)))


def after_apply_counts(apps: list) -> list[dict]:
    """The four live stages after you apply, from ``db.list_applications()``: [{key, label, n}]."""
    return [{"key": k, "label": label, "n": sum(1 for a in apps if a.status in sts)} for k, label, sts in STAGE_GROUPS]


def followups_due(apps: list, today: date, limit: int = 4, horizon_days: int = 7) -> list[dict]:
    """Open applications with a follow-up date on or before ``today + horizon_days``, soonest first."""
    closed = (AppStatus.OFFER, AppStatus.REJECTED, AppStatus.WITHDRAWN, AppStatus.GHOSTED, AppStatus.DRAFT)
    out = []
    for a in apps:
        if a.status in closed or not a.next_action_date:
            continue
        try:
            d = date.fromisoformat(a.next_action_date[:10])
        except ValueError:
            continue
        if d <= today + timedelta(days=horizon_days):
            out.append({"company": a.company, "role": a.role, "date": d.isoformat(), "overdue": d < today,
                        "sent": a.date_applied, "note": a.next_action or "Follow up"})
    out.sort(key=lambda x: (x["date"], x["company"].lower()))
    return out[:limit]


def filtered_out_today(db: Database, now: datetime | None = None) -> int:
    """Open roles first seen today (local time) that the rules turned away for their title (the ones Rescue can fix)."""
    now = (now or datetime.now(timezone.utc)).astimezone()
    start = now.replace(hour=0, minute=0, second=0, microsecond=0).astimezone(timezone.utc).isoformat()
    try:
        r = db.conn.execute("SELECT COUNT(*) FROM jobs WHERE is_open = 1 AND stage = 'filtered_out' AND first_seen >= ? "
                            "AND filter_code IN ('TITLE_NOT_INCLUDED','TITLE_EXCLUDED','NOT_TECHNICAL')", (start,)).fetchone()
        return int(r[0])
    except Exception:  # noqa: BLE001 - a count never breaks the Board
        return 0


def last_days(per_day: dict[date, int], today: date, n: int = 7) -> list[dict]:
    """The ``n`` days ending today (oldest first): [{date, label, n, today}]. Home's New roles bars."""
    out = []
    for i in range(n - 1, -1, -1):
        d = today - timedelta(days=i)
        out.append({"date": d.isoformat(), "label": f"{d:%a}", "n": per_day.get(d, 0), "today": d == today})
    return out


def month_weeks(year: int, month: int) -> list[list[date]]:
    """Weeks (Monday first) of full 7-date rows covering the month, with the neighbouring months' dates at the edges."""
    import calendar
    return [list(w) for w in calendar.Calendar(0).monthdatescalendar(year, month)]


def shift_month(year: int, month: int, by: int) -> tuple[int, int]:
    i = year * 12 + (month - 1) + by
    return i // 12, i % 12 + 1


def applied_progress(sent_dates: list[date], today: date, target: int) -> dict:
    """Home's Applied tile from the dates applications were sent: today's count, this week's (Monday to today) against
    ``target``, and the streak of consecutive days with a sent application (counted back from today, or from yesterday
    when nothing has gone out yet today)."""
    per: dict[date, int] = {}
    for d in sent_dates:
        per[d] = per.get(d, 0) + 1
    monday = today - timedelta(days=today.weekday())
    week = sum(n for d, n in per.items() if monday <= d <= today)
    day = today if per.get(today) else today - timedelta(days=1)
    streak = 0
    while per.get(day):
        streak += 1
        day -= timedelta(days=1)
    return {"today": per.get(today, 0), "week": week, "target": max(0, int(target or 0)), "streak": streak}
