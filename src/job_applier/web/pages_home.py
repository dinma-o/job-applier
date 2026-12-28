"""Home / (UI reorg, P1a): the morning glance. A greeting and one summary line, the Needs-you tile (the same rows and
buttons as /needs), New roles / Pipeline / Inbox tiles, Ready to check, Top new matches, and on the right a month
calendar and today's timeline. Every value is escaped; no inline scripts; charts are server-side SVG.
Sparse data stays lean: a tile with nothing to show says so in one line and names the next step."""

from __future__ import annotations

import re
from datetime import date, datetime, timedelta
from html import escape

from . import board, outcomes, pages_board, pages_discover, staticfiles, stats, views
from .pagectx import PageCtx

AVAILABLE = pages_board.AVAILABLE
KINDS = (("closing", "Closing", "y"), ("interview", "Interview", "g"), ("assessment", "Assessment", "b"),
         ("followup", "Follow-up", "p"))
_KIND_TONE = {k: t for k, _l, t in KINDS}
_DATE = re.compile(r"\s*(\d{4}-\d{2}-\d{2})")


# ------------------------------------------------------------------ small helpers

def _plural(n: int, one: str, many: str | None = None) -> str:
    return f"{n} {one if n == 1 else (many or one + 's')}"


def _day_word(d: date, today: date) -> str:
    n = (d - today).days
    if n == 0:
        return "today"
    if n == 1:
        return "tomorrow"
    if 0 < n < 7:
        return f"{d:%A}"
    return f"{d:%b} {d.day}"


def _av(company: str) -> str:
    words = [w for w in "".join(c if c.isalnum() else " " for c in company).split() if w]
    ini = (words[0][0] + (words[1][0] if len(words) > 1 else "")) if words else "?"
    return f'<span class="hm-av c{sum(map(ord, company)) % 4}" aria-hidden="true">{escape(ini.upper())}</span>'


def first_name(ctx: PageCtx) -> str:
    """The greeting name: settings.web.greeting_name, else the first word of the profile name. Read in memory only."""
    name = (getattr(ctx.settings.web, "greeting_name", "") or "").strip()
    if name:
        return name[:40]
    if not name:
        try:
            from ..config import load_profile
            name = (load_profile(ctx.settings).name or "").strip()
        except Exception:  # noqa: BLE001 - no profile yet: no name
            name = ""
    return name.split()[0][:40] if name else ""


def inbox_summary(ctx: PageCtx) -> dict | None:
    """None means "not connected" (MAILTRACK_URL not in the environment); else plain counts {invites, tests, nos, to_confirm}."""
    try:
        from ..mailtrack import apply as mail_apply

        r = mail_apply.inbox_summary(ctx.db)
    except Exception:  # noqa: BLE001 - the tracker must never break Home
        return None
    if r is None:
        return None
    return {"invites": r["invites"], "tests": r["tests"], "nos": r["rejections"], "to_confirm": r["to_confirm"]}


def _date_of(iso: str) -> date | None:
    m = _DATE.match(iso or "")
    if not m:
        return None
    try:
        return date.fromisoformat(m.group(1))
    except ValueError:
        return None


# ------------------------------------------------------------------ data

def _calendar_events(db) -> list[dict]:
    try:
        rows = db.conn.execute("SELECT kind, title, starts_at, all_day FROM calendar_events WHERE COALESCE(done, 0) = 0").fetchall()
    except Exception:  # noqa: BLE001 - table missing (older database): no events
        return []
    out = []
    for r in rows:
        d = _date_of(r["starts_at"])
        if d is None:
            continue
        t = "" if r["all_day"] else (r["starts_at"] or "")[11:16]
        kind = r["kind"] if r["kind"] in ("interview", "assessment") else ("closing" if r["kind"] == "deadline" else "followup")
        out.append({"date": d, "time": t if re.fullmatch(r"\d\d:\d\d", t) else "", "kind": kind,
                    "title": r["title"] or {"interview": "Interview", "assessment": "Online test"}.get(r["kind"], "Event"),
                    "sub": "", "href": "/applications?tab=sent"})
    return out


