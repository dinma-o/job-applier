"""Insights data layer: every number the Insights page (and Home, for the moved panels) shows. Read-only queries
over the database, no HTML. Each ``data_*`` function takes a Database plus explicit dates so it is easy to test."""

from __future__ import annotations

import json
import statistics
from datetime import date, datetime, timedelta, timezone

from .. import dashboard, skills
from ..db import Database
from ..models import AppStatus
from . import board, outcomes, stats

POOL = "j.is_open = 1 AND j.stage IN ('passed_filter', 'scored', 'shortlisted')"
MIN_SCORED = 20          # skills panel: need this many scored roles
MIN_RATE_SENT = 30       # response rates show from here
MIN_ADVICE_ROLES = 5     # a "learn X" or "unlock" line needs at least this many roles behind it
ADVICE_GROUPS = ("language", "framework", "cloud", "data", "tools")  # topics and domains (Security, Compliance) are not skills to learn
NEVER_WENT_OUT = frozenset({"cancelled", "failed", "skipped"})
MIN_SOURCE_N = 10        # time-to-close rows need this many closed roles
MIN_POST_SENT = 5        # time from posting to sent needs this many sent roles
FILTER_WORDS = {
    "YEARS_OVER": "Needs more years than you have", "YEARS_OVER_3": "Needs more than 3 years",
    "LOCATION_UNCONFIRMED": "Location unconfirmed", "NON_CANADA": "Outside Canada", "TOO_OLD": "Posted too long ago",
    "TITLE_EXCLUDED": "Title excluded (senior, manager and the like)", "NOT_TECHNICAL": "Does not look like a software role",
    "TECH_PENDING": "Waiting for a closer look", "LEVEL_PENDING": "Waiting for a closer look at the level",
    "REMOTE_NOT_ALLOWED": "Remote only", "STUDENT_ONLY": "Students only", "DESC_EXCLUDED": "The description rules it out"}
HEARD = (AppStatus.SCREEN, AppStatus.ASSESSMENT, AppStatus.INTERVIEW, AppStatus.OFFER, AppStatus.REJECTED)
NEEDS_ST = ("needs_you", "needs_human", "interrupted")
MORE_IDEAS = (("Best day and time for replies", "Needs 30 or more replies."),
              ("Hiring by city or remote", "Needs better remote and city data first; most roles do not say."),
              ("New-grad season timing", "Needs a year of history."),
              ("Company reply history", "Needs a few rejections or replies from the same company."),
              ("Offer comparison and salary", "Not collected yet."))

_tax_cache: dict = {}


def _plural(n: int, one: str, many: str | None = None) -> str:
    return f"{n} {one if n == 1 else (many or one + 's')}"


def _taxonomy(settings) -> skills.Taxonomy:
    key = id(settings)
    if key not in _tax_cache:
        _tax_cache.clear()
        _tax_cache[key] = skills.taxonomy_for(settings)
    return _tax_cache[key]


def _parse_day(s: str) -> date | None:
    try:
        return date.fromisoformat(str(s or "")[:10])
    except ValueError:
        return None


def _local_day(iso: str) -> date | None:
    t = dashboard._parse(iso or "")
    return t.astimezone().date() if t is not None else None


def scored_roles(db: Database) -> list[dict]:
    """Open pool roles that have a stored score: tier plus the parsed requirements."""
    out = []
    q = (f"SELECT j.job_id, j.title, j.tier, j.match_pct, j.score_json, j.closes_at, j.first_seen, j.url, c.name AS company "
         f"FROM jobs j LEFT JOIN companies c ON c.company_id = j.company_id WHERE {POOL} AND j.score_json != ''")
    for r in db.conn.execute(q):
        try:
            reqs = json.loads(r["score_json"])["assessment"]["requirements"] or []
        except (ValueError, KeyError, TypeError):
            continue
        out.append({"job_id": r["job_id"], "title": r["title"], "company": r["company"] or "", "tier": r["tier"] or "",
                    "pct": r["match_pct"] or 0.0, "reqs": reqs, "url": r["url"], "closes": r["closes_at"] or "",
                    "first_seen": r["first_seen"] or ""})
    return out


def _gaps(role: dict, status: str) -> list[dict]:
    return [q for q in role["reqs"] if str(q.get("status", "")).lower() == status]


