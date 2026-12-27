"""Insights /insights (UI reorg P3). What to do differently this week, as small cards. Each card is one ``data_*``
function (reads the database) and one ``card_*`` function (returns HTML); the set and order live in ``render``.
The page only reads: skills come from the precomputed tables (``./run skills``) or, when those are empty, from the
stored scores matched with the taxonomy at request time. No LLM, no network. Every value is escaped; every card
states its n; no "0%"."""

from __future__ import annotations

import json
import re
import statistics
from datetime import date, datetime, timedelta, timezone
from html import escape

from .. import dashboard, skills
from ..db import Database
from ..models import AppStatus
from . import board, outcomes, pages_board, stats, views
from .pagectx import PageCtx

POOL = "j.is_open = 1 AND j.stage IN ('passed_filter', 'scored', 'shortlisted')"
MIN_SCORED = 20          # skills card: need this many scored roles
MIN_RATE_SENT = 30       # outcome rates show from here
MIN_SOURCE_N = 10        # time-to-close rows need this many closed roles
FILTER_WORDS = {
    "YEARS_OVER": "Asks for more years than you have", "YEARS_OVER_3": "Asks for more than 3 years",
    "LOCATION_UNCONFIRMED": "Location not confirmed", "NON_CANADA": "Not in Canada", "TOO_OLD": "Posted too long ago",
    "TITLE_EXCLUDED": "Title excluded (senior, manager and the like)", "NOT_TECHNICAL": "Does not look like a software role",
    "TECH_PENDING": "Waiting for a closer look", "LEVEL_PENDING": "Waiting for a closer look at the level",
    "REMOTE_NOT_ALLOWED": "Remote only", "STUDENT_ONLY": "Students only", "DESC_EXCLUDED": "The description rules it out"}
HEARD = (AppStatus.SCREEN, AppStatus.ASSESSMENT, AppStatus.INTERVIEW, AppStatus.OFFER, AppStatus.REJECTED)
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


# ------------------------------------------------------------------ shared reads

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


# ------------------------------------------------------------------ 1 Apply before they close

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
    for r in rows:
        d = _parse_day(r["closes_at"])
        r["closing"] = d is not None and today <= d <= horizon
        r["ref"] = board.job_ref(r["job_id"])
    return {"rows": rows[:limit], "total": len(rows)}


def card_apply(d: dict) -> str:
    rows = d["rows"]
    foot = ""
    if not rows:
        body = '<p class="in-empty">No Strong roles are open right now. Check Needs you, or look at near misses below.</p>'
    else:
        items = ""
        for r in rows:
            when = f'<span class="in-tag">Closes {escape(outcomes.short_date(r["closes_at"]))}</span>' if r["closing"] else ""
            t = escape(r["title"])
            items += (f'<li class="in-row"><div class="in-main"><b>{t}</b><span class="in-mut">{escape(r["company"])}</span>{when}</div>'
                      f'<div class="in-act"><a class="btn ghost" href="/discover">Open<span class="sr"> {t} in Discover</span></a> '
                      f'<button type="button" class="primary js-pick" data-ref="{escape(r["ref"])}">Pick<span class="sr"> {t}</span></button></div></li>')
        body = f'<ul class="in-list">{items}</ul><p class="in-msg in-mut" id="pickmsg" role="status"></p>'
        if d["total"] > len(rows):
            foot = f'<a class="in-more" href="/discover">See all {d["total"]} on Discover</a>'
    return _card("apply", "Apply before they close", "Which roles to apply to today. Closing dates first, then the oldest.", body,
                 n=f"showing {len(rows)} of {d['total']} Strong roles not yet picked", foot=foot)


# ------------------------------------------------------------------ 2 Near misses

def data_near(scored: list[dict], limit: int = 5) -> dict:
    stretch = [r for r in scored if r["tier"] == "stretch"]
    rows = []
    for r in stretch:
        g = _gaps(r, "gap")
        if len(g) == 1 and not g[0].get("dealbreaker"):
            rows.append({"title": r["title"], "company": r["company"], "gap": str(g[0].get("requirement", "")), "pct": r["pct"]})
    rows.sort(key=lambda x: -x["pct"])
    return {"rows": rows[:limit], "total": len(rows), "stretch": len(stretch), "scored": len(scored)}