def close_map(db) -> dict[str, date]:
    """job_id -> closing date for open roles that give one."""
    try:
        found = db.conn.execute("SELECT job_id, closes_at FROM jobs WHERE is_open = 1 AND closes_at != ''").fetchall()
    except Exception:  # noqa: BLE001
        return {}
    return {f["job_id"]: d for f in found if (d := _date_of(f["closes_at"])) is not None}


def _closings(closes: dict[str, date], rows: list[dict], today: date) -> list[dict]:
    """Roles that passed the filters that you picked or that are Strong, with a closing date from today on."""
    out = []
    for r in rows:
        d = closes.get(r["job_id"])
        if d is None or d < today or not (r["band"] == "Strong" or r["status"] != board.NEW):
            continue
        out.append({"date": d, "time": "", "kind": "closing", "title": f'{r["company"]} closes', "company": r["company"],
                    "sub": r["title"], "href": "/discover"})
    return out


def _followups(apps: list[dict]) -> list[dict]:
    out = []
    for a in apps:
        d = _date_of(a.get("next_follow_up") or "")
        if d is None:
            continue
        out.append({"date": d, "time": "", "kind": "followup", "title": f'Follow up: {a["company"]}', "company": a["company"],
                    "sub": a["title"], "href": "/applications?tab=sent"})
    return out


# ------------------------------------------------------------------ pieces

def greeting_html(ctx: PageCtx, now: datetime, name: str, n_needs: int, new_since: int, interview: dict | None,
                  no_apps: bool) -> str:
    bits = [f"<b>{_plural(n_needs, 'thing needs', 'things need')} you</b>" if n_needs else "<b>Nothing needs you</b>"]
    if new_since:
        bits.append(f"{new_since} new {'role' if new_since == 1 else 'roles'} this week")
    if interview:
        bits.append(f"1 interview {_day_word(interview['date'], now.date())}")
    line = ", ".join(bits) + "."
    if no_apps:
        line += " Nothing sent yet."
    who = f", {escape(name)}" if name else ""
    ch = ctx.counts.get("checks")
    banner = views._banner(ch)
    # one way to start a check in the main area: the banner's Run now, else the phone Check now
    check = ('<button type="button" class="hm-checknow" data-open-checks>Check now</button>' if ch is not None and not banner else "")
    greet = (f'<section class="hm-greet" aria-label="Greeting"><div class="hm-gh"><h1>{views._greeting(now)}{who}</h1>{check}</div>'
             f'<p class="hm-sum">{line}</p></section>')
    checks = f'{banner}{views._check_card(ch)}'
    return greet + (f'<section class="hm-checks" aria-label="Check status">{checks}</section>' if checks else "")


def needs_tile(needs: list[dict], n_cos: int, now: datetime, n_email: int = 0) -> str:
    n = len(needs) + n_cos + n_email  # the nav badge's number: applications + companies + email asks
    if not n:
        return ('<section class="hm-calm" id="needsblock" aria-label="Needs you"><h2>Nothing needs you</h2>'
                '<p>Everything is moving. <a href="/needs">Open Needs you</a></p></section>')
    waits = [r["waited"] for r in needs if r.get("waited") is not None]
    since = ""
    if waits:
        since = f", oldest since {_day_word((now - timedelta(minutes=max(waits))).date(), now.date())}"
    rows = "".join(pages_board.needs_row(r) for r in needs[:3])
    rows = re.sub(r'href="(/live/[0-9a-f]+)"', r'href="\1?back=home"', rows)  # Back returns to Home
    if not rows:
        rows = f'<p class="hm-note">Companies that need a new link: {n_cos}.</p>'
    more = f'<a class="seeall" href="/needs">See all {n} in Needs you</a>' if n > 3 or n_cos else '<a class="seeall" href="/needs">See all in Needs you</a>'
    refs = " ".join([r["ref"] for r in needs] + [f"co{i}" for i in range(n_cos)])
    x = ('<button type="button" class="nbx" id="needshide" aria-label="Hide Needs you"><svg width="16" height="16" viewBox="0 0 16 16" '
         'fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" aria-hidden="true"><path d="M3.5 3.5l9 9M12.5 3.5l-9 9"/></svg></button>')
    return (f'<section class="hm-tile p hm-needs" id="needsblock" aria-label="Needs you" data-refs="{escape(refs)}">{x}'
            f'<div class="hm-nl"><h2>Needs you</h2><div class="hm-bignum">{n}</div>'
            f'<p>waiting on you{escape(since)}</p>{more}</div><div class="hm-nrows">{rows}</div></section>'
            f'<script src="{staticfiles.url("needs-hide.js")}"></script>')


