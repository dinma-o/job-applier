"""Mail events -> applications: link, classify into suggestions, auto-confirm 'applied', confirm / dismiss / undo.

Representation: a confirming mail is an ``application_events`` row (source 'mail', to_status 'applied', note
'confirmed by email', mail_message_id set). ``mail_events.decision`` tracks each event:
'' (not processed), 'auto' (applied, done), 'pending' (suggestion waiting for the owner), 'confirmed', 'dismissed',
'undone', 'skipped' (would downgrade or the application is closed). Only 'applied' mail ever acts by itself.
Nothing here opens .env: "configured" means MAILTRACK_URL is present in the environment.
"""
from __future__ import annotations

import hashlib
import json
import os
import threading
from dataclasses import replace
from datetime import date, datetime, timezone

from ..app_events import record_event
from ..models import AppStatus
from ..tracker import mark_applied, update_status
from . import matcher, sync

_TARGET = {"rejection": AppStatus.REJECTED, "interview": AppStatus.INTERVIEW,
           "assessment": AppStatus.ASSESSMENT, "offer": AppStatus.OFFER}
_RANK = {"draft": 0, "applied": 1, "ghosted": 1, "screen": 2, "assessment": 2, "interview": 3, "rejected": 4,
         "offer": 5, "withdrawn": 5}
_CLOSED = ("offer", "rejected", "withdrawn")
_WORDS = {"rejected": "Closed (Employer said no)", "interview": "Interview", "assessment": "Online test",
          "offer": "Offer"}
_LOCK = threading.Lock()


def configured(env=None) -> bool:
    return bool((env if env is not None else os.environ).get("MAILTRACK_URL"))


def _ready(db) -> bool:
    """mail_events exists with the apply columns (otherwise nothing was ever synced)."""
    cols = {r[1] for r in db.conn.execute("PRAGMA table_info(mail_events)")}
    return "decision" in cols


def app_ref(application_id: str) -> str:
    return hashlib.sha1(application_id.encode()).hexdigest()[:8]


def _blocked(cur: str, target: AppStatus) -> bool:
    return cur in _CLOSED or _RANK.get(target.value, 0) <= _RANK.get(cur, 0)


# ------------------------------------------------------------------ linking

def link_events(db, aliases=None) -> dict:
    """Set application_id for unlinked, unprocessed events. Ambiguous -> needs_review=1."""
    sync.ensure_tables(db.conn)
    apps = db.list_applications()
    jobs = [{"job_id": a.application_id, "company": a.company, "title": a.role} for a in apps]
    by_id = {a.application_id: a for a in apps}
    picked = {r["job_id"] for r in db.list_selections()}
    linked = review = 0
    rows = db.conn.execute("SELECT message_id,type,company,role,received,job_id FROM mail_events "
                           "WHERE application_id IS NULL AND decision='' ORDER BY received, message_id").fetchall()
    for mid, typ, comp, role, received, job_id in rows:
        day = received[:10]
        cand = [j for j in jobs if not by_id[j["job_id"]].date_applied or by_id[j["job_id"]].date_applied[:10] <= day]
        m = matcher.match(comp, role, cand, aliases)
        aid, flag = None, 0
        if m["result"] == "match":
            aid = m["job_id"]
        elif m["result"] == "ambiguous":
            flag = 1
        if aid is None and job_id:
            if job_id in by_id:
                aid = job_id
            elif typ == "applied" and job_id in picked:
                aid = mark_applied(db, job_id, date=day, source="mail").application_id
                by_id[aid] = db.get_application(aid)
                db.conn.execute("UPDATE mail_events SET undo_info=? WHERE message_id=?",
                                (json.dumps({"created": True, "prev": "draft"}), mid))
        if aid:
            db.conn.execute("UPDATE mail_events SET application_id=?, needs_review=0 WHERE message_id=?", (aid, mid))
            linked += 1
        elif flag:
            db.conn.execute("UPDATE mail_events SET needs_review=1 WHERE message_id=?", (mid,))
            review += 1
    db.conn.commit()
    return {"linked": linked, "ambiguous": review}