def card_near(d: dict) -> str:
    if not d["rows"]:
        body = f'<p class="in-empty">No role is blocked by just one gap yet. {_plural(d["scored"], "role")} scored so far.</p>'
    else:
        items = "".join(f'<li class="in-row"><div class="in-main"><b>{escape(r["title"])}</b><span class="in-mut">{escape(r["company"])}</span>'
                        f'<span class="in-gap">Gap: {escape(r["gap"][:160])}</span></div></li>' for r in d["rows"])
        body = f'<ul class="in-list">{items}</ul>'
    return _card("near", "Near misses: one gap away", "Which role to tailor hardest for, because one thing is in the way.", body,
                 n=f"{d['total']} of {_plural(d['stretch'], 'Stretch role')} have exactly one gap")


# ------------------------------------------------------------------ 3 Skills that unlock the most roles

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
    else:
        names = {s.id: s.name for s in tax.skills.values()}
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
    for sid, n in sorted(counts.items(), key=lambda kv: (-kv[1], names.get(kv[0], kv[0])))[:limit]:
        nm = names.get(sid, sid)
        out["rows"].append({"id": sid, "name": nm, "n": n,
                            "verb": f"Add {nm} to your resume if true" if sid in prof else f"Learn {nm}"})
    return out


def card_unlock(d: dict) -> str:
    if not d["ready"]:
        body = f'<p class="in-empty">Not enough scored roles to compare yet (need {MIN_SCORED}; have {d["n_scored"]}).</p>'
    elif not d["rows"]:
        body = '<p class="in-empty">No single skill stands out among the roles that are one or two gaps away.</p>'
    else:
        top = max(r["n"] for r in d["rows"])
        body = _bars([(r["verb"], r["n"], top, _plural(r["n"], "role"), "gap") for r in d["rows"]])
    return _card("unlock", "Skills that unlock the most roles",
                 "What to learn, or add to your resume, this month. Degree, years and citizenship are left out.", body,
                 n=f"of {_plural(d['n_scored'], 'scored role')}; {d['eligible']} are at most two gaps away")


# ------------------------------------------------------------------ 4 Filters that cost you roles

def data_filters(db: Database, limit: int = 5) -> dict:
    rows = db.conn.execute("SELECT filter_code AS code, COUNT(*) AS n FROM jobs WHERE is_open = 1 AND stage = 'filtered_out' "
                           "AND filter_code != '' AND filter_code != 'TITLE_NOT_INCLUDED' GROUP BY filter_code ORDER BY n DESC").fetchall()
    return {"rows": [(r["code"], r["n"]) for r in rows[:limit]], "total": sum(r["n"] for r in rows)}


def card_filters(d: dict) -> str:
    foot = ""
    if not d["rows"]:
        body = '<p class="in-empty">Nothing is being filtered out for these reasons.</p>'
    else:
        top = d["rows"][0][1]
        body = _bars([(FILTER_WORDS.get(c, c.replace("_", " ").capitalize()), n, top, f"{n:,}", "neutral") for c, n in d["rows"]])
        foot = '<a class="in-more" href="/discover?view=filtered">Review filtered-out roles</a>'
    return _card("filters", "Filters that cost you roles", "Whether to relax a rule or leave it. Counts only.", body,
                 n=f"{d['total']:,} open roles filtered for these reasons", foot=foot)


# ------------------------------------------------------------------ 5 Your week

def data_week(db: Database, target: int, today: date, now: datetime) -> dict:
    start = stats.week_start(today)
    sent = sum(1 for r in db.conn.execute("SELECT date_applied FROM applications WHERE status != 'draft' AND date_applied != ''")
               if (d := _parse_day(r["date_applied"])) and start <= d <= today)
    by: dict[str, int] = {}
    oldest = None
    for r in db.list_selections():
        st = r["status"]
        if st in ("cancelled", "submitted", "skipped", "failed", "held"):
            continue
        by[st] = by.get(st, 0) + 1
        t = board._utc(r["selected_at"])
        if t is not None and (oldest is None or t < oldest):
            oldest = t
    age = board.span_words(board.minutes_since(oldest.isoformat(), now)) if oldest else ""
    return {"sent": sent, "target": max(1, target), "by": by, "oldest": age}


