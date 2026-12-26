"""HTML pages (phone-first). Every value is escaped; no inline scripts; no external resources (see the CSP)."""

from __future__ import annotations

from datetime import datetime
from html import escape
from urllib.parse import quote

from .. import dashboard
from . import plain
from . import review as review_mod
from .board import STEPS, label

PAGE = 50
TABS = (("/", "Board", "roles", "board"), ("/queue", "Queue", "queue", "queue"), ("/needs", "Needs you", "needs", "needs"),
        ("/review", "Review", "review", "review"))
_SV = '<svg width="20" height="20" viewBox="0 0 20 20" fill="none" stroke="currentColor" stroke-width="1.8" aria-hidden="true">'
ICONS = {
    "board": _SV + '<rect x="3" y="3" width="6" height="6" rx="1.5"/><rect x="11" y="3" width="6" height="6" rx="1.5"/><rect x="3" y="11" width="6" height="6" rx="1.5"/><rect x="11" y="11" width="6" height="6" rx="1.5"/></svg>',
    "queue": _SV + '<path d="M4 5h12M4 10h12M4 15h7"/></svg>',
    "needs": _SV + '<circle cx="10" cy="7" r="3.2"/><path d="M4 17c1-3.3 3.3-5 6-5s5 1.7 6 5"/></svg>',
    "review": _SV + '<path d="M4 10.5l3.5 3.5L16 5.5"/></svg>',
    "device": _SV + '<rect x="6" y="2.5" width="8" height="15" rx="2"/><path d="M9 14.8h2"/></svg>',
    "manual": _SV + '<rect x="3" y="4" width="14" height="12" rx="2"/><path d="M3 7l7 5 7-5"/></svg>',
    "bell": '<svg width="18" height="18" viewBox="0 0 18 18" fill="none" stroke="currentColor" stroke-width="1.8" aria-hidden="true"><path d="M4 14h10l-1.5-2V8a3.5 3.5 0 0 0-7 0v4z"/><path d="M7.5 16.5a1.6 1.6 0 0 0 3 0"/></svg>',
    "search": '<svg width="18" height="18" viewBox="0 0 18 18" fill="none" stroke="currentColor" stroke-width="2" aria-hidden="true"><circle cx="8" cy="8" r="6"/><path d="M13 13l4 4"/></svg>',
    "check": '<svg width="14" height="14" viewBox="0 0 14 14" fill="none" stroke="currentColor" stroke-width="2.4" aria-hidden="true"><path d="M3 7.5l3 3 5-6"/></svg>',
    "lock": '<svg width="18" height="18" viewBox="0 0 18 18" fill="none" stroke="currentColor" stroke-width="1.8" aria-hidden="true"><rect x="4" y="8" width="10" height="8" rx="2"/><path d="M6 8V6a3 3 0 0 1 6 0v2"/></svg>',
    "down": '<svg width="12" height="12" viewBox="0 0 12 12" fill="none" stroke="currentColor" stroke-width="2" aria-hidden="true"><path d="M3 5l3 3 3-3"/></svg>',
}

HEAD_APP = ('<link rel="manifest" href="/static/manifest.webmanifest">'
            '<link rel="apple-touch-icon" href="/static/icon-180.png">'
            '<meta name="theme-color" content="#F4EFE6" media="(prefers-color-scheme: light)">'
            '<meta name="theme-color" content="#121114" media="(prefers-color-scheme: dark)">'
            '<meta name="apple-mobile-web-app-capable" content="yes"><meta name="mobile-web-app-capable" content="yes">'
            '<meta name="apple-mobile-web-app-title" content="Job applier">'
            '<meta name="apple-mobile-web-app-status-bar-style" content="default">')
LOGO = '<span class="logo">job<span>.</span>applier</span>'


def avatar(company: str) -> str:
    words = [w for w in "".join(c if c.isalnum() else " " for c in company).split() if w]
    ini = (words[0][0] + words[1][0]) if len(words) > 1 else (words[0][:2] if words else "?")
    return f'<span class="av c{sum(map(ord, company)) % 4}" aria-hidden="true">{escape(ini.upper())}</span>'


def layout(title: str, body: str, *, csrf: str = "", active: str = "", nav: bool = True, counts: dict | None = None,
           roles: int | None = None, scripts: tuple[str, ...] = (), aside: str = "") -> str:
    counts = counts or {}
    meta = f'<meta name="csrf-token" content="{escape(csrf)}">' if csrf else ""
    top = side = bottom = ""
    cls = "solo"
    if nav:
        cls = "app"
        c = dict(counts)
        if roles is not None:
            c["roles"] = roles
        need = c.get("needs", 0)
        bits = ([f"{roles} roles"] if roles is not None else []) + [f"{need} need you", f'{c.get("review", 0)} to review']
        top = (f'<header class="top">{LOGO}<span class="sr" id="counts">{" · ".join(bits)}</span>'
               f'<a class="iconbtn" href="/needs" aria-label="Alerts, {need} need you">{ICONS["bell"]}'
               f'{"<i></i>" if need else ""}</a></header>')
        # (href, name, count key, icon, badge colour)
        def link(href, name, key, icon, tone, tab=False):
            n = c.get(key, 0) if key else 0
            badge = f'<span class="badge {tone}">{n}</span>' if n and not (tab and key == "roles") else ""
            cur = ' aria-current="page"' if href == active else ""
            return f'<a class="{"tab" if tab else "nav"}" href="{href}"{cur}>{ICONS[icon]}<span class="nl">{escape(name)}</span>{badge}</a>'
        tones = {"roles": "", "queue": "g", "needs": "", "review": "g"}
        daily = "".join(link(h, n, k, i, tones[k]) for h, n, k, i in TABS)
        lists = (link("/applied", "Applied", "", "review", "") + link("/manual", "Manual-only", "", "manual", "")
                 + link("/devices", "Devices", "", "device", ""))
        foot = _foot(c)
        side = (f'<nav class="side" aria-label="Main">{LOGO}<div class="navh">Daily</div>{daily}<div class="navh">Lists</div>{lists}'
                f'<div class="foot">{foot}</div></nav>')
        bottom = f'<nav class="tabs" aria-label="Main">{"".join(link(h, n, k, i, "p", True) for h, n, k, i in TABS)}</nav>'
    inner = (f'{top}{side}<div class="col"><main>{body}</main>{aside}</div>{bottom}{_checks_panel(counts) if nav else ""}' if nav
             else f'<main class="solo-card">{LOGO}{body}</main>')
    return ('<!DOCTYPE html>\n<html lang="en"><head><meta charset="utf-8">'
            '<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">'
            f'<meta name="robots" content="noindex">{HEAD_APP}{meta}<title>{escape(title)}</title>'
            f'<link rel="stylesheet" href="/static/app.css"></head><body class="{cls}">'
            f'{inner}'
            '<script src="/static/board.js" defer></script>' + ('<script src="/static/checks.js" defer></script>' if nav else "")
            + "".join(f'<script src="/static/{escape(n)}" defer></script>' for n in scripts) + '</body></html>\n')