def _bars(days: list[dict]) -> str:
    peak = max(x["n"] for x in days)
    w, h, bw = 280, 92, 24
    step = (w - bw) / 6
    out = [f'<svg class="hm-chart" viewBox="0 0 {w} {h + 22}" role="img" aria-label="New roles per day, last 7 days: '
           + escape(", ".join(f'{x["label"]} {x["n"]}' for x in days)) + '">']
    for i, x in enumerate(days):
        bh = max(6, round((h - 16) * x["n"] / peak)) if x["n"] else 4
        left = i * step
        y = h - bh
        out.append(f'<rect class="hm-bar{" t" if x["today"] else ""}" x="{left:.1f}" y="{y}" width="{bw}" height="{bh}" rx="{bw // 2}"/>')
        if x["today"] and x["n"]:
            out.append(f'<text class="val" x="{left + bw / 2:.1f}" y="{y - 5}" text-anchor="middle">{x["n"]}</text>')
        out.append(f'<text class="lab" x="{left + bw / 2:.1f}" y="{h + 15}" text-anchor="middle">{escape(x["label"])}</text>')
    out.append("</svg>")
    return "".join(out)


def roles_tile(rows: list[dict], d: dict, today: date) -> str:
    per = stats.first_seen_counts(d.get("roles", []))
    days = stats.last_days(per, today)
    week = sum(x["n"] for x in days)
    t = days[-1]["n"]
    big3 = f'<span class="hm-b3"><b>{t}</b><span>new today</span></span>'
    if not rows:
        dt = '<p class="hm-big0">No roles yet</p><p class="hm-sub">Run a check and the roles that pass your filters show up here.</p>'
    else:
        strong = sum(1 for r in rows if r["band"] == "Strong" and r["seen"] >= days[0]["date"])
        chart = _bars(days) if week else '<p class="hm-sub">No new roles in the last 7 days.</p>'
        dt = f'<div class="hm-stats"><div><b>{t}</b>today</div><div><b>{week}</b>this week</div><div><b>{strong}</b>Strong</div></div>{chart}'
    return (f'<section class="hm-tile y hm-t3" aria-label="New roles"><h3>New roles <a class="hm-lnk" href="/discover">Discover</a></h3>'
            f'<div class="hm-dt">{dt}</div>{big3}</section>')


def _ring(done: int, target: int) -> str:
    """"N of T" ring: dark stroke on the tile colour (never pink on pink). The text carries the numbers."""
    r = 42
    c = 2 * 3.14159265 * r
    frac = min(1.0, done / target) if target else 0.0
    return (f'<svg class="hm-ring" viewBox="0 0 104 104" role="img" aria-label="{done} of {target} applications sent this week">'
            f'<circle class="trk" cx="52" cy="52" r="{r}"/><circle class="prg" cx="52" cy="52" r="{r}" stroke-dasharray="{c * frac:.1f} {c:.1f}" '
            'transform="rotate(-90 52 52)"/>'
            f'<text x="52" y="58" text-anchor="middle">{done} of {target}</text></svg>')