def _info(row_info: str) -> dict:
    try:
        d = json.loads(row_info or "{}")
        return d if isinstance(d, dict) else {}
    except ValueError:
        return {}


# ------------------------------------------------------------------ apply

def apply_events(db) -> dict:
    """Idempotent: only events with decision '' and a linked application are touched."""
    sync.ensure_tables(db.conn)
    auto = pending = skipped = 0
    rows = db.conn.execute("SELECT message_id,type,application_id,received,undo_info FROM mail_events "
                           "WHERE application_id IS NOT NULL AND decision='' ORDER BY received, message_id").fetchall()
    for mid, typ, aid, received, undo in rows:
        app = db.get_application(aid)
        if app is None:
            continue
        if typ == "applied":
            info = _info(undo)
            info.setdefault("prev", app.status.value)
            if app.status == AppStatus.DRAFT:
                db.upsert_application(replace(app, status=AppStatus.APPLIED, date_applied=app.date_applied or received[:10]))
                info["moved"] = True
            info["event_id"] = record_event(db, aid, AppStatus.APPLIED, from_status=app.status.value, source="mail",
                                            note="confirmed by email", mail_message_id=mid)
            db.conn.execute("UPDATE mail_events SET decision='auto', needs_review=0, undo_info=? WHERE message_id=?",
                            (json.dumps(info), mid))
            auto += 1
        elif typ in _TARGET:
            if _blocked(app.status.value, _TARGET[typ]):
                db.conn.execute("UPDATE mail_events SET decision='skipped', needs_review=0 WHERE message_id=?", (mid,))
                skipped += 1
            else:
                db.conn.execute("UPDATE mail_events SET decision='pending', needs_review=1 WHERE message_id=?", (mid,))
                pending += 1
        else:
            db.conn.execute("UPDATE mail_events SET decision='skipped', needs_review=0 WHERE message_id=?", (mid,))
    db.conn.commit()
    return {"auto": auto, "pending": pending, "skipped": skipped}


def _event(db, message_id: str):
    if not _ready(db):
        return None
    r = db.conn.execute("SELECT message_id,type,application_id,deadline,deadline_approx,company,role,decision,undo_info "
                        "FROM mail_events WHERE message_id=?", (message_id,)).fetchone()
    return dict(zip(("message_id", "type", "application_id", "deadline", "approx", "company", "role", "decision",
                     "undo_info"), r)) if r else None


def confirm(db, message_id: str, *, followup_days: int = 7, today: str | None = None) -> dict:
    ev = _event(db, message_id)
    if not ev or ev["decision"] != "pending" or not ev["application_id"]:
        return {"ok": False, "message": "That email is not waiting for you anymore. Reload the page."}
    app = db.get_application(ev["application_id"])
    target = _TARGET.get(ev["type"])
    if app is None or target is None:
        return {"ok": False, "message": "That application is not there anymore."}
    if _blocked(app.status.value, target):  # never downgrade
        db.conn.execute("UPDATE mail_events SET decision='skipped', needs_review=0 WHERE message_id=?", (message_id,))
        db.conn.commit()
        return {"ok": False, "message": "The application is already at or past that stage. Nothing was changed."}
    info = {"prev": app.status.value, "next_action": app.next_action, "next_action_date": app.next_action_date}
    last = db.conn.execute("SELECT COALESCE(MAX(id),0) FROM application_events").fetchone()[0]
    if target.value in _CLOSED:
        update_status(db, app.application_id, target, next_action="", next_action_date="", source="mail")
    else:
        base = date.fromisoformat(today) if today else date.today()
        update_status(db, app.application_id, target, source="mail")
        _ = base, followup_days  # a stage after Applied keeps the existing follow-up
    row = db.conn.execute("SELECT id FROM application_events WHERE id>? AND application_id=? ORDER BY id DESC LIMIT 1",
                          (last, app.application_id)).fetchone()
    if row:
        info["event_id"] = row[0]
        db.conn.execute("UPDATE application_events SET mail_message_id=?, note='confirmed from email' WHERE id=?",
                        (message_id, row[0]))
    if ev["type"] == "assessment" and ev["deadline"]:
        cur = db.conn.execute(
            "INSERT INTO calendar_events(application_id,job_id,kind,title,starts_at,all_day,approx,source,mail_message_id) "
            "VALUES(?,?,?,?,?,1,?,'mail',?)",
            (app.application_id, app.job_id, "assessment", f"Online test: {app.company}"[:120], ev["deadline"],
             int(ev["approx"] or 0), message_id))
        info["cal"] = cur.lastrowid
    db.conn.execute("UPDATE mail_events SET decision='confirmed', needs_review=0, undo_info=? WHERE message_id=?",
                    (json.dumps(info), message_id))
    db.conn.commit()
    return {"ok": True, "message": f"Moved to {_WORDS.get(target.value, target.value)}.", "stage": target.value}