def _day_words(ch: dict, scope_word: str = "full check") -> str:
    """'today's full check' / 'the Dec 24 full check'."""
    if ch.get("scope") == "scheduled" and scope_word == "full check":
        scope_word = "check"
    return f"today's {scope_word}" if ch.get("today") else f"the {ch.get('day', '')} {scope_word}".replace("  ", " ")


def _running_bits(run: dict) -> tuple[str, str, int]:
    """(title, sub line, percent) for a check in progress."""
    if run.get("stopping"):
        return "Stopping...", "Finishing the companies already started", 100
    if run.get("starting") or not run.get("total"):
        return "Starting the check...", "", 0
    pct = min(100, round(100 * run["done"] / run["total"]))
    return (f"Checking {run['done']} of {run['total']}",
            f"{_plural(run['new'], 'new role', 'new roles')} so far", pct)


def _battery_note(b: dict | None) -> str:
    if not b or not b.get("on_battery"):
        return ""
    pct = f" ({b['percent']}%)" if b.get("percent") is not None else ""
    return f'<p class="warn pk" data-ck="battery"><b>On battery{pct}.</b> Plug in and keep the lid open.</p>'


def _check_dot(ch: dict) -> tuple[str, str]:
    """(dot class, text) for the last full check. Runs without per-company results fall back to the run summary counts."""
    if ch["state"] == "red":
        return "rd", f'{len(ch["not_checked"])} not checked'
    if ch["state"] == "amber":
        return "am", f'{ch["unread"]} not checked'
    if ch.get("of"):
        return "gr", f'All {ch["of"]} read'
    n, r = ch.get("sum_of", 0), ch.get("sum_read", 0)
    if n and r < n:
        return "am", f"{r} of {n} read"
    return "gr", f"All {n} read" if n else "Done"


def _foot(c: dict) -> str:
    """Sidebar footer: last full check + status dot + Check now, or the running check with Stop."""
    ch = c.get("checks")
    worker = '' if c.get("worker") else '<div class="mut2"><span class="dot off"></span>Viewing only · worker is off</div>'
    if not ch:
        return worker
    run = ch.get("running")
    state = f'<span id="chkstate" data-running="{1 if run else 0}" hidden></span>'
    if run:
        t, sub, pct = _running_bits(run)
        return (f'{state}{worker}<div class="l1"><b data-ck="title">{escape(t)}</b></div><div data-ck="sub">{escape(sub)}</div>'
                f'<div class="prog"><i data-ck="bar" style="width:{pct}%"></i></div>{_battery_note(ch.get("battery"))}'
                '<button type="button" class="stop" data-stop>Stop</button>')
    if ch["state"] == "none":
        last = f'<div class="l1">No full check yet</div>'
    else:
        dot, txt = _check_dot(ch)
        last = (f'<div class="l1">Last full check: {escape(ch["when"])}</div>'
                f'<div class="stl"><span class="dotc {dot}"></span>{escape(txt)}</div>')
    return f'{state}{worker}{last}<button type="button" class="cn" data-open-checks>Check now</button>'


def _checks_panel(counts: dict | None) -> str:
    """The Check now popover (desktop) / bottom sheet (phone): one markup, two looks."""
    ch = (counts or {}).get("checks")
    if not ch:
        return ""
    run = ch.get("running")
    off = " disabled" if run else ""
    retry = (f'<div class="opt"><div class="rt"><b>Retry not-checked ({ch["retry_n"]})</b>'
             '<span>Only the ones that can be tried again now</span></div>'
             f'<button type="button" class="pill" data-start="retry"{off}>Start</button></div>') if ch["retry_n"] else ""
    busy = '<p class="warn pk">A check is already running. It has to finish (or be stopped) first.</p>' if run else ""
    return ('<div class="chkscrim" id="chkscrim" hidden></div>'
            '<div class="chkpop" id="chkpop" hidden role="dialog" aria-label="Check now"><h2>Check now</h2>' + busy +
            '<div class="opt rec"><div class="rt"><b>Daily check</b>'
            f'<span>The same companies the daily run reads · all {ch["active"]} · can take a couple of hours</span></div>'
            f'<button type="button" class="pill" data-start="daily"{off}>Start</button></div>' + retry +
            '<p class="warn">Daily check: keep your Mac open and plugged in until it finishes.</p>'
            '<p class="mut small" id="chkmsg" role="status"></p></div>')


def _banner(ch: dict | None) -> str:
    """Amber when companies were left unread, red when the run stopped early; nothing when all is well or running."""
    if not ch or ch.get("running"):
        return ""
    ico = '<span class="ico" aria-hidden="true">!</span>'
    if ch["state"] in ("none", "healthy"):  # lowest priority: nothing else to say, but no check has run today
        if not ch.get("nocheck"):
            return ""
        return ('<div class="ban info" id="checkbanner"><span class="ico" aria-hidden="true">i</span><div class="tx"><b>No check has run today.</b>'
                '<span>Your Mac may have been asleep at 08:30.</span></div><div class="bt">'
                '<button type="button" class="pill" data-start="daily">Run now</button></div></div>')
    if ch["state"] == "red":
        when = "Today's" if ch["today"] else f"The {ch['day']}"
        return (f'<div class="ban red" id="checkbanner">{ico}<div class="tx"><b>{when} check stopped early.</b>'
                f'<span>Only {ch["checked"]} of {ch["total"]} companies were checked.</span></div><div class="bt">'
                '<button type="button" class="pill" data-start="resume">Run again</button>'
                '<a class="ghost" href="/needs#unchecked">See which</a></div></div>')
    n, x, y, w = ch["unread"], ch["retry_n"], ch["run_link_n"], ch["wait_n"]
    bits = ([f"{x} can be retried now"] if x else []) + ([f"{w} {'after' if x else 'can be retried after'} {ch['retry_after']}"] if w else []) \
        + ([f"{y} {'needs' if y == 1 else 'need'} a new link"] if y else [])
    z = ch.get("silent_n", 0)
    if z:  # read fine, but showing no jobs: counted with "need a new link" everywhere else, so say so here
        bits.append(f"{z} other{'' if z == 1 else 's'} showing no jobs for 2 weeks")
    sub = " · ".join(bits)
    sub = sub[0].upper() + sub[1:] if sub else ""
    head = f"{n} {'company wasn' if n == 1 else 'companies weren'}'t checked in {_day_words(ch)}."
    retry = f'<button type="button" class="pill" data-start="retry">Retry the {x}</button>' if x else ""
    return (f'<div class="ban" id="checkbanner">{ico}<div class="tx"><b>{escape(head)}</b><span>{escape(sub)}</span></div>'
            f'<div class="bt">{retry}<a class="ghost" href="/needs#unchecked">See which</a></div></div>')