def applied_tile(apps: list[dict], today: date, target: int, n_ready: int) -> str:
    dates = [d for d in (_date_of(a.get("submitted_at") or "") for a in apps) if d is not None]
    p = stats.applied_progress(dates, today, target)
    head = '<h3>Applied <a class="hm-lnk" href="/insights">Weekly trend</a></h3>'
    tgt = p["target"]
    big = f'{p["week"]} of {tgt}' if tgt else str(p["week"])
    b3 = f'<span class="hm-b3"><b>{big}</b><span>sent this week</span></span>'
    if not dates:
        dt = (f'<p class="hm-big0">{big} this week</p><p class="hm-sub">Your count and streak start with the first application.</p>')
        return f'<section class="hm-tile p hm-t3 hm-app" aria-label="Applied">{head}<div class="hm-dt">{dt}</div>{b3}</section>'
    per: dict[date, int] = {}
    for d in dates:
        per[d] = per.get(d, 0) + 1
    days = stats.last_days(per, today)
    dots = "".join(f'<i class="{"on" if x["n"] else ""}" title="{escape(x["label"])}"></i>' for x in days)
    line = f'{p["today"]} sent today' + (f' &middot; {p["streak"]}-day streak' if p["streak"] >= 2 else "")
    ring = _ring(p["week"], tgt) if tgt else f'<p class="hm-bignum sm">{p["week"]}</p><p class="hm-sub">sent this week</p>'
    nxt = ""
    if tgt and p["week"] < tgt:
        nxt += f'<p class="hm-sub">{tgt - p["week"]} more to hit your target</p>'
    elif tgt:
        nxt += '<p class="hm-sub">Target reached this week</p>'
    if n_ready:
        nxt += f'<p class="hm-next">Next: send {_plural(n_ready, "ready role")}</p>'
    dt = (f'<div class="hm-ringbox">{ring}</div><p class="hm-aline">{line}</p>'
          f'<div class="hm-dots" role="img" aria-label="Days with an application, {days[0]["label"]} to {days[-1]["label"]}">{dots}</div>'
          f'<p class="hm-dlab">{days[0]["label"]} to {days[-1]["label"]}</p>{nxt}')
    return f'<section class="hm-tile p hm-t3 hm-app" aria-label="Applied">{head}<div class="hm-dt">{dt}</div>{b3}</section>'


def pipeline_tile(apps: list[dict], followup: dict | None, today: date) -> str:
    n_sent = len(apps)
    head = '<h3>Pipeline <a class="hm-lnk" href="/applications">Applications</a></h3>'
    if not n_sent:
        dt = ('<p class="hm-sub hm-fills">Fills after your first send</p>'
              '<a class="hm-add" href="/applications?tab=sent#add">+ Add an application</a>')
        return (f'<section class="hm-tile g hm-t3" aria-label="Pipeline">{head}<div class="hm-dt">{dt}</div>'
                '<span class="hm-b3"><b>0</b><span>sent</span></span></section>')
    by = {"test": 0, "interview": 0, "offer": 0}
    for a in apps:
        k = a["key"]
        if k == "assessment":
            by["test"] += 1
        elif k in ("screen", "interview"):
            by["interview"] += 1
        elif k == "offer":
            by["offer"] += 1
    items = (("Sent", n_sent), ("Online test", by["test"]), ("Interview", by["interview"]), ("Offer", by["offer"]))
    if n_sent >= 10:
        rows = "".join(f'<div class="hm-prow"><span class="hm-pbar" style="width:{max(6, round(100 * n / n_sent))}%"></span>'
                       f'<span class="hm-pl"><b>{n}</b> {escape(lb)}</span></div>' for lb, n in items)
    else:
        rows = "".join(f'<div class="hm-prow flat"><span class="hm-pl"><b>{n}</b> {escape(lb)}</span></div>' for lb, n in items)
    nxt = ""
    if followup:
        when = "overdue" if followup["overdue"] else _day_word(date.fromisoformat(followup["date"]), today)
        nxt = f'<p class="hm-next">Next: follow up {escape(followup["company"])} {escape(when)}</p>'
    return (f'<section class="hm-tile g hm-t3" aria-label="Pipeline">{head}'
            f'<div class="hm-dt"><div class="hm-pipe">{rows}</div>{nxt}</div><span class="hm-b3"><b>{n_sent}</b><span>sent</span></span></section>')


def inbox_tile(summary: dict | None) -> str:
    if summary is None:
        return ('<section class="hm-tile b hm-t3" aria-label="Inbox"><h3>Inbox</h3><div class="hm-dt"><p class="hm-big0">Email not connected</p>'
                '<p class="hm-sub">Replies from companies will sort themselves here.</p>'
                '<a class="hm-add" href="/settings#email">Set up in Settings</a></div>'
                '<span class="hm-b3"><b>&ndash;</b><span>not connected</span></span></section>')
    inv, tests, nos, conf = (int(summary.get(k, 0) or 0) for k in ("invites", "tests", "nos", "to_confirm"))
    rows = "".join(f'<div class="hm-irow"><b>{n}</b> {escape(lb)}</div>'
                   for lb, n in (("Invites", inv), ("Online tests", tests), ("No's", nos), ("To confirm", conf)))
    return (f'<section class="hm-tile b hm-t3" aria-label="Inbox"><h3>Inbox <a class="hm-lnk" href="/needs">Review</a></h3><div class="hm-dt">'
            f'<p class="hm-inb"><b>{_plural(conf, "email")}</b> to confirm</p><div class="hm-ilist">{rows}</div></div>'
            f'<span class="hm-b3"><b>{conf}</b><span>to confirm</span></span></section>')