def data_week(db: Database, target: int, today: date, now: datetime) -> dict:
    start = stats.week_start(today)
    per_day: dict[date, int] = {}
    for r in db.conn.execute("SELECT date_applied FROM applications WHERE status != 'draft' AND date_applied != ''"):
        d = _parse_day(r["date_applied"])
        if d:
            per_day[d] = per_day.get(d, 0) + 1
    sent = sum(n for d, n in per_day.items() if start <= d <= today)
    days = []
    for i in range(6, -1, -1):
        d = today - timedelta(days=i)
        days.append({"letter": d.strftime("%a"), "num": d.day, "n": per_day.get(d, 0), "today": i == 0})
    streak, d = 0, today if per_day.get(today) else today - timedelta(days=1)
    while per_day.get(d):
        streak += 1
        d -= timedelta(days=1)
    by = {"needs": 0, "ready": 0, "picked": 0}
    oldest, oldest_needs = None, None
    for r in db.list_selections():
        st = r["status"]
        if st in ("cancelled", "submitted", "skipped", "failed", "held"):
            continue
        key = "needs" if st in NEEDS_ST else "ready" if st == "ready_to_review" else "picked"
        by[key] += 1
        t = board._utc(r["selected_at"])
        if t is not None and (oldest is None or t < oldest):
            oldest = t
        if key == "needs" and t is not None and (oldest_needs is None or t < oldest_needs):
            oldest_needs = t

    def age(t):
        return board.span_words(board.minutes_since(t.isoformat(), now)) if t else ""
    return {"sent": sent, "today_n": per_day.get(today, 0), "target": max(1, target), "streak": streak, "days": days,
            "by": by, "oldest": oldest.astimezone().date().isoformat() if oldest else "", "needs_age": age(oldest_needs)}


def week_take(d: dict) -> str:
    left, by = d["target"] - d["sent"], d["by"]
    if left <= 0:
        return "You have hit the target. Keep going, or rest and check Needs you."
    if by["ready"]:
        extra = ", then answer the Needs you items" if by["needs"] else ""
        return (f"You are {left} short. Check and send the {_plural(by['ready'], 'ready role')} first{extra}; "
                "that gets you there without picking anything new.")
    if by["needs"]:
        return f"You are {left} short. Answer the {_plural(by['needs'], 'Needs you item')} so those roles can go out."
    if by["picked"]:
        return f"You are {left} short. {_plural(by['picked'], 'pick')} waiting to be filled; start them from Applications."
    return f"You are {left} short. Pick roles from Apply before they close below."


def data_focus(wk: dict, apply_: dict, unlock: dict, near: dict, closing7: int, needs_n: int) -> dict | None:
    by = wk["by"]
    if by["ready"]:
        head, href, label = f"Check and send the {_plural(by['ready'], 'ready role')}.", "/applications", "Open ready to check"
    elif needs_n:
        head, href, label = f"Answer {_plural(needs_n, 'Needs you item')}, so those roles can go out.", "/needs", "Open Needs you"
    elif apply_["rows"]:
        r = apply_["rows"][0]
        head, href, label = f"Apply to {r['title']} at {r['company']}.", "/discover", "Open Discover"
    else:
        return None
    facts = []
    if wk["sent"]:
        facts.append(f"You are at {wk['sent']} of {wk['target']} this week.")
    if closing7:
        facts.append(f"{_plural(closing7, 'Strong role')} close{'s' if closing7 == 1 else ''} within 7 days.")
    if unlock.get("rows"):
        t = unlock["rows"][0]
        facts.append(f"{t['name']} is the most common gap among roles that are two gaps or fewer away ({t['n']}).")
    elif near["total"]:
        facts.append(f"{_plural(near['total'], 'role')} {'is' if near['total'] == 1 else 'are'} one gap away from a good fit.")
    return {"head": head, "facts": facts, "href": href, "label": label}


def data_apply(db: Database, today: date, limit: int = 3) -> dict:
    taken = {r["job_id"] for r in db.conn.execute("SELECT job_id FROM selections WHERE status != 'cancelled'")}
    taken |= {r["job_id"] for r in db.conn.execute("SELECT job_id FROM applications")}
    taken |= db.hidden_ids()
    q = (f"SELECT j.job_id, j.title, j.closes_at, j.first_seen, c.name AS company FROM jobs j "
         f"LEFT JOIN companies c ON c.company_id = j.company_id WHERE {POOL} AND j.tier = 'fit'")
    rows = [dict(r) for r in db.conn.execute(q) if r["job_id"] not in taken]
    horizon = today + timedelta(days=14)

    def key(r):
        d = _parse_day(r["closes_at"])
        soon = d is not None and today <= d <= horizon
        return (0 if soon else 1, d.isoformat() if soon else "", r["first_seen"] or "")
    rows.sort(key=key)
    week = today + timedelta(days=7)
    closing7 = 0
    for r in rows:
        d = _parse_day(r["closes_at"])
        r["closing"] = d is not None and today <= d <= horizon
        closing7 += d is not None and today <= d <= week
        r["days_left"] = (d - today).days if r["closing"] else None
        r["ref"] = board.job_ref(r["job_id"])
    return {"rows": rows[:limit], "total": len(rows), "closing7": closing7}