def _check_card(ch: dict | None) -> str:
    """Phone only: 'Last full check ... Check now' under the banner (or the running check with Stop)."""
    if not ch:
        return ""
    run = ch.get("running")
    if run:
        t, sub, pct = _running_bits(run)
        return (f'<div class="chkcard mobonly running"><div class="ct"><b data-ck="title">{escape(t)}</b>'
                f'<span data-ck="sub">{escape(sub)}</span></div><div class="prog"><i data-ck="bar" style="width:{pct}%"></i></div>'
                f'{_battery_note(ch.get("battery"))}<button type="button" class="stop" data-stop>Stop</button></div>')
    if ch["state"] == "none":
        left = '<b>No full check yet</b>'
    else:
        dot, txt = _check_dot(ch)
        left = f'<b>Last full check {escape(ch["when"])}</b><span><span class="dotc {dot}"></span>{escape(txt)}</span>'
    return (f'<div class="chkcard mobonly"><div class="ct">{left}</div>'
            '<button type="button" class="cardbtn" data-open-checks>Check now</button></div>')


def pill(status: str, message: str = "") -> str:
    return (f'<span class="st st-{escape(status)}">{escape(label(status))}</span>'
            + (f'<small class="msg">{escape(message)}</small>' if message and status != "new" else ""))


def _why(r: dict, max_years: int) -> str:
    if r.get("maybe"):
        return f'{r["maybe"]}. Not counted in All; it is listed here so it is never missed.'
    bits = ["Technical title", "location confirmed"]
    if r["years"]:
        bits.append(f'asks for {r["years"]}' + (f", within your {max_years}-year limit" if max_years else ""))
    else:
        bits.append("no years requirement stated")
    out = ", ".join(bits)
    return out[0].upper() + out[1:]


_APPLY = {"direct": "Direct link to this posting", "general": "Company careers page (find the role there)", "none": "No link saved"}


def _card(r: dict, max_years: int = 0) -> str:
    text = " ".join((r["company"], r["title"], r["location"])).lower()
    url = dashboard.safe_url(r["url"]) if r["url"] else ""
    box = (f'<label class="pickarea"><input type="checkbox" class="pick" aria-label="Select {escape(r["title"])}"><span class="check">{ICONS["check"]}</span></label>'
           if r["pickable"] else
           f'<span class="pickarea"><input type="checkbox" class="pick" disabled aria-label="Not selectable"><span class="check">{ICONS["check"]}</span></span>')
    meta = " · ".join([escape(r["location"] or "location n/a"), escape(r["posted"] or "date: n/a"),
                       escape(str(r["years"]) if r["years"] else "years not stated")])
    place = escape(r["location"] or "location n/a")
    short = escape(plain.short_location(r["location"]) or "location n/a")
    flags = "".join(f'<span class="tag">{escape(f)}</span>' for f in r["flags"])
    yrs = f'<span class="tag">{escape(str(r["years"]))}</span>' if r["years"] else ""
    internship = '<span class="tag">Internship</span>' if r.get("intern") else ""
    if r.get("maybe"):
        internship += f'<span class="tag">{escape(r["maybe"])}</span>'
    posted = short_date(r["iso"])
    when = f'<span class="when">{escape(posted)}</span>' if posted else ""
    apply_how = f'{plain.ats_name(r.get("source", ""))} · {_APPLY.get(r.get("link", ""), "")}'.strip(" ·")
    return (f'<li class="job" data-ref="{escape(r["ref"])}" data-company="{escape(r["company"].lower())}" '
            f'data-cname="{escape(r["company"])}" data-title="{escape(r["title"])}" data-loc="{escape(r["location"].lower())}" '
            f'data-text="{escape(text)}" data-pct="{r["pct"] if r["pct"] is not None else -1}" '
            f'data-posted="{escape(short_date(r["iso"]))}" data-iso="{escape(r["iso"])}" data-flags="{len(r["flags"])}" data-new="{1 if r["new"] else 0}" '
            f'data-intern="{1 if r.get("intern") else 0}" data-maybe="{1 if r.get("maybe") else 0}" data-maybewhy="{escape(r.get("maybe") or "")}" data-status="{escape(r["status"])}" '
            f'data-pickable="{1 if r["pickable"] else 0}" data-url="{escape(url)}" data-meta="{meta}" data-place="{place}" '
            f'data-years="{escape(str(r["years"]) if r["years"] else "")}" data-why="{escape(_why(r, max_years))}" '
            f'data-apply="{escape(apply_how)}" data-flaglist="{escape(" · ".join(r["flags"]))}">'
            f'{box}{avatar(r["company"])}<div class="rt"><button type="button" class="rowtitle js-details">{escape(r["title"])}</button>'
            f'<span class="sub"><span class="cn">{escape(r["company"])}</span><span class="pl" title="{place}"> · {short}</span>'
            f'<span class="dt"> · {escape(posted or "date n/a")}</span></span>'
            f'<span class="tags">{internship}{yrs}{flags}</span><span class="stcell">{pill(r["status"], r["message"])}</span></div>{when}</li>')


def short_date(iso: str, fallback: str = "") -> str:
    """'2026-12-18' -> 'Dec 18' (with the year when it is not this year)."""
    try:
        d = datetime.strptime(iso[:10], "%Y-%m-%d")
    except (ValueError, TypeError):
        return fallback
    return f"{d:%b} {d.day}" + ("" if d.year == datetime.now().year else f", {d.year}")


def _greeting(now: datetime) -> str:
    h = now.hour
    return "Good morning" if h < 12 else "Good afternoon" if h < 18 else "Good evening"


def _plural(n: int, one: str, many: str) -> str:
    return f"{n} {one if n == 1 else many}"