def card_week(d: dict, grid_html: str = "") -> str:
    sent, target = d["sent"], d["target"]
    frac = min(1.0, sent / target)
    bar = (f'<svg class="in-meter" viewBox="0 0 300 12" role="img" aria-label="{sent} of {target} sent this week">'
           f'<rect width="300" height="12" rx="6" class="trk"/><rect width="{round(300 * frac)}" height="12" rx="6" class="fil"/></svg>')
    words = {"selected": "picked", "needs_you": "need you", "needs_human": "need you", "interrupted": "stopped",
             "ready_to_review": "ready to check", "tailoring": "tailoring", "filling": "filling"}
    if d["by"]:
        parts = " · ".join(f'{n} {words.get(k, k.replace("_", " "))}' for k, n in sorted(d["by"].items(), key=lambda kv: -kv[1]))
        q = (f'<p class="in-line">Picked and not sent yet: {escape(parts)}.'
             + (f' The oldest has waited {escape(d["oldest"])}.' if d["oldest"] else "") + "</p>")
    else:
        q = '<p class="in-line in-mut">Nothing is picked and waiting.</p>'
    left = f"{target - sent} to go" if sent < target else "Target reached"
    body = f'<p class="in-big"><b>{sent}</b> of {target} sent this week <span class="in-mut">{left}</span></p>{bar}{q}{grid_html}'
    return _card("week", "Your week", "Apply more, or work the queue first.", body,
                 n=f"this week, against a target of {target}")


_DAYBTN = re.compile(r'<button type="button" class="((?:dcol|cc)[^"]*)" data-day="([\d-]+)"([^>]*)>(.*?)</button>', re.S)


def week_grid(db: Database, crit) -> str:
    """The Board's 'This week' charts, moved here. Day cells lead to Discover; stage tiles to the sent list."""
    try:
        d = dashboard.counted_roles(db, crit)
        week = board.week_panel(db, d)
    except Exception:  # noqa: BLE001 - the rest of the page still shows
        return ""

    def cell(m):
        cls, day, rest, inner = m.groups()
        off = " disabled" in rest
        rest = rest.replace(" disabled", "")
        if off:
            return f'<span class="{cls} off"{rest}>{inner}</span>'
        return f'<a class="{cls}" href="/discover?day={day}"{rest}>{inner}</a>'
    html = _DAYBTN.sub(cell, pages_board._bars(week) + pages_board._calendar(week) + pages_board._after(week))
    html = html.replace("Click or tap a day to list its roles", "Pick a day to open Discover")
    html = html.replace("Click or tap a day to see them.", "Pick a day to open Discover.")
    html = html.replace("Click or tap one to see them.", "Pick one to see them.")
    return f'<div class="in-weeks wgrid"><div class="wcol">{html}</div></div>'


# ------------------------------------------------------------------ 6 Coverage

def data_coverage(db: Database) -> dict:
    run = (db.conn.execute("SELECT * FROM fetch_run_summaries WHERE finished_at != '' AND scope != 'subset' ORDER BY id DESC LIMIT 1").fetchone()
           or db.conn.execute("SELECT * FROM fetch_run_summaries WHERE finished_at != '' ORDER BY id DESC LIMIT 1").fetchone())
    pool = db.conn.execute(f"SELECT COUNT(*) AS n, SUM(j.remote = 'unknown') AS u FROM jobs j WHERE {POOL}").fetchone()
    out = {"run": None, "pool": pool["n"] or 0, "unknown_remote": pool["u"] or 0, "need": [], "need_n": 0}
    if run:
        res = db.conn.execute("SELECT r.status, r.kind, c.name FROM fetch_company_results r LEFT JOIN companies c USING(company_id) "
                              "WHERE r.run_id = ?", (run["id"],)).fetchall()
        read = sum(1 for r in res if r["status"] in ("ok", "empty"))
        out["run"] = {"read": read if res else run["ok"] + run["empty"], "total": len(res) or run["attempted"],
                      "when": outcomes.short_date(run["finished_at"])}
        out["need"] = [r["name"] for r in res if r["kind"] == "need_link" and r["name"]][:3]
        out["need_n"] = sum(1 for r in res if r["kind"] == "need_link")
    return out