def data_near(scored: list[dict], limit: int = 5) -> dict:
    stretch = [r for r in scored if r["tier"] == "stretch"]
    rows = []
    for r in stretch:
        g = _gaps(r, "gap")
        if len(g) == 1 and not g[0].get("dealbreaker"):
            rows.append({"title": r["title"], "company": r["company"], "gap": str(g[0].get("requirement", "")), "pct": r["pct"]})
    rows.sort(key=lambda x: -x["pct"])
    return {"rows": rows[:limit], "total": len(rows), "stretch": len(stretch), "scored": len(scored)}


def data_unlock(db: Database, scored: list[dict], tax: skills.Taxonomy, limit: int = 6) -> dict:
    out = {"n_scored": len(scored), "rows": [], "eligible": 0, "ready": len(scored) >= MIN_SCORED}
    if not out["ready"]:
        return out
    elig = [r for r in scored if r["tier"] in ("stretch", "skip") and len(_gaps(r, "gap")) + len(_gaps(r, "partial")) <= 2]
    out["eligible"] = len(elig)
    ids = {r["job_id"] for r in elig}
    per_job: dict[str, set[str]] = {}
    if skills.has_data(db):
        for r in db.conn.execute("SELECT job_id, skill_id FROM job_skills WHERE source = 'req' AND status IN ('gap', 'partial')"):
            if r["job_id"] in ids and not r["skill_id"].startswith("x:"):
                per_job.setdefault(r["job_id"], set()).add(r["skill_id"])
        names = {r["skill_id"]: r["name"] for r in db.conn.execute("SELECT skill_id, name FROM skills WHERE category != 'meta'")}
        cats = {r["skill_id"]: r["category"] for r in db.conn.execute("SELECT skill_id, category FROM skills WHERE category != 'meta'")}
    else:
        names = {s.id: s.name for s in tax.skills.values()}
        cats = {s.id: s.category for s in tax.skills.values()}
        for r in elig:
            for q in _gaps(r, "gap") + _gaps(r, "partial"):
                if q.get("dealbreaker"):
                    continue
                for sid in tax.match(str(q.get("requirement", ""))):
                    per_job.setdefault(r["job_id"], set()).add(sid)
    counts: dict[str, int] = {}
    for sids in per_job.values():
        for s in sids:
            counts[s] = counts.get(s, 0) + 1
    prof = {r["skill_id"] for r in db.conn.execute("SELECT skill_id FROM profile_skills")}
    generic = tax.generic
    for sid, n in [kv for kv in sorted(counts.items(), key=lambda kv: (-kv[1], names.get(kv[0], kv[0])))
                   if kv[0] not in generic and kv[0] not in prof and kv[1] >= MIN_ADVICE_ROLES
                   and skill_group(kv[0], cats.get(kv[0], "")) in ADVICE_GROUPS][:limit]:
        nm = names.get(sid, sid)
        out["rows"].append({"id": sid, "name": nm, "n": n, "have": sid in prof,
                            "verb": f"Add {nm} to your resume if true" if sid in prof else f"Learn {nm}"})
    return out


def data_filters(db: Database, limit: int = 4) -> dict:
    rows = db.conn.execute("SELECT filter_code AS code, COUNT(*) AS n FROM jobs WHERE is_open = 1 AND stage = 'filtered_out' "
                           "AND filter_code != '' AND filter_code != 'TITLE_NOT_INCLUDED' GROUP BY filter_code ORDER BY n DESC").fetchall()
    return {"rows": [(r["code"], r["n"]) for r in rows[:limit]], "total": sum(r["n"] for r in rows)}


def data_coverage(db: Database) -> dict:
    run = (db.conn.execute("SELECT * FROM fetch_run_summaries WHERE finished_at != '' AND scope != 'subset' ORDER BY id DESC LIMIT 1").fetchone()
           or db.conn.execute("SELECT * FROM fetch_run_summaries WHERE finished_at != '' ORDER BY id DESC LIMIT 1").fetchone())
    pool = db.conn.execute(f"SELECT COUNT(*) AS n, SUM(j.remote = 'unknown') AS u FROM jobs j WHERE {POOL}").fetchone()
    out = {"run": None, "pool": pool["n"] or 0, "unknown_remote": pool["u"] or 0, "need": []}
    if run:
        res = db.conn.execute("SELECT r.status, r.kind, r.message, c.name FROM fetch_company_results r "
                              "LEFT JOIN companies c USING(company_id) WHERE r.run_id = ?", (run["id"],)).fetchall()
        n = ({k: sum(1 for r in res if r["status"] == k) for k in ("ok", "empty", "failed")} if res
             else {"ok": run["ok"], "empty": run["empty"], "failed": run["failed"]})
        total = len(res) or run["attempted"]
        read = (n["ok"] + n["empty"]) if res else run["ok"] + run["empty"]
        nolink = sum(1 for r in res if r["kind"] == "need_link")
        out["run"] = {"read": min(read, total), "total": total, "ok": n["ok"], "empty": n["empty"], "failed": n["failed"],
                      "nolink": nolink, "when": outcomes.short_date(run["finished_at"])}
        out["need"] = [(r["name"], (r["message"] or "No working careers link")) for r in res if r["kind"] == "need_link" and r["name"]][:3]
    return out