def _cards(ov: dict) -> str:
    out = []
    days = ov.get("days") or []
    if days:
        peak = max(n for _l, n in days) or 1
        bars = "".join('<i' + (' class="k"' if i == len(days) - 1 else '')
                       + f' style="height:{max(6, round(100 * n / peak))}%" title="{escape(l)}: {n}"></i>'
                       for i, (l, n) in enumerate(days))
        out.append('<article class="pc y"><h3>New roles</h3><div class="stats">'
                   f'<div class="stat"><b>{ov["new"]}</b><small>last run</small></div><div class="stat"><b>{ov["week"]}</b><small>this week</small></div>'
                   f'<div class="stat"><b>{ov["total"]}</b><small>on board</small></div></div>'
                   f'<div class="bars" role="img" aria-label="New roles per day, last 14 days">{bars}</div>'
                   f'<div class="axis"><span>{escape(days[0][0])}</span><span>today</span></div></article>')
    pp = ov.get("pipe")
    if pp is not None:
        step = lambda n, t, k="": f'<div class="step {k}"><b>{n}</b><span>{t}</span></div>'  # noqa: E731
        out.append('<article class="pc p"><h3>Applications</h3>'
                   f'<p class="note">{pp["picked_week"]} picked this week · nothing is sent without your “submit”</p><div class="funnel">'
                   + step(pp["selected"], "Selected") + step(pp["tailoring"], "Tailoring") + step(pp["needs"], "Needs<br>you", "k")
                   + step(pp["review"], "Review") + step(pp["sent"], "Sent") + '</div></article>')
    ru = ov.get("rules")
    if ru is not None:
        out.append('<article class="pc g mini"><div><h3>Your rules</h3><div class="stats">'
                   f'<div class="stat"><b>{ru["pass"]}</b><small>pass</small></div><div class="stat"><b>{ru["senior"]}</b><small>too senior</small></div>'
                   f'<div class="stat"><b>{ru["tech"]}</b><small>not technical</small></div></div></div>'
                   '<svg class="shape" width="120" height="104" viewBox="0 0 150 130" aria-hidden="true"><path d="M10 10h130L75 125z" fill="#7F9A55"/></svg></article>')
    cv = ov.get("cover")
    if cv is not None:
        man = f'<div class="stat"><b>{cv["manual"]}</b><small>manual-only</small></div>' if cv.get("manual") is not None else ""
        out.append('<article class="pc b mini"><div><h3>Coverage</h3><div class="stats">'
                   f'<div class="stat"><b>{cv["companies"]}</b><small>companies</small></div><div class="stat"><b>{cv["ok"]}</b><small>boards read</small></div>{man}</div></div>'
                   '<svg class="shape" width="120" height="112" viewBox="0 0 150 140" aria-hidden="true"><path d="M75 5l14 38 40-10-25 33 33 25-41 4 3 41-24-33-24 33 3-41-41-4 33-25-25-33 40 10z" fill="#7C94CC"/></svg></article>')
    if not out:
        return ""
    top = "".join(out[:2])
    rest = "".join(out[2:])
    return f'<div class="cardgrid"><div class="cards2">{top}</div>' + (f'<div class="row2">{rest}</div>' if rest else "") + "</div>"


def _aside(needs: list[dict], tl: list[dict], now: datetime, link_n: int = 0, followups: int = 0) -> str:
    items = "".join(
        f'<div class="need"><span class="ic">{ICONS["lock"]}</span><div>{escape(r["text"])}<small>{escape(r["company"])}'
        + (f' · {escape(_waited(r))}' if _waited(r) else "") + f'</small></div><a class="open" href="/live/{escape(r["ref"])}">Open</a></div>'
        for r in needs[:4])
    more = f'<p class="sub"><a href="/needs">See all {len(needs)}</a></p>' if len(needs) > 4 else ""
    if link_n:
        items += (f'<div class="need"><span class="ic">{ICONS["lock"]}</span><div>{link_n} '
                  f'{"company needs" if link_n == 1 else "companies need"} a new link<small>Fix them on the Needs you page</small></div>'
                  '<a class="open" href="/needs#unchecked">Open</a></div>')
    fu = (f'<p class="sub"><a href="/applied">{_plural(followups, "follow-up", "follow-ups")} due</a></p>' if followups else "")
    nh = ('<section class="rpanel"><h2>Needs you</h2><p class="sub">Tap Open to finish it from here.</p>'
          + (items + more if items else '<p class="sub">Nothing needs you right now.</p>') + fu + "</section>")
    ev = "".join(f'<div class="ev {escape(e["kind"])}"><span class="t">{escape(e["t"])}</span><b>{escape(e["head"])}</b>'
                 f'<span>{escape(e["sub"])}</span></div>' for e in tl)
    today = (f'<section class="rpanel"><h2>Today</h2><p class="sub">{now:%A, %B} {now.day}</p>'
             + (f'<div class="tl">{ev}</div>' if ev else '<p class="sub">Nothing has happened yet today.</p>')
             + '<button type="button" id="go2" class="big" disabled>Tailor &amp; apply 0 selected</button></section>')
    return f'<aside class="right">{nh}{today}</aside>'