def ready_card(ready: list[dict]) -> str:
    if not ready:
        return ""
    rows = "".join(f'<li class="hm-li">{_av(r["company"])}<div class="hm-tx"><b>{escape(r["title"])} &middot; {escape(r["company"])}</b>'
                   f'<span>{"Form closed, re-open it first" if r.get("needs_reopen") else "Filled and tailored, waiting for your check"}</span></div>'
                   f'<a class="btn primary" href="/review/{escape(r["ref"])}?back=home">{"Re-open" if r.get("needs_reopen") else "Check and send"}'
                   f'<span class="sr"> {escape(r["company"])}</span></a></li>' for r in ready[:4])
    return (f'<section class="hm-card hm-ready" aria-label="Ready to check"><div class="hm-ch"><h2>Ready to check</h2>'
            f'<a href="/applications">See all {len(ready)} ready</a></div><ul class="hm-list">{rows}</ul></section>')


def top_matches(rows: list[dict], closes: dict[str, date] | None = None, today: date | None = None, limit: int = 4) -> list[dict]:
    """Roles to apply to: Strong/OK roles you can still pick, best fit first. ``closing`` is days until close (None if unknown)."""
    closes = closes or {}
    out = []
    for r in rows:
        if r["band"] in ("Strong", "OK") and r["status"] in AVAILABLE and r["pickable"]:
            c = closes.get(r.get("job_id", ""))
            days = (c - today).days if (c and today and c >= today) else None
            out.append({**r, "closes": c, "closing": days})
    out.sort(key=lambda r: -(r["rank"] if r["rank"] is not None else -1))
    return out[:limit]


def roles_card(rows: list[dict], closes: dict[str, date] | None = None, today: date | None = None) -> str:
    top = top_matches(rows, closes, today)
    if not top:
        return ""

    def sub(r: dict) -> str:
        bits = [escape(r["company"])]
        if r["closing"] is not None and r["closing"] <= 14:
            bits.append(f'<b>closes {r["closes"]:%a} {r["closes"].day}</b>')
        elif r["location"]:
            bits.append(escape(r["location"]))
        return " &middot; ".join(bits)
    items = "".join(
        f'<li class="hm-li">{_av(r["company"])}<div class="hm-tx"><b>{escape(r["title"])}</b><span>{sub(r)}</span></div>'
        + (f'<span class="hm-soon">Closing {"today" if r["closing"] == 0 else "tomorrow" if r["closing"] == 1 else f"in {r["closing"]} days"}</span>'
           if r["closing"] is not None and r["closing"] <= 7 else "")
        + f'<span class="hm-band {"s" if r["band"] == "Strong" else "o"}">{escape(r["band"])}</span>'
        f'<span class="hm-score" title="Match score">{r["rank"]}</span>'
        f'<button type="button" class="ghost js-pick" data-ref="{escape(r["ref"])}" aria-label="Pick {escape(r["title"])} at {escape(r["company"])}">Pick</button></li>'
        for r in top)
    return (f'<section class="hm-card hm-match" aria-label="Roles to apply to"><div class="hm-ch"><h2>Roles to apply to</h2>'
            f'<a href="/discover">Open Discover</a></div><p class="hm-sub hm-hint">Best fit first. Closing soon is flagged.</p>'
            f'<ul class="hm-list">{items}</ul></section>')


matches_card = roles_card  # the old name


def by_phrase(d: date, today: date) -> str:
    """When something closes, in words: today, by tomorrow, by <weekday> (2 to 6 days ahead), else by <Mon D>."""
    n = (d - today).days
    if n <= 0:
        return "today"
    if n == 1:
        return "by tomorrow"
    if n < 7:
        return f"by {d:%A}"
    return f"by {d:%b} {d.day}"