def dismiss(db, message_id: str) -> dict:
    ev = _event(db, message_id)
    if not ev or ev["decision"] != "pending":
        return {"ok": False, "message": "That email is not waiting for you anymore. Reload the page."}
    db.conn.execute("UPDATE mail_events SET decision='dismissed', needs_review=0 WHERE message_id=?", (message_id,))
    db.conn.commit()
    return {"ok": True, "message": "Left as it was."}


def undo(db, message_id: str) -> dict:
    """Revert an auto-confirm, a confirmed move or a dismissal."""
    ev = _event(db, message_id)
    if not ev or ev["decision"] not in ("auto", "confirmed", "dismissed"):
        return {"ok": False, "message": "There is nothing to undo for that email."}
    info = _info(ev["undo_info"])
    aid = ev["application_id"]
    if ev["decision"] == "dismissed":
        db.conn.execute("UPDATE mail_events SET decision='pending', needs_review=1 WHERE message_id=?", (message_id,))
        db.conn.commit()
        return {"ok": True, "message": "Back on your list."}
    if info.get("event_id"):
        db.conn.execute("UPDATE application_events SET undone=1 WHERE id=?", (info["event_id"],))
    if info.get("cal"):
        db.conn.execute("DELETE FROM calendar_events WHERE id=?", (info["cal"],))
    prev = info.get("prev")
    if prev and (info.get("moved") or ev["decision"] == "confirmed"):
        db.conn.execute("UPDATE applications SET status=?, next_action=?, next_action_date=?, closed_at=NULL "
                        "WHERE application_id=?", (prev, info.get("next_action", ""), info.get("next_action_date", ""), aid))
    db.conn.execute("UPDATE mail_events SET decision='undone', needs_review=0 WHERE message_id=?", (message_id,))
    db.conn.commit()
    return {"ok": True, "message": "Undone."}


# ------------------------------------------------------------------ sync

def run_sync(db, env=None, opener=None, now: datetime | None = None) -> dict:
    """Fetch + store + link + apply. Never raises for tracker problems; records the heartbeat and status."""
    env = env if env is not None else os.environ
    url, token = env.get("MAILTRACK_URL", ""), env.get("MAILTRACK_TOKEN", "")
    if not url or not token:
        return {"ok": False, "message": "Email is not set up yet."}
    sync.ensure_tables(db.conn)
    meta: dict = {}
    try:
        items = sync.fetch_items(url, token, opener, now=now, meta=meta)
    except sync.MailTrackError as e:
        sync.record_failure(db.conn, e, now)
        return {"ok": False, "message": sync._redact(str(e), token, url)}
    r = sync.store(db.conn, items, now=now)
    sync.set_meta(db.conn, "last_item_count", str(len(items)))
    sync.set_meta(db.conn, "heartbeat", meta.get("heartbeat", ""))
    db.conn.commit()
    lk = link_events(db)
    ap = apply_events(db)
    return {"ok": True, "message": "Synced.", "items": len(items), "new": r["inserted"], **lk, **ap}


