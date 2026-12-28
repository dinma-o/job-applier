"""Fetch the Apps Script JSON feed, validate it strictly, and store events (own tables)."""
from __future__ import annotations

import json
import re
import sqlite3
import urllib.error
import urllib.parse
import urllib.request
from datetime import date, datetime, timedelta, timezone

from . import matcher, rules

SCHEMA_VERSION = 1
MAX_BYTES = 2_000_000
MAX_ITEMS = 2000
STALE_DAYS = 3
TIMEOUT = 30
TERMINAL = ("offer", "rejected")


class MailTrackError(Exception):
    kind = "error"


class HttpFetchError(MailTrackError):
    kind = "http_error"


class NotJsonError(MailTrackError):
    kind = "not_json"


class SchemaError(MailTrackError):
    kind = "schema_mismatch"


class StaleHeartbeatError(MailTrackError):
    kind = "stale_heartbeat"


def _redact(msg: str, token: str, url: str) -> str:
    for secret in (token, url):
        if secret:
            msg = msg.replace(secret, "***")
    return msg


def _clean(s: str) -> str:
    """Drop control chars and angle brackets so stored text cannot carry markup."""
    s = re.sub(r"[\x00-\x1f\x7f<>]", " ", s)
    return re.sub(r"\s+", " ", s).strip()


def _parse_ts(v: str) -> datetime:
    dt = datetime.fromisoformat(v.replace("Z", "+00:00"))
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


_ITEM_KEYS = {"id": 100, "received": 40, "domain": 100, "subject": 200, "snippet": 200}
_ID_RE = re.compile(r"^[A-Za-z0-9_.\-]{1,100}$")
_DOMAIN_RE = re.compile(r"^[A-Za-z0-9.\-]{1,100}$")


def validate(data: object, *, now: datetime | None = None, stale_days: int = STALE_DAYS) -> list[dict]:
    if not isinstance(data, dict):
        raise SchemaError("top level is not an object")
    if set(data) != {"version", "generated_at", "heartbeat", "items"}:
        raise SchemaError("unexpected or missing top-level keys")
    if data["version"] != SCHEMA_VERSION or isinstance(data["version"], bool):
        raise SchemaError(f"unsupported version {str(data['version'])[:20]!r}")
    for k in ("generated_at", "heartbeat"):
        if not isinstance(data[k], str) or len(data[k]) > 40:
            raise SchemaError(f"{k} must be a short string")
        try:
            _parse_ts(data[k])
        except ValueError:
            raise SchemaError(f"{k} is not an ISO timestamp")
    items = data["items"]
    if not isinstance(items, list) or len(items) > MAX_ITEMS:
        raise SchemaError("items must be a list of at most %d" % MAX_ITEMS)
    out = []
    for i, it in enumerate(items):
        if not isinstance(it, dict) or set(it) != set(_ITEM_KEYS):
            raise SchemaError(f"item {i}: wrong keys")
        for k, limit in _ITEM_KEYS.items():
            if not isinstance(it[k], str):
                raise SchemaError(f"item {i}: {k} must be a string")
            if len(it[k]) > limit:
                raise SchemaError(f"item {i}: {k} exceeds {limit} chars")
        if not _ID_RE.match(it["id"]):
            raise SchemaError(f"item {i}: bad id")
        if not _DOMAIN_RE.match(it["domain"]):
            raise SchemaError(f"item {i}: bad domain")
        if rules.parse_received(it["received"]) is None:
            raise SchemaError(f"item {i}: bad received date")
        out.append({k: (it[k] if k in ("id", "domain", "received") else _clean(it[k])) for k in _ITEM_KEYS})
    now = now or datetime.now(timezone.utc)
    if now - _parse_ts(data["heartbeat"]) > timedelta(days=stale_days):
        raise StaleHeartbeatError(
            f"heartbeat is older than {stale_days} days: the Apps Script daily trigger has stopped")
    return out