def focus_bar(ready: int, closing: dict | None, followup: dict | None, prep: dict | None, today: date, reopen: int = 0) -> str:
    """One or two true, non-zero facts as a sentence. Nothing to say: no bar."""
    clauses, href, label = [], "", ""
    if ready:
        all_reopen = reopen >= ready
        clauses.append(f'{"re-open and check" if all_reopen else "check and send"} the {_plural(ready, "ready application")}')
        href, label = "/applications", "Re-open and check" if all_reopen else "Check and send"
    if closing:
        clauses.append(f'apply to {escape(closing["company"])} {by_phrase(closing["date"], today)}')
        href, label = href or "/discover", label or "Open Discover"
    if followup:
        clauses.append(f'follow up with {escape(followup["company"])}')
        href, label = href or "/applications?tab=sent", label or "Open follow-ups"
    if prep:
        clauses.append(f'prepare for {escape(prep["title"])} {_day_word(prep["date"], today)}')
        href, label = href or "/applications?tab=sent", label or "Open applications"
    if not clauses:
        return ""
    text = clauses[0][:1].upper() + clauses[0][1:] + (f", then {clauses[1]}" if len(clauses) > 1 else "") + "."
    return (f'<section class="hm-focus" aria-label="This week\'s focus"><span class="hm-fl">Focus</span><p>{text}</p>'
            f'<a class="btn primary" href="{escape(href)}">{escape(label)}</a></section>')


def _item_label(it: dict, today: date) -> str:
    return f'{_day_word(it["date"], today).capitalize()}{" " + it["time"] if it["time"] else ""}'


def calendar_card(items: list[dict], today: date, ym: tuple[int, int]) -> str:
    y, m = ym
    first = date(y, m, 1)
    py, pm = stats.shift_month(y, m, -1)
    ny, nm = stats.shift_month(y, m, 1)
    head = (f'<div class="hm-calh"><a class="hm-ar" href="/?month={py}-{pm:02d}" aria-label="Previous month">&#8249;</a>'
            f'<span class="hm-mo">{first:%B %Y}</span><a class="hm-ar" href="/?month={ny}-{nm:02d}" aria-label="Next month">&#8250;</a></div>'
            + ("" if (today.year, today.month) == ym else '<p class="hm-tod"><a href="/">Back to this month</a></p>'))
    inmonth = [i for i in items if (i["date"].year, i["date"].month) == ym]
    if not inmonth:
        soon = sorted((i for i in items if today <= i["date"] <= today + timedelta(days=14)), key=lambda i: (i["date"], i["time"]))
        if soon:
            up = "".join(f'<li><span class="hm-when">{escape(_item_label(i, today))}</span><i class="dot {_KIND_TONE[i["kind"]]}"></i>'
                         f'<a href="{escape(i["href"])}">{escape(i["title"])}</a></li>' for i in soon[:6])
            body = f'<h3 class="hm-uph">Upcoming</h3><ul class="hm-up">{up}</ul>'
        else:
            body = '<p class="hm-sub">Nothing dated in the next 14 days.</p>'
        return f'<section class="hm-card hm-cal" aria-label="Calendar">{head}<p class="hm-none">Nothing dated this month</p>{body}</section>'
    by: dict[date, list[dict]] = {}
    for i in inmonth:
        by.setdefault(i["date"], []).append(i)
    cells = "".join(f'<span class="dh">{x}</span>' for x in ("MO", "TU", "WE", "TH", "FR", "SA", "SU"))
    for week in stats.month_weeks(y, m):
        for d in week:
            if d.month != m:
                cells += f'<span class="d o"><b>{d.day}</b><u></u></span>'
                continue
            ev = by.get(d, [])
            kinds = list(dict.fromkeys(e["kind"] for e in ev))
            dots = "".join(f'<i class="dot {_KIND_TONE[k]}"></i>' for k in kinds[:3])
            lbl = f"{d:%B} {d.day}" + (": " + "; ".join(e["title"] for e in ev) if ev else "")
            cells += f'<span class="d{" today" if d == today else ""}" aria-label="{escape(lbl)}"><b>{d.day}</b><u>{dots}</u></span>'
    present = {i["kind"] for i in inmonth}
    legend = "".join(f'<span><i class="dot {t}"></i>{lb}</span>' for k, lb, t in KINDS if k in present)
    return (f'<section class="hm-card hm-cal" aria-label="Calendar">{head}<div class="hm-cg">{cells}</div>'
            f'<div class="hm-legend">{legend}</div></section>')