def board_page(rows: list[dict], d: dict, *, csrf: str, worker: bool, counts: dict | None = None, ov: dict | None = None,
               needs: list[dict] | None = None, tl: list[dict] | None = None, max_years: int = 0, name: str = "") -> str:
    counts = dict(counts or {})
    ov = ov or {}
    unconf = len(d.get("unconfirmed", []))
    maybe_rows = list(d.get("maybe_rows", []))
    n_maybe = len(maybe_rows)
    now = datetime.now().astimezone()
    note = "" if worker else '<p class="warn">Viewing only: the worker is off, so nothing will be tailored.</p>'
    n_new = sum(1 for r in rows if r["new"])
    n_int = sum(1 for r in rows if r.get("intern"))
    chips = "".join(f'<button type="button" class="chip{" on" if k == "all" else ""}" data-chip="{k}">{t}</button>'
                    for k, t in (("all", f"All · {len(rows)}"), ("new", f"New · {n_new}"), ("intern", f"Internships · {n_int}"),
                                 ("unselected", "Not selected"), ("selected", "Selected"), ("stretch", "Stretch"),
                                 ("maybe", f"Maybe · {n_maybe}")))
    scope = "".join(f'<button type="button" class="chip{" on" if k == "all" else ""}" data-scope="{k}" aria-pressed="{"true" if k == "all" else "false"}">{t}</button>'
                    for k, t in (("all", "All"), ("roles", "Roles"), ("companies", "Companies"), ("cities", "Cities")))
    heads = "".join(f'<button type="button" data-sort="{k}">{t}</button>' for k, t in
                    (("company", "Company"), ("title", "Role"), ("loc", "Location"), ("posted", "Posted"), ("pct", "Match")))
    companies = sorted({r["company"] for r in rows}, key=str.lower)
    need_n = counts.get("needs", 0)
    review_n = counts.get("review", 0)
    parts = []
    run = counts.get("run")
    warn = ""
    ch = counts.get("checks")
    if ch and ch.get("running"):
        parts.append("A check is running. New roles show up here as they are found.")
    elif ch and ch["state"] == "red" and ov.get("new"):
        parts.append(f"{_plural(ov['new'], 'new role', 'new roles')} so far.")
    elif run and run.get("bad") and ch and ch["state"] != "none":
        parts.append(f"Last full check: {run['day'] if not run['today'] else 'today'}.")  # the banner above says the rest
    elif run and run.get("bad"):
        parts.append(f"Last full check: {run['day'] if not run['today'] else 'today'}.")
        warn = (f'<p class="runwarn"><span class="runpill">Only {run["ok"]} of {run["attempted"]} boards could be read '
                '(network problem)</span> New roles may be missing.</p>')
    elif run and run["today"] and ov.get("new") is not None:
        parts.append(f"Today's full check found {_plural(ov['new'], 'new role', 'new roles')} across {run['ok']} boards.")
    elif run:
        parts.append(f"Last full check: {run['day']}." + (f" {_plural(ov['new'], 'new role', 'new roles')} on the board." if ov.get("new") else ""))
    elif ov.get("new"):
        parts.append(f"{_plural(ov['new'], 'new role', 'new roles')} on the board.")
    parts.append(f"{len(rows)} pass your rules{f' plus {n_maybe} maybe' if n_maybe else ''}, "
                 f"{_plural(len(needs or []), 'application needs', 'applications need')} you, "
                 f"and {review_n} {'is' if review_n == 1 else 'are'} ready for your review.")
    tiles = ("".join(
        f'<a class="tile {c}" href="{h}"{a}><b>{n}</b><span>{t}</span></a>' for c, h, a, n, t in (
            ("y", "#board", ' data-chip-link="new"', n_new, "New"), ("p", "/needs", "", need_n, "Need you"),
            ("g", "/review", "", review_n, "To review"), ("b", "/queue", "", counts.get("queue", 0), "In queue"))))
    body = (
        f'{note}<div class="bp"><div class="toprow"><label class="search">{ICONS["search"]}'
        '<input type="search" id="filter" placeholder="Search roles, companies, cities" aria-label="Search roles, companies, cities" enterkeyhint="search">'
        f'<span class="scope"><span aria-hidden="true">In:</span>{scope}</span></label>'
        f'<a class="iconbtn deskonly" href="/needs" aria-label="Alerts, {need_n} need you">{ICONS["bell"]}{"<i></i>" if need_n else ""}</a></div>'
        f'<section class="hello"><h1>{_greeting(now)}{(", " + escape(name.strip()[:40])) if name.strip() else ""}</h1>{_banner(ch)}<p class="lead">{escape(" ".join(parts))}</p>{warn}{_check_card(ch)}</section>'
        f'<div class="tiles">{tiles}</div>{_cards(ov)}'
        '<div class="lists"><section class="rolesec" id="roles">'
        f'<div class="lh"><h2>Roles <span class="mut" id="rolecount">{len(rows)}</span></h2>'
        f'<button type="button" class="pill" id="sortpill" aria-label="Change sort order">Newest first {ICONS["down"]}</button></div>'
        f'<div class="chips">{chips}<button type="button" class="chip" id="openmore">More</button></div>'
        f'<p class="sr" id="sorthint"></p><div class="sortrow" id="sortrow">{heads}</div>'
        f'<ul class="list" id="board">{"".join(_card(r, max_years) for r in rows + maybe_rows)}</ul>'
        '<p id="empty" class="mut" hidden>No roles match.</p>'
        '<div class="more-row"><span class="mut small" id="total"></span>'
        '<button type="button" id="showmore" class="ghost" hidden>Show 50 more</button></div></section>'
        '<section class="detsec"><div class="lh"><h2>Role details</h2></div>'
        '<div class="sheet detwrap" id="detailsheet" role="dialog" aria-label="Role details"><div class="det">'
        '<h3 id="d-title">Pick a role</h3><div class="co" id="d-co"></div><div class="tags" id="d-tags"></div>'
        '<dl class="kv"><dt>Posted</dt><dd id="d-posted"></dd><dt>Experience</dt><dd id="d-exp"></dd>'
        '<dt>Why it\'s here</dt><dd id="d-why"></dd><dt>Apply</dt><dd id="d-apply"></dd></dl>'
        '<p class="mut small" id="d-status"></p>'
        '<div class="acts"><button type="button" class="pill" id="d-select" aria-pressed="false">Select</button>'
        '<a id="d-open" class="ghost" target="_blank" rel="noopener noreferrer">Open posting ↗</a>'
        '<button type="button" class="ghost js-close mobonly">Close</button></div></div></div></section></div>'
        '</div>'
        '<div id="bar" class="bar" hidden><span id="selcount">0 selected</span>'
        '<button type="button" id="selnone" class="clear">Clear</button>'
        '<button type="button" id="go" class="go primary">Tailor &amp; apply 0</button></div>'
        # sheets
        '<div class="sheet" id="moresheet" hidden role="dialog" aria-label="More filters"><div class="panel">'
        '<h2>More filters</h2><label>Company<select id="f-company"><option value="">Any</option>'
        + "".join(f'<option value="{escape(c.lower())}">{escape(c)}</option>' for c in companies) + '</select></label>'
        '<label>Location contains<input type="search" id="f-loc" placeholder="e.g. Toronto"></label>'
        '<label>Posted within<select id="f-posted"><option value="">Any time</option><option value="7">7 days</option>'
        '<option value="14">14 days</option><option value="30">30 days</option></select></label>'
        '<label class="chk"><input type="checkbox" id="f-flags"> Only roles with stretch flags</label>'
        '<label>Sort<select id="f-sort"><option value="newest">Newest</option><option value="company">Company</option>'
        '<option value="pct">Match</option></select></label>'
        '<label class="chk"><input type="checkbox" id="group"> Group by company</label>'
        f'<p><a href="/unconfirmed">Location unconfirmed ({unconf})</a> · <a href="/manual">Manual-only companies</a></p>'
        '<button type="button" class="primary js-close">Done</button></div></div>'
        '<div class="sheet" id="confirmsheet" hidden role="dialog" aria-label="Confirm"><div class="panel">'
        '<h2 id="c-head">Tailor &amp; apply</h2><ul id="c-list"></ul>'
        '<p>The Mac will tailor and fill these. Nothing is submitted until you type submit on each one.</p>'
        '<p class="btnrow"><button type="button" class="ghost js-close">Cancel</button> <button type="button" id="c-start" class="primary">Start</button></p>'
        '<p id="msg" role="status" class="mut"></p></div></div>')
    return layout("Job board", body, csrf=csrf, active="/", counts=counts, roles=len(rows),
                  aside=_aside(needs or [], tl or [], now, (ch or {}).get("link_n", 0), counts.get("followups_due", 0)))


def unconfirmed_page(d: dict, *, csrf: str, counts: dict | None = None) -> str:
    items = d.get("unconfirmed", [])
    li = "".join(f'<li class="card"><span class="co">{escape(r["company"])}</span><b>{escape(r["title"])}</b>'
                 f'<span class="mut">{escape(r["location"])}</span></li>' for r in items)
    return layout("Location unconfirmed", f'<h1 class="ph">Location unconfirmed <small>{len(items)}</small></h1>'
                  f'<p class="mut">Not counted on the board until the place is confirmed. Read only.</p><ul class="cards">{li}</ul>',
                  csrf=csrf, active="/", counts=counts)


def _steps(status: str) -> str:
    """Five pastel pills: Selected > Tailoring > Filling > Waiting for you / Review > Sent."""
    at = {"selected": 0, "tailoring": 1, "filling": 2, "needs_you": 3, "needs_human": 3, "ready_to_review": 3, "submitted": 4}.get(status, -1)
    fourth = "Waiting for you" if status in ("needs_you", "needs_human") else "Ready to review" if status == "ready_to_review" else "Review"
    names = ("Selected", "Tailoring", "Filling", fourth, "Sent")
    tone = " wait" if status in ("needs_you", "needs_human") else " ok" if status in ("ready_to_review", "submitted") else ""
    return ('<ol class="steps" aria-label="Progress">' + "".join(
        f'<li class="{"done" if i < at else ("now" + tone) if i == at else ""}"'
        + (' aria-current="step"' if i == at else "") + f'>{n}</li>' for i, n in enumerate(names)) + "</ol>")