def fetch_items(url: str, token: str, opener=None, *, now: datetime | None = None,
                meta: dict | None = None) -> list[dict]:
    if not url or not token:
        raise HttpFetchError("MAILTRACK_URL / MAILTRACK_TOKEN not set")
    opener = opener or urllib.request.build_opener()  # default handlers follow redirects
    sep = "&" if "?" in url else "?"
    full = f"{url}{sep}{urllib.parse.urlencode({'t': token})}"
    req = urllib.request.Request(full, headers={"Accept": "application/json", "User-Agent": "job-applier-mailtrack"})
    try:
        resp = opener.open(req, timeout=TIMEOUT)
        body = resp.read(MAX_BYTES + 1)
    except urllib.error.HTTPError as e:
        raise HttpFetchError(f"HTTP {e.code} from tracker endpoint") from None
    except (urllib.error.URLError, OSError) as e:
        raise HttpFetchError(_redact(f"network error: {type(e).__name__}", token, url)) from None
    status = getattr(resp, "status", None) or (resp.getcode() if hasattr(resp, "getcode") else 200)
    if status >= 400:
        raise HttpFetchError(f"HTTP {status} from tracker endpoint")
    if len(body) > MAX_BYTES:
        raise SchemaError("response larger than 2 MB")
    text = body.decode("utf-8", errors="replace")
    try:
        data = json.loads(text)
    except ValueError:
        low = text[:2000].lower()
        if "<html" in low or "accounts.google.com" in low or "<!doctype" in low:
            raise NotJsonError("received an HTML page (probably a Google login page): "
                               "the web app deployment is broken or not set to 'Anyone'") from None
        raise NotJsonError("response is not JSON") from None
    if meta is not None and isinstance(data, dict):  # the caller may want the feed's own heartbeat
        meta["heartbeat"] = str(data.get("heartbeat", ""))[:40]
    return validate(data, now=now)


# ---------------------------------------------------------------- storage

DDL = """
CREATE TABLE IF NOT EXISTS mail_events (
    message_id TEXT PRIMARY KEY, type TEXT NOT NULL, company TEXT NOT NULL DEFAULT '',
    role TEXT NOT NULL DEFAULT '', received TEXT NOT NULL, deadline TEXT NOT NULL DEFAULT '',
    deadline_approx INTEGER NOT NULL DEFAULT 0, job_id TEXT, status TEXT NOT NULL DEFAULT '',
    matched_confidence REAL NOT NULL DEFAULT 0, sender_domain TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS mail_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL DEFAULT '');
"""
_STATUS_OF = {"offer": "offer", "rejection": "rejected", "interview": "interview",
              "assessment": "assessment", "applied": "applied", "unclassified": "unclassified"}
_STATUS_RANK = {"unclassified": 0, "applied": 1, "assessment": 2, "interview": 3, "rejected": 4, "offer": 5}


_MAIL_EVENT_COLUMNS = (("application_id", "TEXT"), ("needs_review", "INTEGER DEFAULT 0"), ("applied_at", "TEXT"),
                       ("subtype", "TEXT DEFAULT ''"), ("decision", "TEXT DEFAULT ''"), ("undo_info", "TEXT DEFAULT ''"))


def ensure_tables(conn: sqlite3.Connection) -> None:
    conn.executescript(DDL)
    have = {r[1] for r in conn.execute("PRAGMA table_info(mail_events)")}
    for col, ddl in _MAIL_EVENT_COLUMNS:
        if col not in have:
            conn.execute(f"ALTER TABLE mail_events ADD COLUMN {col} {ddl}")