def data_open(db: Database, now: datetime, tax: skills.Taxonomy | None = None) -> dict:
    """How long roles stay open before they close (median days), overall and by role family."""
    tax = tax or skills.default_taxonomy()
    by: dict[str, list[float]] = {}
    allv: list[float] = []
    for r in db.conn.execute("SELECT title, first_seen, closed_at FROM jobs WHERE closed_at IS NOT NULL AND closed_at != ''"):
        a, b = dashboard._parse(r["first_seen"]), dashboard._parse(r["closed_at"])
        if a is None or b is None:
            continue
        v = max(0.0, (b - a).total_seconds() / 86400)
        allv.append(v)
        by.setdefault(tax.family(r["title"] or ""), []).append(v)
    t0 = dashboard._parse(db.conn.execute("SELECT MIN(first_seen) AS t FROM jobs").fetchone()["t"] or "")
    days = max(1, (now - t0).days) if t0 else 0
    rows = sorted(((s, statistics.median(v), len(v)) for s, v in by.items() if len(v) >= MIN_SOURCE_N), key=lambda x: x[1])
    return {"rows": rows[:5], "closed": len(allv), "days": days, "median": statistics.median(allv) if len(allv) >= MIN_SOURCE_N else None}


def _apps(db: Database):
    return [a for a in db.list_applications() if a.status != AppStatus.DRAFT]


def _ever(db: Database) -> dict[str, set[str]]:
    ever: dict[str, set[str]] = {}
    for r in db.conn.execute("SELECT application_id, to_status FROM application_events WHERE undone = 0"):
        ever.setdefault(r["application_id"], set()).add(r["to_status"])
    return ever


def _seen(a, ever, *sts) -> bool:
    return a.status in sts or any(s.value in ever.get(a.application_id, ()) for s in sts)


def data_funnel(db: Database) -> dict:
    apps, ever = _apps(db), _ever(db)
    from . import board
    smap = board.status_map(db)  # the same picks, queue items and sent roles the Applications board counts
    picked = len(smap)
    # "never went out" is only a pick that ended without being sent; one still in progress is not
    never_out = sum(1 for k, _ in smap.values() if k in NEVER_WENT_OUT)
    filled = db.conn.execute("SELECT COUNT(*) FROM selections WHERE status IN ('ready_to_review', 'submitted')").fetchone()[0]
    return {"never_out": never_out, "picked": max(picked, len(apps)), "filled": max(filled, len(apps)), "sent": len(apps),
            "replied": sum(1 for a in apps if _seen(a, ever, *HEARD)),
            "test": sum(1 for a in apps if _seen(a, ever, AppStatus.ASSESSMENT)),
            "interview": sum(1 for a in apps if _seen(a, ever, AppStatus.SCREEN, AppStatus.INTERVIEW)),
            "offer": sum(1 for a in apps if _seen(a, ever, AppStatus.OFFER)),
            "no": sum(1 for a in apps if a.status == AppStatus.REJECTED)}


def data_response(db: Database, tax: skills.Taxonomy) -> dict:
    apps, ever = _apps(db), _ever(db)
    fam: dict[str, list[int]] = {}
    for a in apps:
        s = fam.setdefault(tax.family(a.role), [0, 0])
        s[0] += 1
        s[1] += _seen(a, ever, *HEARD)
    return {"sent": len(apps), "heard": sum(v[1] for v in fam.values()),
            "fam": sorted(fam.items(), key=lambda kv: -kv[1][0])[:5]}


def data_followups(db: Database, today: date) -> list[dict]:
    out = []
    for a in _apps(db):
        d = _parse_day(a.date_applied)
        if a.status == AppStatus.APPLIED and d and (today - d).days >= 7:
            out.append({"company": a.company, "role": a.role, "days": (today - d).days})
    out.sort(key=lambda x: -x["days"])
    return out


def data_postsent(db: Database) -> dict:
    days = []
    for r in db.conn.execute("SELECT a.date_applied, j.first_seen FROM applications a JOIN jobs j ON j.job_id = a.job_id "
                             "WHERE a.status != 'draft' AND a.date_applied != ''"):
        a, b = _parse_day(r["date_applied"]), _local_day(r["first_seen"])
        if a and b:
            days.append(max(0, (a - b).days))
    buckets = [("0-1 d", 0, 1), ("2-3 d", 2, 3), ("4-7 d", 4, 7), ("8-14 d", 8, 14), ("15+ d", 15, 9999)]
    return {"n": len(days), "median": statistics.median(days) if days else None,
            "buckets": [(k, sum(1 for d in days if lo <= d <= hi)) for k, lo, hi in buckets]}