def queue_card(r: dict) -> str:
    cancel = (f'<button type="button" class="ghost js-cancel" data-ref="{escape(r["ref"])}">Cancel</button>'
              if r["status"] == "selected" else "")
    extra = f'<a class="btn primary" href="/live/{escape(r["ref"])}">Open</a>' if r["status"] == "needs_you" else ""
    if r.get("needs_reopen"):
        extra = f'<a class="btn primary" href="/review/{escape(r["ref"])}">Re-open</a>'
        r = {**r, "message": review_mod.REOPEN_LINE}
    return (f'<li class="card qrow" data-ref="{escape(r["ref"])}">{avatar(r["company"])}<div class="qb"><div class="l1"><span class="co">{escape(r["company"])}</span> '
            f'{pill(r["status"])}</div><b>{escape(r["title"])}</b>{_steps(r["status"])}'
            f'<span class="mut small">{escape(r["message"])}</span><div class="btnrow">{extra} {cancel}</div></div></li>')


def queue_page(rows: list[dict], *, csrf: str, worker: bool, counts: dict | None = None) -> str:
    note = "" if worker else '<p class="warn">Viewing only: the worker is off.</p>'
    empty = '<p class="mut empty" id="qempty"' + (" hidden" if rows else "") + '>Nothing selected. Pick jobs on the <a href="/">board</a>.</p>'
    return layout("Queue", f'<h1 class="ph">Queue</h1>{note}{empty}'
                  f'<ul class="cards" id="queue" aria-live="polite">{"".join(queue_card(r) for r in rows)}</ul>',
                  csrf=csrf, active="/queue", counts=counts)


def _span(minutes: float) -> str:
    return (f"{minutes:.0f} min" if minutes < 120 else f"{minutes / 60:.0f} hours" if minutes < 2880
            else f"{minutes / 1440:.0f} days")


def _waited(r: dict) -> str:
    bits = []
    if r.get("waited") is not None:
        bits.append("just now" if r["waited"] < 1 else f"waiting {_span(r['waited'])}")
    if r.get("expires") is not None:
        bits.append(f"hand-off ends in {r['expires']:.0f} min")
    return ", ".join(bits)


def _fix_row(i: int, r: dict) -> str:
    return (f'<div class="fx" data-id="{escape(r["id"])}">{avatar(r["name"])}<div class="rt"><b>{escape(r["name"])}</b>'
            f'<span class="why">{escape(r["reason"])}</span></div><div class="acts"><button type="button" class="ghost" data-fix>Fix link</button></div>'
            '<form class="fixform" hidden><input type="url" name="url" inputmode="url" autocapitalize="off" autocorrect="off" '
            'spellcheck="false" placeholder="Paste the careers page address (https://...)" aria-label="New careers link" required>'
            '<button type="submit" class="pill" data-fixtest>Check link</button>'
            '<button type="button" class="pill" data-fixsave hidden>Save</button>'
            '<button type="button" class="ghost" data-fixcancel>Cancel</button>'
            '<span class="fixmsg" role="status"></span></form>'
            '<div class="exits"><button type="button" class="tbtn" data-exit="snooze">Snooze 7 days</button>'
            '<button type="button" class="tbtn" data-exit="stop" data-sure="Stop tracking this company? It will be marked inactive in your company sheet.">Stop tracking</button>'
            '<button type="button" class="tbtn" data-exit="manual" data-sure="Move this company to your manual-only list?">Manual-only</button></div></div>')


def _name_cell(r: dict, i: int = 0, reason: bool = True, off: str = "") -> str:
    if r.get("retry_after"):
        act = f'<span class="later">Retry after {escape(r["retry_after"])}</span>'
    else:
        act = f'<button type="button" class="tbtn" data-retry="{escape(r["id"])}"{off}>Retry</button>'
    return (f'<div data-name="{escape(r["name"].lower())}" data-i="{i}"><span class="n"><b>{escape(r["name"])}</b>'
            + (f'<span>{escape(r["reason"])}</span>' if reason else "") + f'</span>{act}</div>')


def _unchecked(ch: dict) -> str:
    """Every company the latest check could not read, grouped by what to do about it. Nothing is left out."""
    if not ch or not (ch.get("unread") or ch.get("link_n")):
        return ""
    run = ch.get("running")
    off = " disabled" if run else ""
    nl, rt, nc = ch["need_link"], ch["retry"] + ch["wait"], ch["not_checked"]
    rt.sort(key=lambda i: i["name"].lower())
    red = ch["state"] == "red"
    when = _day_words(ch)
    out = ['<section class="sec am2" id="unchecked">']
    if nc:
        out.append(f'<div class="sh"><h2>Not checked · {len(nc)}{" (check stopped early)" if red else ""}</h2>'
                   f'<button type="button" class="pill" data-start="resume"{off}>Run again</button></div>'
                   '<p class="sub2">Run again covers every company below, and only those.</p>'
                   f'<label class="search cfilter">{ICONS["search"]}<input type="search" id="cfilter" placeholder="Find a company" '
                   'aria-label="Find a company"></label>'
                   f'<div class="cg clip" id="ncgrid">{"".join(_name_cell(r, i, r["reason"] != "Check stopped early", off) for i, r in enumerate(nc))}</div>'
                   f'<p class="mobonly"><button type="button" class="tbtn" id="showall" hidden>Show all {len(nc)}</button></p>')
    elif ch["unread"]:
        out.append(f'<div class="sh"><h2>Companies not checked · {ch["unread"]}</h2></div>'
                   f'<p class="sub2">These weren\'t read in {escape(when)}. {ch["read"]} of {ch["of"]} were.</p>')
    else:
        out.append(f'<div class="sh"><h2>Companies to look at · {ch["link_n"]}</h2></div>'
                   '<p class="sub2">These were read, but have not shown any jobs.</p>')
    if nl:
        out.append(f'<div class="grp"><h3>Need a new link · {len(nl)}</h3>'
                   '<p class="sub2">Paste the careers page address, check it and save. That company is checked again right away. '
                   'Or hide it, stop tracking it, or move it to your manual-only list.</p>'
                   + "".join(_fix_row(i, r) for i, r in enumerate(nl)) + "</div>")
    if rt:
        ready = len(ch["retry"])
        out.append(f'<div class="grp"><div class="sh"><h3>Didn\'t load this time · {len(rt)}</h3>'
                   + (f'<button type="button" class="pill" data-retry-all{off}>Retry all {ready}</button>' if ready else "")
                   + f'</div><div class="cg">{"".join(_name_cell(r, 0, True, off) for r in rt)}</div></div>')
    out.append('</section>')
    return "".join(out)