def timeline_card(items: list[dict], happened: list[dict], today: date, now: datetime, upcoming: list[dict]) -> str:
    """Today's dated items with the current-time marker, then the next interviews/tests (prep) and what is due soon."""
    head = f'<div class="hm-ch"><h2>Today&#8217;s timeline</h2><span class="hm-pill">{now:%a} {now.day}</span></div>'

    def li(i: dict, when: str) -> str:
        tone = "p" if i["kind"] == "handoff" else _KIND_TONE.get(i["kind"], "y")
        sub = f'<span>{escape(i["sub"])}</span>' if i["sub"] else ""
        return (f'<li><span class="hm-when">{escape(when)}</span><a class="hm-ev {tone}" href="{escape(i["href"])}">'
                f'<b>{escape(i["title"])}</b>{sub}</a></li>')
    later = "".join(li(i, f'{i["date"]:%a} {i["date"].day}') for i in upcoming[:3])
    if not items:
        nxt = f'<span>Next: {escape(upcoming[0]["title"])} {escape(_item_label(upcoming[0], today).lower())}</span>' if upcoming else ""
        ev = "".join(f'<li><span class="hm-when">{escape(e["t"])}</span><div class="hm-ev"><b>{escape(e["head"])}</b><span>{escape(e["sub"])}</span></div></li>'
                     for e in happened)
        done = f'<h3 class="hm-uph">Happened today</h3><ul class="hm-tl">{ev}</ul>' if ev else ""
        soon = f'<h3 class="hm-uph">Coming up</h3><ul class="hm-tl">{later}</ul>' if later else ""
        return (f'<section class="hm-card hm-tlc" aria-label="Today">{head}'
                f'<div class="hm-quiet"><b>Nothing scheduled today.</b>{nxt}</div>{soon}{done}</section>')
    now_hm = f"{now:%H:%M}"
    timed = sorted((i for i in items if i["time"]), key=lambda i: i["time"])
    seq = [li(i, "Today") for i in items if not i["time"]]
    marker = f'<li class="hm-nowrow" aria-label="Now"><span class="hm-when"><em>{now_hm}</em></span><i></i></li>'
    placed = False
    for i in timed:
        if not placed and i["time"] > now_hm:
            seq.append(marker)
            placed = True
        seq.append(li(i, i["time"]))
    if not placed:
        seq.append(marker)
    return f'<section class="hm-card hm-tlc" aria-label="Today">{head}<ul class="hm-tl">{"".join(seq)}{later}</ul></section>'


def week_card(week: dict) -> str:
    """The Board's "Last 5 weeks" heat grid (new roles per day, days you applied), compact. Each day links to
    /discover?day=YYYY-MM-DD. Hidden when there is nothing to show (day one)."""
    cells_all = [c for w in week["grid"] for c in w["cells"]]
    if not any(c["n"] or c["applied"] for c in cells_all if not c["future"]):
        return ""
    head = "".join(f"<span>{c}</span>" for c in "SMTWTFS")
    rows = []
    for w in week["grid"]:
        cells = []
        for c in w["cells"]:
            if c["future"]:
                cells.append('<span class="cc fut" aria-hidden="true"></span>')
                continue
            d = date.fromisoformat(c["date"])
            lbl = f'{d:%b} {d.day}: {c["n"]} new {"role" if c["n"] == 1 else "roles"}' + (", you applied" if c["applied"] else "")
            cells.append(f'<a class="cc l{c["level"]}{" tod" if c["today"] else ""}" href="/discover?day={c["date"]}" aria-label="{escape(lbl)}">'
                         f'<span class="cd">{c["num"]}</span><b>{c["n"]}</b>{"<i class=ad></i>" if c["applied"] else ""}</a>')
        rows.append(f'<div class="crow"><span class="wk">{escape(w["label"])}</span>{"".join(cells)}</div>')
    return ('<section class="hm-card hm-week" aria-label="Last 5 weeks"><div class="hm-ch"><h2>This week</h2></div>'
            '<p class="hm-sub">New roles each day, last 5 weeks. Tap a day to see its roles.</p>'
            f'<div class="calendar"><div class="crow chd"><span class="wk"></span>{head}</div>{"".join(rows)}</div>'
            '<div class="legend"><span class="fm">Fewer <i class="sw h1"></i><i class="sw h2"></i><i class="sw h3"></i><i class="sw h4"></i> More new roles</span>'
            '<span><i class="ad2"></i> You applied</span></div></section>')