def data_sources(db: Database, ids: set | None = None) -> dict:
    out = {"Company career pages": 0, "Email job alerts": 0, "Added by link": 0, "Added by hand": 0}
    for r in db.conn.execute(f"SELECT j.job_id, j.source, 1 AS n FROM jobs j WHERE {POOL}"):
        if ids is not None and r["job_id"] not in ids:
            continue
        s = (r["source"] or "").lower()
        k = ("Added by link" if s == "manual_link" else "Email job alerts" if ("mail" in s or "alert" in s)
             else "Added by hand" if "manual" in s else "Company career pages")
        out[k] += r["n"]
    return {"rows": [(k, v) for k, v in out.items() if v], "total": sum(out.values())}


def data_strong_days(db: Database, today: date) -> dict:
    per: dict[date, int] = {}
    for r in db.conn.execute(f"SELECT j.first_seen FROM jobs j WHERE {POOL} AND j.tier = 'fit'"):
        d = _local_day(r["first_seen"])
        if d and today - timedelta(days=13) <= d <= today:
            per[d] = per.get(d, 0) + 1
    days = [today - timedelta(days=i) for i in range(13, -1, -1)]
    return {"days": [(d, per.get(d, 0)) for d in days], "total": sum(per.values())}


def data_resume(db: Database, ids: set | None = None) -> dict:
    out = {"ready": skills.has_data(db), "add": [], "have": [], "pool": 0, "resume": skills.resume_found(db)}
    if not out["ready"] or not out["resume"]:
        return out
    prof = {r["skill_id"]: bool(r["on_resume"]) for r in db.conn.execute("SELECT skill_id, on_resume FROM profile_skills")}
    in_scope = {r["job_id"] for r in db.conn.execute(f"SELECT j.job_id FROM jobs j WHERE {POOL} AND j.description_text != ''")}
    if ids is not None:
        in_scope &= ids
    out["pool"] = len(in_scope)
    names = {r["skill_id"]: r["name"] for r in db.conn.execute("SELECT skill_id, name FROM skills WHERE category != 'meta'")}
    counts = {}
    for r in db.conn.execute(f"SELECT s.skill_id, COUNT(*) AS n FROM job_skills s JOIN jobs j ON j.job_id = s.job_id "
                             f"WHERE s.source = 'desc' AND {POOL} GROUP BY s.skill_id"):
        pass
    for r in db.conn.execute("SELECT job_id, skill_id FROM job_skills WHERE source = 'desc' AND skill_id NOT LIKE 'x:%'"):
        if r["skill_id"] in prof and r["job_id"] in in_scope:
            counts[r["skill_id"]] = counts.get(r["skill_id"], 0) + 1
    for sid, n in sorted(counts.items(), key=lambda kv: -kv[1]):
        (out["have"] if prof[sid] else out["add"]).append((names.get(sid, sid), n))
    out["add"], out["have"] = out["add"][:6], out["have"][:6]
    return out


def data_prep(db: Database, today: date) -> list[dict]:
    out = []
    horizon = today + timedelta(days=7)
    for r in db.conn.execute("SELECT kind, title, starts_at FROM calendar_events WHERE done = 0 "
                             "AND kind IN ('interview', 'assessment') ORDER BY starts_at"):
        d = _parse_day(r["starts_at"])
        if d and today <= d <= horizon:
            out.append({"kind": r["kind"], "title": r["title"] or r["kind"].capitalize(), "day": d})
    return out


TREND_WEEKS = 8


def data_trend(db: Database, ids: set | None = None) -> dict:
    """Share of each week's new roles (with a description) that ask for a skill, for the top three skills. Shares, not counts,
    so crawl growth does not look like demand. Needs TREND_WEEKS weeks of first-seen history."""
    week_of: dict[str, str] = {}
    for r in db.conn.execute(f"SELECT j.job_id, j.first_seen FROM jobs j WHERE {POOL} AND j.description_text != ''"):
        d = _local_day(r["first_seen"])
        if d and (ids is None or r["job_id"] in ids):
            iso = d.isocalendar()
            week_of[r["job_id"]] = f"{iso[0]}-W{iso[1]:02d}"
    weeks = set(week_of.values())
    has = skills.has_data(db)
    out = {"weeks": len(weeks), "ready": has, "lines": [], "need": TREND_WEEKS}
    if len(weeks) >= TREND_WEEKS and has:
        order = sorted(weeks)[-TREND_WEEKS:]
        size = {w: sum(1 for v in week_of.values() if v == w) for w in order}
        per: dict[str, dict[str, int]] = {}
        names = {r["skill_id"]: (r["name"], r["category"]) for r in db.conn.execute("SELECT skill_id, name, category FROM skills WHERE category != 'meta'")}
        generic = skills.default_taxonomy().generic
        for r in db.conn.execute("SELECT job_id, skill_id FROM job_skills WHERE source = 'desc' AND skill_id NOT LIKE 'x:%'"):
            w = week_of.get(r["job_id"])
            if w in size and r["skill_id"] in names and r["skill_id"] not in generic and names[r["skill_id"]][1] != "practice":
                per.setdefault(r["skill_id"], {})
                per[r["skill_id"]][w] = per[r["skill_id"]].get(w, 0) + 1
        top = sorted(per, key=lambda s: -sum(per[s].values()))[:3]
        out["lines"] = [(names[s][0], [round(100 * per[s].get(w, 0) / size[w]) if size[w] else 0 for w in order]) for s in top]
    return out