def needs_page(rows: list[dict], *, csrf: str, counts: dict | None = None) -> str:
    ch = (counts or {}).get("checks") or {}
    unread = ch.get("unread", 0)
    link_only = 0 if unread else ch.get("link_n", 0)
    if rows:
        apps = ('<section class="sec pk"><div class="sh"><h2>Applications · ' + str(len(rows)) + '</h2></div>'
                '<p class="sub2">Finish these so the app can carry on.</p>' + "".join(
            f'<div class="fx"><span class="ic2">{ICONS["lock"]}</span><div class="rt"><b>{escape(r["text"])}</b>'
            f'<span>{escape(r["company"])}: {escape(r["title"])}' + (f' · {escape(_waited(r))}' if _waited(r) else "") + '</span></div>'
            f'<div class="acts"><a class="open" href="/live/{escape(r["ref"])}">Open</a>'
            + (f'<button type="button" class="ghost js-signal" data-act="skip" data-ref="{escape(r["ref"])}">Skip</button>'
               if r.get("waiting") else "") + '</div></div>' for r in rows) + "</section>")
    else:
        apps = ""
    bits = []
    if rows:
        bits.append(f"{_plural(len(rows), 'application needs', 'applications need')} you.")
    if unread:
        bits.append(("Today's check stopped early, so " if ch["state"] == "red" and ch["today"] else "") +
                    (f"{unread} companies weren't checked." if unread != 1 else "1 company wasn't checked."))
    if link_only:
        bits.append(f"{link_only} {'company needs' if link_only == 1 else 'companies need'} a new link.")
    empty = "" if (rows or unread or link_only) else '<p class="mut empty">Nothing needs you right now.</p>'
    sub = f'<p class="mut">{escape(" ".join(bits))}</p>' if bits else ""
    return layout("Needs you", f'<h1 class="ph">Needs you</h1>{sub}{empty}{apps}{_unchecked(ch)}<p id="msg" role="status"></p>',
                  csrf=csrf, active="/needs", counts=counts)


def review_page(rows: list[dict], *, csrf: str, counts: dict | None = None) -> str:
    li = "".join(f'<li class="card qrow">{avatar(r["company"])}<div class="qb"><span class="co">{escape(r["company"])}</span><b>{escape(r["title"])}</b>'
                 f'{"<span class='mut small'>Form closed; re-open it first.</span>" if r.get("needs_reopen") else ""}'
                 f'<div class="btnrow"><a class="btn primary" href="/review/{escape(r["ref"])}">{"Re-open" if r.get("needs_reopen") else "Review"}</a></div></div></li>' for r in rows)
    body = ('<h1 class="ph">Review</h1><p class="mut">Filled applications waiting for you. Nothing is sent until you type submit.</p>'
            '<p class="small"><a href="/applied">Applied</a> · <a href="/devices">Devices</a></p>'
            + (f'<ul class="cards">{li}</ul>' if rows else '<p class="mut">Nothing to review yet.</p>'))
    return layout("Review", body, csrf=csrf, active="/review", counts=counts)


def live_page(ref: str, company: str, title: str, reason: str, interactive: bool, *, csrf: str,
              counts: dict | None = None) -> str:
    ref_e = escape(ref)
    if not interactive:
        body = (f'<h1>{escape(company)}</h1><p>{escape(title)}</p><p class="mut">This job is not waiting at a step right now.</p>'
                '<p><a href="/needs">Back</a></p>')
        return layout("Live view", body, csrf=csrf, active="/needs", counts=counts)
    keys = "".join(f'<button type="button" class="ghost js-key" data-key="{k}">{t}</button>'
                   for k, t in (("Enter", "Enter"), ("Tab", "Tab"), ("Backspace", "Backspace"), ("ScrollUp", "Scroll up"),
                                ("ScrollDown", "Scroll down"), ("Back", "Back")))
    body = (f'<h1>{escape(company)}</h1><p class="reason"><b>{escape(reason)}</b></p>'
            '<p class="mut">Tap the page where you would click (a checkbox, a field), type below, then press Continue.</p>'
            f'<div id="live" class="livebox" data-ref="{ref_e}"><div class="frame"><img id="frame" alt="The browser page on the Mac" width="390" height="260"></div>'
            '<p id="framestatus" class="mut small" role="status">Loading the page...</p>'
            '<div class="typerow"><input id="typebox" autocapitalize="off" autocorrect="off" autocomplete="off" spellcheck="false" '
            'enterkeyhint="send" aria-label="Text to type"><button type="button" id="typego" class="pill">Type</button></div>'
            '<label class="chk"><input type="checkbox" id="hidetext"> Hide what I type</label>'
            f'<div class="keys">{keys}</div>'
            '<p class="btnrow"><button type="button" class="js-signal primary" data-act="continue" data-ref="' + ref_e + '">Continue</button> '
            f'<button type="button" class="ghost js-signal" data-act="skip" data-ref="{ref_e}">Skip this job</button></p>'
            '<p id="msg" role="status"></p></div><p><a href="/needs">Back</a></p>')
    return layout("Live view", body, csrf=csrf, active="/needs", counts=counts, scripts=("live.js",))