# ------------------------------------------------------------------ page

def render(ctx: PageCtx):
    db = ctx.db
    now = datetime.now().astimezone()
    today = now.date()
    b = pages_discover.board_data(ctx)
    rows, d = b["rows"], b["d"]
    apps = outcomes.list_applications(db)
    needs = ctx.needs
    ch = ctx.counts.get("checks")
    n_cos = ctx.counts.get("needs_cos", (ch or {}).get("run_link_n", 0)) or 0

    per = stats.first_seen_counts(d.get("roles", []))
    new_since = sum(x["n"] for x in stats.last_days(per, today))  # the same 7-day number the New roles tile shows

    events = _calendar_events(db)
    closes = close_map(db)
    closings = _closings(closes, rows, today)
    follows = _followups(apps)
    items = events + closings + follows
    interviews = sorted((e for e in events if e["kind"] == "interview" and today <= e["date"] <= today + timedelta(days=7)),
                        key=lambda e: (e["date"], e["time"]))
    ym = (today.year, today.month)
    mm = re.fullmatch(r"(\d{4})-(\d{2})", ctx.query.get("month", ""))
    if mm and 1 <= int(mm.group(2)) <= 12 and 1970 <= int(mm.group(1)) <= 2100:
        ym = (int(mm.group(1)), int(mm.group(2)))

    todays = [i for i in items if i["date"] == today or (i["kind"] == "followup" and i["date"] < today)]
    week_end = today + timedelta(days=7)
    soon = sorted((i for i in items if today < i["date"] <= week_end and i["kind"] in ("interview", "assessment", "followup")),
                  key=lambda i: (i["date"], i["time"]))
    future = sorted((i for i in items if today < i["date"] <= today + timedelta(days=30)), key=lambda i: (i["date"], i["time"]))
    upcoming = soon or future[:1]
    happened = [] if todays else board.timeline(db, new_n=b["ov"].get("new"))
    followup = next(iter(stats.followups_due(db.list_applications(), today, limit=1)), None)
    ready = board.review_rows(db, ctx.app.worker)

    close_soon = sorted((c for c in closings if c["date"] <= today + timedelta(days=5)), key=lambda c: c["date"])
    fdue = sorted((f for f in follows if f["date"] <= today), key=lambda f: f["date"])
    prep = next((e for e in sorted(events, key=lambda e: (e["date"], e["time"]))
                 if e["kind"] in ("interview", "assessment") and today <= e["date"] <= today + timedelta(days=3)), None)
    focus = focus_bar(len(ready), close_soon[0] if close_soon else None, fdue[0] if fdue else None, prep, today,
                      reopen=sum(1 for r in ready if r.get("needs_reopen")))

    greet = greeting_html(ctx, now, first_name(ctx), len(needs) + n_cos + int((ctx.counts or {}).get("needs_email", 0) or 0), new_since, interviews[0] if interviews else None, not apps)
    tiles = (roles_tile(rows, d, today) + applied_tile(apps, today, getattr(ctx.settings.web, "weekly_target", 5), len(ready))
             + pipeline_tile(apps, followup, today) + inbox_tile(inbox_summary(ctx)))
    body = (f'<div class="hm"><div class="hm-l">{greet}{focus}{needs_tile(needs, n_cos, now, int((ctx.counts or {}).get("needs_email", 0) or 0))}'
            f'<div class="hm-tiles">{tiles}</div>{ready_card(ready)}{roles_card(rows, closes, today)}</div>'
            f'<div class="hm-r">{calendar_card(items, today, ym)}{timeline_card(todays, happened, today, now, upcoming)}{week_card(board.week_panel(db, d))}</div></div>')
    return views.layout("Home", body, csrf=ctx.csrf, active="/", counts=ctx.counts, page="home",
                        scripts=("ui.js", "again.js", "signin.js", "formlink.js", "home.js"), styles=("home.css",))