def data_dealbreakers(db: Database) -> dict:
    out = {"ready": skills.has_data(db), "rows": [], "pending": 0, "unscored": 0}
    if out["ready"]:
        for r in db.conn.execute(f"SELECT s.skill_id, COUNT(DISTINCT s.job_id) AS n FROM job_skills s JOIN jobs j ON j.job_id = s.job_id "
                                 f"WHERE s.source = 'desc' AND s.skill_id LIKE 'x:%' AND {POOL} GROUP BY s.skill_id ORDER BY n DESC"):
            out["rows"].append((skills.DEALBREAKERS.get(r["skill_id"], r["skill_id"]), r["n"]))
    out["pending"] = db.conn.execute("SELECT COUNT(*) FROM jobs WHERE is_open = 1 AND filter_code IN ('TECH_PENDING', 'LEVEL_PENDING')").fetchone()[0]
    out["unscored"] = db.conn.execute(f"SELECT COUNT(*) FROM jobs j WHERE {POOL} AND j.score_json = ''").fetchone()[0]
    return out


# ------------------------------------------------------------------ long-term helpers (periods, weekly series)

PERIODS = {"4w": 28, "8w": 56, "3m": 91, "all": 0}


def period_days(period: str) -> int:
    """Days in a period key ('4w', '8w', '3m'); 0 means everything. Unknown keys fall back to 8 weeks."""
    return PERIODS.get(period, PERIODS["8w"])


def period_key(raw: str) -> str:
    return raw if raw in PERIODS else "8w"


def week_starts(today: date, weeks: int) -> list[date]:
    """The Sundays of the last ``weeks`` weeks (oldest first, the last one is this week)."""
    first = stats.week_start(today) - timedelta(days=7 * (weeks - 1))
    return [first + timedelta(days=7 * i) for i in range(weeks)]


def sends_per_week(db: Database, today: date, weeks: int = 12) -> dict:
    """Applications sent per week for the last ``weeks`` weeks: [(week start, n)], the total, and how many weeks have any."""
    starts = week_starts(today, weeks)
    counts = {s: 0 for s in starts}
    for r in db.conn.execute("SELECT date_applied FROM applications WHERE status != 'draft' AND date_applied != ''"):
        d = _parse_day(r["date_applied"])
        if d is None:
            continue
        s = stats.week_start(d)
        if s in counts:
            counts[s] += 1
    return {"weeks": [(s, counts[s]) for s in starts], "total": sum(counts.values()),
            "active": sum(1 for v in counts.values() if v)}


def streak(db: Database, today: date) -> dict:
    """Consecutive days with at least one application sent, ending today (or yesterday while today has none)."""
    per: dict[date, int] = {}
    for r in db.conn.execute("SELECT date_applied FROM applications WHERE status != 'draft' AND date_applied != ''"):
        d = _parse_day(r["date_applied"])
        if d:
            per[d] = per.get(d, 0) + 1
    d, n = (today if per.get(today) else today - timedelta(days=1)), 0
    while per.get(d):
        n += 1
        d -= timedelta(days=1)
    return {"days": n, "today": per.get(today, 0),
            "last7": [{"date": (today - timedelta(days=i)), "n": per.get(today - timedelta(days=i), 0)} for i in range(6, -1, -1)]}


def strong_per_week(db: Database, today: date, weeks: int = 12) -> dict:
    """New Strong (fit) roles per week, by first-seen week, for roles still open and on the board. Raw crawl counts
    are not used: a first-run backfill looks like hiring."""
    starts = week_starts(today, weeks)
    counts = {s: 0 for s in starts}
    for r in db.conn.execute(f"SELECT j.first_seen FROM jobs j WHERE {POOL} AND j.tier = 'fit'"):
        d = _local_day(r["first_seen"])
        if d and stats.week_start(d) in counts:
            counts[stats.week_start(d)] += 1
    return {"weeks": [(s, counts[s]) for s in starts], "total": sum(counts.values()),
            "history_weeks": len({stats.week_start(_local_day(r["first_seen"]))
                                  for r in db.conn.execute("SELECT first_seen FROM jobs") if _local_day(r["first_seen"])})}