def card_coverage(d: dict) -> str:
    if not d["run"]:
        body = '<p class="in-empty">No fetch has run yet.</p>'
    else:
        r = d["run"]
        body = f'<p class="in-big"><b>{r["read"]}</b> of {r["total"]} companies read <span class="in-mut">last run, {escape(r["when"])}</span></p>'
        if d["need_n"]:
            body += (f'<p class="in-line">{_plural(d["need_n"], "company", "companies")} need a new link, for example '
                     f'{escape(", ".join(d["need"]))}. <a href="/needs">Fix links</a></p>')
        if d["pool"]:
            body += f'<p class="in-line in-mut">{d["unknown_remote"]} of {_plural(d["pool"], "role")} on the board do not say if they are remote.</p>'
    return _card("coverage", "Coverage: what the board may miss", "Whether to fix links or trust the board today.", body,
                 n="last fetch run" if d["run"] else "no run yet")


# ------------------------------------------------------------------ 7 How long roles stay open

def data_open(db: Database, now: datetime) -> dict:
    by: dict[str, list[float]] = {}
    for r in db.conn.execute("SELECT source, first_seen, closed_at FROM jobs WHERE closed_at IS NOT NULL AND closed_at != ''"):
        a, b = dashboard._parse(r["first_seen"]), dashboard._parse(r["closed_at"])
        if a is None or b is None:
            continue
        by.setdefault(r["source"], []).append(max(0.0, (b - a).total_seconds() / 86400))
    t0 = dashboard._parse(db.conn.execute("SELECT MIN(first_seen) AS t FROM jobs").fetchone()["t"] or "")
    days = max(1, (now - t0).days) if t0 else 0
    rows = sorted(((s, statistics.median(v), len(v)) for s, v in by.items() if len(v) >= MIN_SOURCE_N), key=lambda x: x[1])
    return {"rows": rows[:5], "closed": sum(len(v) for v in by.values()), "days": days}


def card_open(d: dict) -> str:
    if not d["closed"]:
        body = '<p class="in-empty">No roles have closed yet.</p>'
    elif not d["rows"]:
        body = f'<p class="in-empty">Not enough closed roles per source yet (each needs {MIN_SOURCE_N}).</p>'
    else:
        top = max(r[1] for r in d["rows"]) or 1
        body = _bars([(f"{s.replace('_', ' ').capitalize()} (n = {n})", m, top, _plural(round(m), "day"), "neutral")
                      for s, m, n in d["rows"]])
    return _card("open", "How long roles stay open", "How fast to apply, by where the posting comes from.", body,
                 n=f"{d['closed']:,} closed roles; based on {_plural(d['days'], 'day')} of history")


# ------------------------------------------------------------------ 8 Outcomes

def data_outcomes(db: Database, today: date) -> dict:
    apps = [a for a in db.list_applications() if a.status != AppStatus.DRAFT]
    ever: dict[str, set[str]] = {}
    for r in db.conn.execute("SELECT application_id, to_status FROM application_events WHERE undone = 0"):
        ever.setdefault(r["application_id"], set()).add(r["to_status"])

    def seen(a, *sts) -> bool:
        return a.status in sts or any(s.value in ever.get(a.application_id, ()) for s in sts)
    out = {"sent": len(apps), "heard": sum(1 for a in apps if seen(a, *HEARD)),
           "test": sum(1 for a in apps if seen(a, AppStatus.ASSESSMENT)),
           "interview": sum(1 for a in apps if seen(a, AppStatus.SCREEN, AppStatus.INTERVIEW)),
           "offer": sum(1 for a in apps if seen(a, AppStatus.OFFER)),
           "no": sum(1 for a in apps if a.status == AppStatus.REJECTED)}
    waits = [(today - d).days for a in apps if a.status == AppStatus.APPLIED and (d := _parse_day(a.date_applied))]
    out["waiting_n"] = len(waits)
    out["median_wait"] = statistics.median(waits) if len(waits) >= 5 else None
    return out