def start_sync(db_factory, env=None, opener=None) -> tuple[bool, str]:
    """Run run_sync in a background thread; returns at once. One at a time."""
    env = dict(env if env is not None else os.environ)
    if not configured(env):
        return False, "Email is not set up yet."
    if not _LOCK.acquire(blocking=False):
        return False, "A sync is already running."

    def work():
        db = None
        try:
            db = db_factory()
            run_sync(db, env, opener)
        except Exception:  # noqa: BLE001 - a sync must never take the app down
            pass
        finally:
            if db is not None:
                db.close()
            _LOCK.release()

    threading.Thread(target=work, daemon=True, name="mail-sync").start()
    return True, "Sync started. Reload in a moment."


def syncing() -> bool:
    return _LOCK.locked()


# ------------------------------------------------------------------ helpers for the pages

def email_rows(db) -> list[dict]:
    """Needs you 'Email asks you': pending suggestions on linked applications."""
    if not _ready(db):
        return []
    out = []
    for mid, typ, aid, deadline, approx in db.conn.execute(
            "SELECT message_id,type,application_id,deadline,deadline_approx FROM mail_events "
            "WHERE decision='pending' AND application_id IS NOT NULL ORDER BY received DESC, message_id"):
        app = db.get_application(aid)
        if app is None or typ not in _TARGET:
            continue
        what = {"rejection": "Email says: employer said no", "interview": "Email says: interview invite",
                "assessment": "Email says: online test" + (f" due {deadline}{' (about)' if approx else ''}" if deadline else ""),
                "offer": "Email says: offer"}[typ]
        out.append({"ref": app_ref(aid), "company": app.company, "title": app.role, "kind": "move", "message_id": mid,
                    "text": f"{what}. Move to {_WORDS[_TARGET[typ].value]}?"})
    return out


def inbox_summary(db, env=None) -> dict | None:
    if not configured(env):
        return None
    base = {"invites": 0, "tests": 0, "rejections": 0, "offers": 0, "to_confirm": 0, "unmatched": 0}
    if not _ready(db):
        return base
    q = lambda sql: db.conn.execute(sql).fetchone()[0]  # noqa: E731
    live = "decision NOT IN ('dismissed','undone')"
    base.update(invites=q(f"SELECT COUNT(*) FROM mail_events WHERE type='interview' AND {live}"),
                tests=q(f"SELECT COUNT(*) FROM mail_events WHERE type='assessment' AND {live}"),
                rejections=q(f"SELECT COUNT(*) FROM mail_events WHERE type='rejection' AND {live}"),
                offers=q(f"SELECT COUNT(*) FROM mail_events WHERE type='offer' AND {live}"),
                to_confirm=q("SELECT COUNT(*) FROM mail_events WHERE decision='pending' AND application_id IS NOT NULL"),
                unmatched=q("SELECT COUNT(*) FROM mail_events WHERE application_id IS NULL AND type!='unclassified'"))
    return base


SETUP_STEPS = ("In Gmail, make a label named jobtrack and filter your job mail into it.",
               "In Google Apps Script, paste mailtrack/apps_script/Code.gs, set the TOKEN script property and deploy it "
               "as a web app (see mailtrack/apps_script/README.md).",
               "Put MAILTRACK_URL and MAILTRACK_TOKEN in the environment of this app, then restart it.")