def set_meta(conn, key: str, value: str) -> None:
    conn.execute("INSERT INTO mail_meta(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                 (key, str(value)[:300]))


def get_meta(conn) -> dict:
    ensure_tables(conn)
    return {k: v for k, v in conn.execute("SELECT key, value FROM mail_meta")}


def load_jobs(conn) -> list[dict]:
    try:
        rows = conn.execute("SELECT j.job_id, c.name, j.title FROM jobs j JOIN companies c "
                            "ON c.company_id = j.company_id").fetchall()
    except sqlite3.Error:
        return []
    return [{"job_id": r[0], "company": r[1], "title": r[2]} for r in rows]


def _group_key(mid, comp, job, aliases=None) -> str:
    return f"job:{job}" if job else f"co:{matcher.normalise_company(comp, aliases) or mid}"


def _recompute(conn, aliases=None) -> None:
    """Status never downgrades; offer/rejected are terminal. Groups: job_id, else normalised company."""
    rows = conn.execute("SELECT message_id, type, company, job_id FROM mail_events "
                        "ORDER BY received, message_id").fetchall()
    groups: dict[str, str] = {}
    for mid, typ, comp, job in rows:
        key = _group_key(mid, comp, job, aliases)
        cur = groups.get(key, "")
        new = _STATUS_OF.get(typ, "unclassified")
        if cur in TERMINAL:
            eff = cur
        elif not cur or _STATUS_RANK[new] > _STATUS_RANK[cur]:
            eff = new
        else:
            eff = cur
        groups[key] = eff
        conn.execute("UPDATE mail_events SET status=? WHERE message_id=?", (eff, mid))


def store(conn: sqlite3.Connection, items: list[dict], *, jobs: list[dict] | None = None,
          aliases: dict[str, str] | None = None, now: datetime | None = None) -> dict:
    ensure_tables(conn)
    jobs = load_jobs(conn) if jobs is None else jobs
    inserted = matched = 0
    for it in sorted(items, key=lambda x: (x["received"], x["id"])):
        a = rules.analyse(it["subject"], it["snippet"], it["domain"], it["received"])
        m = matcher.match(a["company"], a["role"], jobs, aliases)
        job_id = m["job_id"] if m["result"] == "match" else None
        cur = conn.execute(
            "INSERT OR IGNORE INTO mail_events(message_id,type,company,role,received,deadline,deadline_approx,"
            "job_id,status,matched_confidence,sender_domain) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            (it["id"], a["type"], rules.cap(a["company"]), rules.cap(a["role"]), it["received"], a["deadline"],
             int(a["deadline_approx"]), job_id, _STATUS_OF[a["type"]], m["confidence"], it["domain"]))
        if cur.rowcount:
            inserted += 1
            matched += 1 if job_id else 0
    _recompute(conn, aliases)
    set_meta(conn, "last_sync_at", (now or datetime.now(timezone.utc)).isoformat(timespec="seconds"))
    set_meta(conn, "last_sync_status", "ok")
    set_meta(conn, "last_error", "")
    conn.commit()
    return {"inserted": inserted, "skipped": len(items) - inserted, "matched": matched,
            "unmatched": inserted - matched}


def record_failure(conn, err: MailTrackError, now: datetime | None = None) -> None:
    ensure_tables(conn)
    set_meta(conn, "last_sync_at", (now or datetime.now(timezone.utc)).isoformat(timespec="seconds"))
    set_meta(conn, "last_sync_status", err.kind)
    set_meta(conn, "last_error", str(err)[:300])
    conn.commit()


def set_match(conn, message_id: str, job_id: str, aliases=None) -> bool:
    ensure_tables(conn)
    cur = conn.execute("UPDATE mail_events SET job_id=?, matched_confidence=1.0 WHERE message_id=?",
                       (job_id, message_id))
    _recompute(conn, aliases)
    conn.commit()
    return cur.rowcount > 0


def _rows(conn, sql, args=()):
    cur = conn.execute(sql, args)
    cols = [c[0] for c in cur.description]
    return [dict(zip(cols, r)) for r in cur.fetchall()]


def summary(conn, today: date | None = None) -> dict:
    ensure_tables(conn)
    today = today or date.today()
    t = today.isoformat()
    live = "status NOT IN ('offer','rejected')"
    final: dict[str, str] = {}
    for mid, comp, job, st in conn.execute(
            "SELECT message_id, company, job_id, status FROM mail_events ORDER BY received, message_id"):
        final[_group_key(mid, comp, job)] = st
    applied = [r for r in _rows(conn, "SELECT * FROM mail_events WHERE type='applied' ORDER BY received")
               if final.get(_group_key(r["message_id"], r["company"], r["job_id"])) == "applied"]
    for r in applied:
        d = rules.parse_received(r["received"])
        r["age_days"] = (today - d).days if d else None
    meta = get_meta(conn)
    return {
        "assessments": _rows(conn, f"SELECT * FROM mail_events WHERE type='assessment' AND deadline!='' "
                                   f"AND deadline>=? AND {live} ORDER BY deadline", (t,)),
        "interviews": _rows(conn, f"SELECT * FROM mail_events WHERE type='interview' AND {live} "
                                  f"ORDER BY received DESC"),
        "awaiting": sorted(applied, key=lambda r: -(r["age_days"] or 0)),
        "rejections": _rows(conn, "SELECT * FROM mail_events WHERE type='rejection' ORDER BY received DESC"),
        "unmatched": _rows(conn, "SELECT * FROM mail_events WHERE job_id IS NULL ORDER BY received DESC"),
        "last_sync": {"at": meta.get("last_sync_at", ""), "status": meta.get("last_sync_status", "never"),
                      "error": meta.get("last_error", "")},
    }