def speed_vs_reply(db: Database) -> dict:
    """Days from first seen to sent, split into sent within 3 days and later, with how many of each got a reply."""
    apps = {a.application_id: a for a in _apps(db)}
    ever = _ever(db)
    fast = [0, 0]
    slow = [0, 0]
    for r in db.conn.execute("SELECT a.application_id, a.date_applied, j.first_seen FROM applications a "
                             "JOIN jobs j ON j.job_id = a.job_id WHERE a.status != 'draft' AND a.date_applied != ''"):
        a, b = _parse_day(r["date_applied"]), _local_day(r["first_seen"])
        app = apps.get(r["application_id"])
        if not (a and b and app):
            continue
        bucket = fast if (a - b).days <= 3 else slow
        bucket[0] += 1
        bucket[1] += _seen(app, ever, *HEARD)
    return {"fast": tuple(fast), "slow": tuple(slow), "n": fast[0] + slow[0]}


def response_by_segment(db: Database, tax: skills.Taxonomy, how: str = "family") -> dict:
    """Sent and replied counts per role family or per company-priority; counts only (the page shows rates from 30 sent)."""
    apps, ever = _apps(db), _ever(db)
    prio = {r["job_id"]: (r["priority"] or "") for r in db.conn.execute(
        "SELECT j.job_id, c.priority FROM jobs j JOIN companies c ON c.company_id = j.company_id")}
    jobinfo = {r["job_id"]: (r["source"] or "", r["tier"] or "") for r in db.conn.execute("SELECT job_id, source, tier FROM jobs")}
    seg: dict[str, list[int]] = {}
    for a in apps:
        src, tier = jobinfo.get(a.job_id, ("", ""))
        if how == "family":
            k = tax.family(a.role)
        elif how == "source":
            k = (src or "other").replace("_", " ").capitalize()
        elif how == "band":
            k = {"fit": "Strong (50 and up)", "stretch": "OK (34 to 49)"}.get(tier, "Below OK")
        else:
            k = prio.get(a.job_id) or "No priority"
        s = seg.setdefault(k, [0, 0])
        s[0] += 1
        s[1] += _seen(a, ever, *HEARD)
    return {"sent": len(apps), "heard": sum(v[1] for v in seg.values()),
            "rows": sorted(seg.items(), key=lambda kv: -kv[1][0])}


def apply_before_close(db: Database, today: date, limit: int = 3) -> dict:
    """The roles to apply to today (Home uses this): closing dates first, then oldest; picked, applied and hidden are left out."""
    return data_apply(db, today, limit)


def weekly_focus(db: Database, today: date, target: int, needs_n: int = 0) -> dict | None:
    """The rule-based focus sentence (Home uses this): ready roles, then Needs you, then the top Apply role."""
    now = datetime.now(timezone.utc)
    wk = data_week(db, target, today, now)
    ap = data_apply(db, today)
    return data_focus(wk, ap, {"rows": []}, {"total": 0}, ap["closing7"], needs_n)


# ------------------------------------------------------------------ hero: skills employers ask for

SKILL_GROUPS = (("language", "Languages"), ("framework", "Frameworks"), ("cloud", "Cloud / DevOps"), ("data", "Data"),
                ("tools", "Tools"), ("other", "Other"), ("practice", "Practices"))
_DATA_IDS = {"spark", "kafka", "airflow", "dbt", "hadoop", "etl", "pandas", "scikit", "pytorch", "tensorflow", "ml", "nlp", "llm",
             "cv", "statistics", "data-analysis", "tableau", "ai", "mlops-tools", "spark-streaming", "etl-tools", "threejs",
             "vector-db", "neo4j"}
_GROUP_OF_CAT = {"language": "language", "framework": "framework", "cloud": "cloud", "db": "data", "tool": "tools", "practice": "practice"}


def skill_group(skill_id: str, category: str) -> str:
    if skill_id in _DATA_IDS:
        return "data"
    return _GROUP_OF_CAT.get(category, "other")


def skill_status(req: dict[str, int], in_profile: bool, on_resume: bool, have_profile: bool) -> str:
    """have / partial / gap / unknown for one skill. In Profile, or met by the scorer, counts as have. Partial only comes
    from the scorer. ``req`` = counts of the scorer's met/partial/gap over the roles."""
    n = sum(req.values())
    if in_profile:
        return "have"
    if n:
        if req.get("met", 0) / n >= 0.6:
            return "have"
        return "gap" if req.get("gap", 0) / n >= 0.5 else "partial"
    return "gap" if have_profile else "unknown"


def advice_gaps(rows: list[dict]) -> list[dict]:
    """The gaps worth a "learn X" line: a real skill (not a topic or practice) that at least MIN_ADVICE_ROLES roles ask for."""
    return [r for r in rows if r["status"] in ("gap", "partial") and r["verb"] and r["group"] in ADVICE_GROUPS and r["n"] >= MIN_ADVICE_ROLES]