def _age(iso: str, now: datetime) -> str:
    try:
        dt = datetime.fromisoformat(iso.replace("Z", "+00:00"))
    except ValueError:
        return ""
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    hours = int((now - dt).total_seconds() // 3600)
    return "under an hour ago" if hours < 1 else f"{hours} hours ago" if hours < 48 else f"{hours // 24} days ago"


def _hours(iso: str, now: datetime):
    try:
        dt = datetime.fromisoformat(iso.replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return (now - dt).total_seconds() / 3600


def email_status(settings, db, env=None, now: datetime | None = None) -> dict:
    """Settings > Email. Env presence only; never the values."""
    env = env if env is not None else os.environ
    now = now or datetime.now(timezone.utc)
    if not configured(env):
        return {"configured": False, "steps": list(SETUP_STEPS)}
    meta = sync.get_meta(db.conn)
    unmatched = db.conn.execute("SELECT COUNT(*) FROM mail_events WHERE application_id IS NULL AND type!='unclassified'"
                                ).fetchone()[0] if _ready(db) else 0
    return {"configured": True, "token_set": bool(env.get("MAILTRACK_TOKEN")),
            "last_sync": meta.get("last_sync_at", ""), "last_sync_age": _age(meta.get("last_sync_at", ""), now),
            "status": meta.get("last_sync_status", "never"), "error": meta.get("last_error", ""),
            "heartbeat": meta.get("heartbeat", ""), "heartbeat_age": _age(meta.get("heartbeat", ""), now),
            "heartbeat_age_hours": _hours(meta.get("heartbeat", ""), now),
            "items": int(meta.get("last_item_count", "0") or 0), "unmatched": unmatched, "syncing": syncing(),
            "steps": []}


def confirmation(db, application_id: str, env=None, today: date | None = None) -> str | None:
    """'confirmed' (a confirming mail), 'none_after_2d' (sent over 2 days ago, nothing yet) or None."""
    if not _ready(db):
        return "none_after_2d" if _late(db, application_id, env, today) else None
    ok = db.conn.execute("SELECT 1 FROM application_events WHERE application_id=? AND source='mail' AND to_status='applied' "
                         "AND undone=0 LIMIT 1", (application_id,)).fetchone()
    if ok:
        return "confirmed"
    return "none_after_2d" if _late(db, application_id, env, today) else None


def _late(db, application_id, env, today) -> bool:
    if not configured(env):
        return False
    app = db.get_application(application_id)
    if app is None or app.status == AppStatus.DRAFT or not app.date_applied:
        return False
    try:
        return (( today or date.today()) - date.fromisoformat(app.date_applied[:10])).days > 2
    except ValueError:
        return False


_SUGGEST = {"rejection": "employer said no", "interview": "interview invite", "assessment": "online test",
            "offer": "offer"}


def annotate(db, rows: list[dict], env=None, today: date | None = None) -> None:
    """Set the Sent-list flags on outcome rows (keys id, key): confirmed_by_email, email_configured, no_confirmation,
    email_suggestion (plain words) and email_message_id. Four queries however many rows."""
    cfg = configured(env)
    for r in rows:
        r["email_configured"] = cfg
    if not cfg or not rows or not _ready(db):
        for r in rows:
            r["confirmed_by_email"] = r["no_confirmation"] = False
        return
    ok = {x[0] for x in db.conn.execute("SELECT DISTINCT application_id FROM application_events WHERE source='mail' "
                                        "AND to_status='applied' AND undone=0")}
    sug = {}
    for aid, typ, mid in db.conn.execute("SELECT application_id,type,message_id FROM mail_events WHERE decision='pending' "
                                         "AND application_id IS NOT NULL ORDER BY received"):
        if typ in _SUGGEST:
            sug[aid] = (_SUGGEST[typ], mid)
    for r in rows:
        r["confirmed_by_email"] = r["id"] in ok
        r["no_confirmation"] = (not r["confirmed_by_email"]) and r.get("key") == "applied" and _late(db, r["id"], env, today)
        if r["id"] in sug:
            r["email_suggestion"], r["email_message_id"] = sug[r["id"]]