def card_outcomes(d: dict) -> str:
    if not d["sent"]:
        return _card("outcomes", "Outcomes", "", '<p class="in-empty">Outcomes show once you have sent applications.</p>', n="0 sent")
    tiles = "".join(f'<div class="in-tile"><b>{v}</b><span>{escape(k)}</span></div>' for k, v in
                    (("Sent", d["sent"]), ("Online test", d["test"]), ("Interview", d["interview"]), ("Offer", d["offer"]),
                     ("Employer said no", d["no"])))
    if d["sent"] >= MIN_RATE_SENT:
        rate = f'<p class="in-line">Heard back: {d["heard"]} of {d["sent"]} ({round(100 * d["heard"] / d["sent"])}%).</p>'
    else:
        rate = f'<p class="in-line in-mut">Rates show from {MIN_RATE_SENT} sent ({d["sent"]} so far).</p>'
    wait = (f'<p class="in-line">Median wait for an answer: {d["median_wait"]:.0f} days (n = {d["waiting_n"]} waiting).</p>'
            if d["median_wait"] is not None else "")
    return _card("outcomes", "Outcomes", "What happened to the applications you sent. Counts first.",
                 f'<div class="in-tiles">{tiles}</div>{rate}{wait}', n=f"{d['sent']} sent")


# ------------------------------------------------------------------ chrome

def _card(key: str, title: str, sub: str, body: str, *, n: str = "", foot: str = "") -> str:
    npill = f'<span class="in-n">{escape(n)}</span>' if n else ""
    subp = f'<p class="in-sub">{escape(sub)}</p>' if sub else ""
    return (f'<section class="in-card in-{key}" aria-labelledby="in-h-{key}"><h2 id="in-h-{key}">{escape(title)}</h2>'
            f'{subp}{body}<div class="in-foot">{npill}{foot}</div></section>')


def _bars(items: list[tuple[str, float, float, str, str]]) -> str:
    """Rows of (label, value, top, value text, tone): the label above a rounded bar drawn in SVG."""
    rows = ""
    for label, v, top, text, tone in items:
        w = max(3, round(100 * v / top)) if top else 3
        rows += (f'<li class="in-bar"><div class="in-bl"><span>{escape(label)}</span><b>{escape(text)}</b></div>'
                 f'<svg width="100%" height="10" role="img" aria-label="{escape(label)}: {escape(text)}">'
                 f'<rect width="{w}%" height="10" rx="5" class="t-{tone}"/></svg></li>')
    return f'<ul class="in-bars">{rows}</ul>'


def render(ctx: PageCtx):
    db = ctx.db
    now = datetime.now(timezone.utc)
    today = now.astimezone().date()
    scored = scored_roles(db)
    target = getattr(ctx.settings.web, "weekly_target", 5) or 5
    cards = [card_apply(data_apply(db, today)), card_near(data_near(scored)),
             card_unlock(data_unlock(db, scored, _taxonomy(ctx.settings))), card_filters(data_filters(db)),
             card_week(data_week(db, target, today, now), week_grid(db, ctx.app.criteria())),
             card_coverage(data_coverage(db)), card_open(data_open(db, now)), card_outcomes(data_outcomes(db, today))]
    body = ('<h1 class="ph">Insights</h1><p class="mut in-lede">What to do differently this week. Each card says how many roles it is based on.</p>'
            f'<div class="in-page">{"".join(cards)}</div>')
    return views.layout("Insights", body, csrf=ctx.csrf, active="/insights", counts=ctx.counts, page="insights",
                        scripts=("ui.js", "insights.js"), styles=("insights.css",))