def skills_demand(db: Database, today: date, *, period: str = "all", group: str = "", limit: int = 20, strong: bool = False,
                  ids: set | None = None) -> dict:
    """The hero panel: the skills open, passing roles ask for, most asked first. Each row has the count and share of the
    n roles, a have/partial/gap mark against the resume and the scorer, and a trend arrow against the previous period
    (only when that period has enough roles). Counted once per role; read from the cached job_skills table."""
    days = period_days(period) if period != "all" else 0
    jobs = {}
    for r in db.conn.execute(f"SELECT j.job_id, j.first_seen FROM jobs j WHERE {POOL} AND j.description_text != ''"
                             + (" AND j.tier = 'fit'" if strong else "")):
        if ids is None or r["job_id"] in ids:
            jobs[r["job_id"]] = _local_day(r["first_seen"])
    cutoff = today - timedelta(days=days) if days else None
    prev_cut = today - timedelta(days=2 * days) if days else None
    cur = {j for j, d in jobs.items() if cutoff is None or (d is not None and d >= cutoff)}
    prev = {j for j, d in jobs.items() if days and d is not None and prev_cut <= d < cutoff}
    out = {"n": len(cur), "rows": [], "ready": skills.has_data(db), "period": period, "group": group, "takeaway": "",
           "prev_n": len(prev), "strong": strong}
    if not out["ready"] or not cur:
        return out
    meta = {r["skill_id"]: (r["name"], r["category"]) for r in db.conn.execute("SELECT skill_id, name, category FROM skills WHERE category != 'meta'")}
    prof = {r["skill_id"]: bool(r["on_resume"]) for r in db.conn.execute("SELECT skill_id, on_resume FROM profile_skills")}
    n_cur: dict[str, int] = {}
    n_prev: dict[str, int] = {}
    for r in db.conn.execute("SELECT job_id, skill_id FROM job_skills WHERE source = 'desc' AND skill_id NOT LIKE 'x:%'"):
        if r["job_id"] in cur:
            n_cur[r["skill_id"]] = n_cur.get(r["skill_id"], 0) + 1
        elif r["job_id"] in prev:
            n_prev[r["skill_id"]] = n_prev.get(r["skill_id"], 0) + 1
    reqs: dict[str, dict[str, int]] = {}
    for r in db.conn.execute("SELECT job_id, skill_id, status FROM job_skills WHERE source = 'req' AND skill_id NOT LIKE 'x:%'"):
        if r["job_id"] in cur and r["status"]:
            c = reqs.setdefault(r["skill_id"], {})
            c[r["status"]] = c.get(r["status"], 0) + 1
    generic = skills.default_taxonomy().generic
    rows = []
    for sid, n in n_cur.items():
        if sid not in meta:
            continue
        name, cat = meta[sid]
        grp = skill_group(sid, cat)
        if (group and grp != group) or (sid in generic and group != "other") or (grp == "practice" and group != "practice"):
            continue
        trend = ""
        if days and len(prev) >= 20:
            delta = n / len(cur) - n_prev.get(sid, 0) / len(prev)
            trend = "up" if delta >= 0.03 else "down" if delta <= -0.03 else "flat"
        st = skill_status(reqs.get(sid, {}), sid in prof, prof.get(sid, False), bool(prof))
        rows.append({"id": sid, "name": name, "group": grp, "n": n, "share": n / len(cur), "status": st, "trend": trend,
                     "verb": ("" if st == "have" else f"Add {name} to your resume if true" if sid in prof else f"Learn {name}")})
    rows.sort(key=lambda r: (-r["n"], r["name"]))
    out["rows"] = rows[:limit]
    gaps = advice_gaps(rows)
    if gaps:
        g = gaps[0]
        out["takeaway"] = f"{g['verb']}: {g['n']} of {len(cur)} roles ask for {g['name']}."
    elif any(r["status"] in ("gap", "partial") for r in rows):
        out["takeaway"] = f"No skill gap is asked for by {MIN_ADVICE_ROLES} or more roles yet, so there is nothing to learn first."
    elif rows:
        out["takeaway"] = "Your resume covers the skills asked most. Keep applying to Strong roles."
    return out


def coverage_trend(db: Database, limit: int = 8) -> list[tuple[str, int, int]]:
    """Companies read per fetch check, oldest first: (date, read, tried). ``ok`` already includes the empty boards, and
    only runs that tried at least half the active companies count, so read is never more than tried."""
    rows = db.conn.execute("SELECT finished_at, ok, attempted, active FROM fetch_run_summaries WHERE finished_at != '' "
                           "AND attempted > 0 AND attempted * 2 >= active ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
    return [((r["finished_at"] or "")[:10], min(r["ok"], r["attempted"]), r["attempted"]) for r in reversed(rows)]