def review_detail_page(ref: str, company: str, title: str, view: dict, *, status: str, message: str, can_act: bool,
                       csrf: str, counts: dict | None = None, reopen: bool = False) -> str:
    ref_e = escape(ref)
    files = view["files"]
    q = quote
    shots = "".join(f'<a href="/review/{ref_e}/file/{escape(q(n))}"><img class="shot" alt="Filled form" src="/review/{ref_e}/file/{escape(q(n))}"></a>'
                    for n in files["shots"]) or '<p class="mut">No screenshot was saved.</p>'
    rows = "".join(
        f'<tr class="{"rv " if r["review"] else ""}{"chg" if r.get("changed") else ""}">'
        f'<td data-th="Field">{escape(r["label"])}</td><td data-th="Value">{escape(r["value"])}</td>'
        f'<td data-th="Source">{escape(review_mod.source_label(r["source"], r["note"]))}</td>'
        f'<td data-th="Why check">{("Changed since you reviewed it. " if r.get("changed") else "") + ("Check this: " + escape(review_mod.plain_note(r["note"])) if r["review"] else "")}</td></tr>'
        for r in view["rows"])
    table = ('<div class="scroll panelbox"><table class="plan stackable"><thead><tr><th>Field</th><th>Value</th><th>Source</th><th>Review</th></tr></thead>'
             f'<tbody>{rows}</tbody></table></div>') if rows else '<p class="mut">No fill plan is saved for this job.</p>'
    manual = "".join(f'<li><b>{escape(m["label"])}</b> <span class="mut">{escape(m["note"])}</span></li>' for m in view["manual"])
    links = []
    if files["resume"]:
        links.append(f'<a class="btn ghostlink" href="/review/{ref_e}/file/{escape(q(files["resume"]))}" target="_blank" rel="noopener noreferrer">Tailored resume (PDF)</a>')
    if files["cover"]:
        links.append(f'<a class="btn ghostlink" href="/review/{ref_e}/file/{escape(q(files["cover"]))}" target="_blank" rel="noopener noreferrer">Cover note</a>')
    empty = view["state"].get("required_empty") or []
    gate = ""
    if empty:
        gate = ('<div class="gate"><p class="warn"><b>Required fields are still empty:</b></p><ul>'
                + "".join(f"<li>{escape(str(x))}</li>" for x in empty)
                + '</ul><label class="chk"><input type="checkbox" id="ack"> I filled these myself in the live view</label>'
                f'<p><a class="btn primary" href="/live/{ref_e}">Open live view</a></p></div>')
    acks = review_mod.ack_panel(view.get("acks") or [])
    has_plan = bool(view.get("plan"))
    off = "" if can_act and has_plan else " disabled"
    note = "" if can_act else '<p class="warn">Viewing only: the worker is off, so nothing can be submitted from here.</p>'
    if can_act and not has_plan:
        note = f'<p class="warn">{escape(review_mod.PLAN_UNAVAILABLE)}</p>'
    if reopen and can_act:  # nothing is open behind this review: one line and one button, no submit box
        note = (f'<p class="warn" id="reopennote">{escape(review_mod.REOPEN_LINE)}</p>'
                '<p><button type="button" id="reopenbtn" class="primary">Re-open</button></p>')
    body = (f'<h1>{escape(company)}</h1><p>{escape(title)}</p>'
            f'<p id="outcome" role="status" class="outcome" data-status="{escape(status)}">{escape(message)}</p>{note}'
            f'<div id="rv" data-ref="{ref_e}" data-plan="{escape(view.get("plan_hash") or "")}" data-blocked="{1 if empty else 0}">'
            f'<h2>The filled form</h2><div class="shots panelbox">{shots}</div>'
            f'<h2>What was filled</h2>{table}'
            f'<h2>Left for you</h2>' + (f'<ul>{manual}</ul>' if manual else '<p class="mut">Nothing left for you.</p>')
            + f'<p class="btnrow">{" ".join(links)}</p>' + ("" if reopen and can_act else f"{gate}{acks}")
            + ('<div class="actions"><button type="button" id="holdbtn" class="ghost">Hold</button> <button type="button" id="skipbtn" class="ghost">Skip</button></div></div>'
               if reopen and can_act else
            '<div class="actions"><button type="button" id="submitbtn" class="primary"' + off + '>Submit</button> '
            f'<button type="button" id="holdbtn" class="ghost"{off}>Hold</button> <button type="button" id="skipbtn" class="ghost"{off}>Skip</button></div></div>')
            + ('' if reopen and can_act else '<div class="sheet" id="submitsheet" hidden role="dialog" aria-label="Confirm submit"><div class="panel">'
            f'<h2>Submit to {escape(company)}?</h2><p>This sends the application. Type <b>submit</b> to confirm.</p>'
            '<input id="word" autocapitalize="none" autocorrect="off" autocomplete="off" spellcheck="false" aria-label="Type submit">'
            '<p class="btnrow"><button type="button" class="ghost js-close">Cancel</button> <button type="button" id="dosubmit" class="primary" disabled>Submit</button></p>'
            '<p id="smsg" role="status" class="mut"></p></div></div>'))
    return layout("Review", body, csrf=csrf, active="/review", counts=counts, scripts=("review.js",))


def devices_page(devs: list, current_id: str, *, csrf: str, counts: dict | None = None) -> str:
    li = "".join(f'<li class="card"><div class="qb"><b>{escape(d.label or "Device")}</b>'
                 f'<span class="mut small">Paired {escape(d.created_at[:10])} · last seen {escape(d.last_seen[:16].replace("T", " "))}'
                 f'{" · this device" if d.id == current_id else ""}</span></div></li>' for d in devs)
    body = ('<h1 class="ph">Devices</h1><p class="mut">Phones and computers paired with this app.</p>'
            f'<ul class="cards">{li}</ul>'
            '<p><button type="button" class="ghost" id="signoutall">Sign out all devices</button></p>'
            '<p class="mut small">Every device, including this one, has to pair again with a new code from the Mac.</p>'
            '<p id="msg" role="status" class="mut"></p>')
    return layout("Devices", body, csrf=csrf, active="/devices", counts=counts, scripts=("devices.js",))


def manual_page(rows: list[dict], removed: list[dict], *, csrf: str, counts: dict | None = None) -> str:
    def cell(url: str) -> str:
        u = dashboard.safe_url(url) if url else ""
        return (f'<a href="{escape(u)}" rel="noopener noreferrer" target="_blank">{escape(url)}</a>' if u else escape(url))
    li = "".join(
        f'<li class="card manrow">{avatar(r.get("company", ""))}<div class="qb"><b>{escape(r.get("company", ""))}</b><span class="mut">{escape(r.get("location_note", ""))}</span>'
        f'<span>{cell(r.get("website_or_contact_page", ""))}</span><span>{escape(r.get("email", ""))}</span>'
        f'<span class="mut small">{escape(r.get("note", ""))}</span></div></li>' for r in rows)
    body = (f'<h1>Manual-only companies <small>{len(rows)}</small></h1>'
            '<p class="mut">No job board: apply by email or through the contact page. Nothing is fetched for these.</p>'
            + (f'<ul class="cards">{li}</ul>' if rows else '<p class="mut">No manual-only companies are listed.</p>'))
    if removed:
        body += ('<h2>Removed from the list</h2><ul class="cards">' + "".join(
            f'<li class="card"><b>{escape(r["company"])}</b><span class="mut">{escape(r["reason"])}</span></li>' for r in removed) + "</ul>")
    return layout("Manual-only companies", body, csrf=csrf, active="/", counts=counts)


def pair_page(message: str = "") -> str:
    msg = f'<p class="warn">{escape(message)}</p>' if message else ""
    return layout("Pair this device", (
        '<h1>Pair this device</h1><p>Enter the 6-digit pairing code. Get one on the Mac with '
        '<code>./run web pair</code>, or open <code>http://127.0.0.1:8765/pair/new</code> on the Mac.</p>' + msg
        + '<form method="post" action="/pair" class="pairform"><input name="code" inputmode="numeric" autocomplete="one-time-code" '
        'pattern="[0-9]{6}" maxlength="6" required aria-label="pairing code" autofocus>'
        '<button class="primary" type="submit">Pair</button></form>'), nav=False)


def pair_new_page(code: str = "") -> str:
    if code:
        body = (f'<h1>Pairing code</h1><p class="code">{escape(code)}</p>'
                '<p>Valid 10 minutes, one use. Enter it on the new device at <b>/pair</b>.</p>')
    else:
        body = ('<h1>New pairing code</h1><form method="post" action="/pair/new">'
                '<button class="primary" type="submit">Show a pairing code</button></form>')
    return layout("Pairing code", body, nav=False)


def error_page(title: str, message: str) -> str:
    return layout(title, f"<h1>{escape(title)}</h1><p>{escape(message)}</p>", nav=False)
