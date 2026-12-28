"""The Board page (redesign A111): banner, one Needs-you block, grouped roles with a details pane, the Pick bar and the
"This week" section. Every value is escaped; no inline scripts. Filtering, grouping and the day filter run in board.js
over the rows rendered here."""

from __future__ import annotations

import json
import re
from datetime import date, datetime
from html import escape

from .. import dashboard, link_add
from . import board, outcomes, pages_addlink, plain, staticfiles, views
from .views import ICONS, _APPLY, _banner, _card, _check_card, _gave_reason, _plural, _why, avatar, need_phrase, short_date

AVAILABLE = ("new", "failed", "cancelled", "skipped")  # a role in any other state is already in Applications
BEST_NOTE = "Strong, score 50 and up"
WORTH_NOTE = "OK, score 34 to 49"
HINT = ("Pick the roles you want by ticking them. A bar then offers Tailor &amp; apply. "
        "Nothing is sent until you check it and type submit.")


def _day_label(iso: str) -> str:
    try:
        d = date.fromisoformat(iso)
    except ValueError:
        return iso
    return f"{d:%b} {d.day}"


def noform_buttons(ref: str, url: str, *, full: bool, again: bool = False) -> str:
    """"No form found" (A114): Give the form link is the main action; Open the posting, Mark as applied and Dismiss are
    the other three. On the Board and Applications the last two sit behind a small "More" so a narrow row stays short;
    on Needs you and the hand-off page (``full``) every option is shown. ``ref`` is already escaped."""
    main = f'<button type="button" class="primary js-formlink" data-ref="{ref}" aria-expanded="false">Give the form link</button>'
    link = (f'<a class="btn ghostlink" href="{escape(url)}" target="_blank" rel="noopener noreferrer">Open the posting</a>' if url else
            f'<button type="button" class="ghost js-again" data-ref="{ref}">Try again</button>')
    applied = f'<button type="button" class="ghost js-applied" data-ref="{ref}">Mark as applied</button>'
    dismiss = f'<button type="button" class="ghost js-dismiss" data-ref="{ref}">Dismiss</button>'
    if full:
        extra = f' <button type="button" class="ghost js-again" data-ref="{ref}">Try again</button>' if again and url else ""
        return f'{main} {link} {applied} {dismiss}{extra}'
    return f'{main} {link} <details class="nmore"><summary>More</summary><div class="nmorebox">{applied} {dismiss}</div></details>'


def action_buttons(r: dict, *, full: bool) -> str:
    """The action-named button(s) for a Needs-you row. ``full`` adds the quiet options (Mark as applied, Skip)."""
    k = board.needs_kind(r)
    ref = escape(r["ref"])
    if k["kind"] == "stopped":
        out = f'<button type="button" class="primary js-again" data-ref="{ref}">Resume</button>'
        return out + (f' <button type="button" class="ghost js-skipjob" data-ref="{ref}">Skip</button>' if full else "")
    if k["kind"] == "noform":
        return noform_buttons(ref, r.get("url") or "", full=full)
    if k["kind"] == "signin":
        host = escape(plain.safe_host(r.get("host", "")))
        return (f'<button type="button" class="primary js-login" data-ref="{ref}" data-host="{host}" data-form="{escape(k["form"])}" aria-expanded="false">'
                f'{escape(k["action"])}</button>' + (f' <button type="button" class="ghost js-signal" data-act="skip" data-ref="{ref}">Skip</button>' if full else ""))
    if k["kind"] == "confirm":
        host = escape(plain.safe_host(r.get("host", "")))
        return (f'<button type="button" class="primary js-acct" data-ref="{ref}" data-host="{host}">Create account</button> '
                f'<button type="button" class="ghost js-signal" data-act="skip" data-ref="{ref}">Skip</button>')
    return f'<a class="btn primary" href="/live/{ref}">{escape(k["action"])}</a>' + (
        f' <button type="button" class="ghost js-signal" data-act="skip" data-ref="{ref}">Skip</button>' if full and r.get("waiting") else "")


def needs_row(r: dict, *, full: bool = False) -> str:
    k = board.needs_kind(r)
    waited = escape(views._waited(r))
    m = board._Q.search(r["text"])
    change = (f'has {m.group(1)} question{"" if m.group(1) == "1" else "s"} for you' if m else f'needs you ({k["chip"].lower()})')
    return (f'<div class="nrow k-{k["kind"]}" id="a-{escape(r["ref"])}" data-ref="{escape(r["ref"])}" data-status="needs" '
            f'data-name="{escape(r["company"])}" data-change="{escape(change)}"><div class="ntxt"><div class="nhead"><b>{escape(r["company"])}</b>'
            f'<span class="nrole">{escape(r["title"])}</span><span class="kchip">{escape(k["chip"])}</span>'
            f'<span class="mut small">{waited}</span><span class="chgtag small" hidden><i></i>New since <span class="chgat"></span></span></div>'
            f'<div class="nline">{escape(r["text"])}</div>'
            + (f'<div class="small mut pprog">{escape(r["progress"]["line"])}</div>' if r.get("progress") else "") + '</div>'
            f'<div class="nact">{action_buttons(r, full=full)}</div><span class="mut small" data-again-msg role="status"></span></div>')


def needs_block(needs: list[dict], n_cos: int, progress: dict | None) -> str:
    n = len(needs) + n_cos
    head_note = need_phrase(len(needs), n_cos) or ""  # "N need you: X applications, Y companies" (the shared wording)
    sub = ""
    if len(needs) and n_cos:
        sub = f'{_plural(len(needs), "application", "applications")}, {_plural(n_cos, "company", "companies")}'
    elif len(needs):
        sub = _plural(len(needs), "application", "applications")
    elif n_cos:
        sub = f'{_plural(n_cos, "company", "companies")} need a new link'
    rows = "".join(needs_row(r) for r in needs[:3])
    more = f'<a class="seeall" href="/needs">See all {n}</a>' if n else ""
    if not rows:
        rows = '<p class="nline quiet">Nothing needs you right now.</p>'
    elif len(needs) > 3:
        rows += f'<p class="small mut more3"><a href="/needs">{len(needs) - 3} more on the Needs you page</a></p>'
    line = board.progress_line(progress) if progress else ""
    prog = (f'<p class="inprog"><b>In progress:</b> {escape(line)} <a href="/applications">Applications</a></p>' if line else "")
    _ = head_note
    refs = " ".join([r["ref"] for r in needs] + [f"co{i}" for i in range(n_cos)])
    if not n:
        return f'<section class="needsblk" id="needsblock" aria-label="Needs you"><div class="nbh"><h2>Needs you</h2></div>{rows}{prog}</section>'
    hide = (f'<button type="button" class="nbx" id="needshide" aria-label="Hide Needs you">'
            '<svg width="16" height="16" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.8" '
            'stroke-linecap="round" aria-hidden="true"><path d="M3.5 3.5l9 9M12.5 3.5l-9 9"/></svg></button>')
    # data-refs lists every item (not just the three shown) so the choice is stored with what was there.
    # The script sits right after the block (external, so CSP-safe) and hides it before first paint.
    return (f'<section class="needsblk" id="needsblock" aria-label="Needs you" data-refs="{escape(refs)}"><div class="nbh"><h2>Needs you'
            f' <span class=nbadge>{n}</span></h2><span class="mut">{escape(sub)}</span>{more}{hide}</div>{rows}{prog}</section>'
            f'<script src="{staticfiles.url("needs-hide.js")}"></script>')


def _bars(week: dict) -> str:
    cmp_ = week["compare"]
    days = cmp_["days"]
    peak = max([x["this"] or 0 for x in days] + [x["last"] for x in days] + [1])
    top = max(6, -(-peak // 6) * 6)
    cols = []
    for x in days:
        last_h = round(100 * x["last"] / top)
        this = x["this"]
        this_h = round(100 * (this or 0) / top)
        lbl = (f'{_day_label(x["date"])}: {this} new {"role" if this == 1 else "roles"}, last week {x["last"]}' if this is not None
               else f'{_day_label(x["date"])}: not yet, last week {x["last"]}')
        cols.append(
            f'<button type="button" class="dcol{" tod" if x["today"] else ""}" data-day="{x["date"]}"{" disabled" if this is None else ""} aria-label="{escape(lbl)}">'
            f'<span class="pair"><i class="pb-last" style="height:{max(last_h, 2 if x["last"] else 0)}%"></i>'
            f'<i class="pb-this" style="height:{max(this_h, 2 if this else 0)}%">{f"<em>{this}</em>" if this else ""}</i></span>'
            f'<span class="dl"><b>{x["letter"]}</b><small>{x["num"]}</small></span></button>')
    mid = top // 2
    ax = f'<div class="yax" aria-hidden="true"><span>{top}</span><span>{mid}</span><span>0</span></div>'
    busiest = ""
    t = cmp_["today_n"]
    if t and t >= max(x["this"] or 0 for x in days):
        busiest = "Today is the busiest day this week."
    return (f'<article class="wc wbars"><h3>New roles per day</h3><p class="sub">{busiest}</p>'
            f'<div class="wstats"><div class="ws g"><b>{t}</b><span>today</span></div>'
            f'<div class="ws g"><b>{cmp_["this_total"]}</b><span>this week</span></div>'
            f'<div class="ws"><b>{cmp_["last_total"]}</b><span>last week</span></div></div>'
            f'<div class="chart" role="group" aria-label="New roles per day, this week against last week">{ax}<div class="dcols">{"".join(cols)}</div></div>'
            '<div class="legend"><span><i class="sw g"></i> This week</span><span><i class="sw t"></i> Last week, same day</span>'
            '<span class="hl2">Click or tap a day to list its roles</span></div></article>')


def _calendar(week: dict) -> str:
    grid = week["grid"]
    head = "".join(f"<span>{c}</span>" for c in "SMTWTFS")
    rows = []
    for w in grid:
        cells = []
        for c in w["cells"]:
            if c["future"]:
                cells.append('<span class="cc fut" aria-hidden="true"></span>')
                continue
            lbl = f'{_day_label(c["date"])}: {c["n"]} new {"role" if c["n"] == 1 else "roles"}' + (", you applied" if c["applied"] else "")
            cells.append(f'<button type="button" class="cc l{c["level"]}{" tod" if c["today"] else ""}" data-day="{c["date"]}" aria-label="{escape(lbl)}">'
                         f'<span class="cd">{c["num"]}</span><b>{c["n"]}</b>{"<i class=ad></i>" if c["applied"] else ""}</button>')
        rows.append(f'<div class="crow"><span class="wk">{escape(w["label"])}</span>{"".join(cells)}</div>')
    return (f'<article class="wc wcal"><h3>Last 5 weeks</h3><p class="sub">New roles each day. Click or tap a day to see them.</p>'
            f'<div class="calendar"><div class="crow chd"><span class="wk"></span>{head}</div>{"".join(rows)}</div>'
            '<div class="legend"><span class="fm">Fewer <i class="sw h1"></i><i class="sw h2"></i><i class="sw h3"></i><i class="sw h4"></i> More new roles</span>'
            '<span><i class="ad2"></i> You applied</span></div></article>')


def _after(week: dict) -> str:
    tone = {"applied": "g", "assessment": "b", "interview": "g", "offer": "gs"}
    tiles = "".join(f'<a class="at at-{tone[x["key"]]}" href="/applications?tab=sent&stage={x["key"]}"><b>{x["n"]}</b><span>{escape(x["label"])}</span></a>'
                    for x in week["after"])
    fu = week["followups"]
    items = ""
    for f in fu:
        when = _day_label(f["date"])
        try:
            d = date.fromisoformat(f["date"])
            sub = "overdue" if f["overdue"] else "today" if d == date.today() else "tomorrow" if (d - date.today()).days == 1 else f"{d:%a}"
        except ValueError:
            sub = ""
        sent = f'Sent {outcomes.short_date(f["sent"])}. ' if f["sent"] else ""
        items += (f'<li class="fu{" od" if f["overdue"] else ""}"><div class="fd"><b>{escape(when)}</b><small>{escape(sub)}</small></div>'
                  f'<div class="fm2"><b>{escape(f["company"])}</b><span>{sent}{escape(f["note"])}</span></div>'
                  f'<a class="btn ghost" href="/applications?tab=sent&q={escape(f["company"])}">Follow up<span class="sr"> with {escape(f["company"])}</span></a></li>')
    fup = (f'<article class="wc wfu"><h3>Follow-ups due <span class="cnt">{len(fu)}</span></h3><ul>{items}</ul></article>' if fu else "")
    return (f'<article class="wc wafter"><h3>After you apply</h3><p class="sub">Where your sent applications are. Click or tap one to see them.</p>'
            f'<div class="atiles">{tiles}</div></article>{fup}')


def _today(tl: list[dict], now: datetime) -> str:
    ev = []
    for e in reversed(tl or []):
        st, ref = e.get("status", ""), e.get("ref", "")
        kind = e.get("kind", "")
        if st in ("needs_you", "interrupted", "needs_human"):
            act = '<a class="ea" href="/needs">Needs you &#8250;</a>'
        elif st == "ready_to_review":
            act = f'<a class="ea" href="/review/{escape(ref)}">Check and send</a>'
        elif st == "submitted":
            act = '<a class="ea" href="/applications?tab=sent">View</a>'
        elif st == "run":
            act = '<a class="ea" href="#" data-chip-link="new">Show new</a>'
        else:
            act = ""
        ev.append(f'<li class="ev {escape(kind)}"><span class="t">{escape(e["t"])}</span><i class="dot" aria-hidden="true"></i>'
                  f'<div class="et"><b>{escape(e["head"])}</b><span>{escape(e["sub"])}</span></div>{act}</li>')
    body = f'<ul class="tl">{"".join(ev)}</ul>' if ev else '<p class="sub">Nothing has happened yet today.</p>'
    return (f'<article class="wc wtoday"><h3>Today</h3><p class="sub">{now:%A, %B} {now.day}</p>{body}</article>')


def _week(week: dict | None, tl: list[dict], now: datetime) -> str:
    if not week:
        return ""
    return ('<section class="week" id="week"><h2>This week</h2><p class="sub">Click or tap a day or a stage to filter the list.</p>'
            f'<div class="wgrid"><div class="wcol">{_bars(week)}{_calendar(week)}</div>'
            f'<div class="wcol">{_after(week)}{_today(tl, now)}</div></div></section>')


def page(rows: list[dict], d: dict, *, csrf: str, worker: bool, counts: dict | None = None, ov: dict | None = None,
         needs: list[dict] | None = None, tl: list[dict] | None = None, max_years: int = 0, name: str = "",
         giveup_attempts: int = 4, week: dict | None = None, progress: dict | None = None, active: str = "/") -> str:
    counts = dict(counts or {})
    ov = ov or {}
    unconf = len(d.get("unconfirmed", []))
    all_maybe = list(d.get("maybe_rows", []))
    gave = [r for r in all_maybe if r.get("gave_up")]
    maybe_rows = [r for r in all_maybe if not r.get("gave_up")] + gave  # waiting first, gave-up last
    n_maybe = len(all_maybe) - len(gave)
    hidden_rows = list(d.get("hidden_rows", []))
    n_hidden = len(hidden_rows)
    now = datetime.now().astimezone()
    note = "" if worker else '<p class="warn">Viewing only: the worker is off, so nothing will be tailored.</p>'
    avail = [r for r in rows if r["status"] in AVAILABLE]
    n_new = sum(1 for r in avail if r["new"])
    n_int = sum(1 for r in avail if r.get("intern"))
    nothing = not (rows or all_maybe or hidden_rows)
    ch = counts.get("checks")
    n_cos = counts.get("needs_cos", (ch or {}).get("run_link_n", 0))
    filtered = (week or {}).get("filtered", 0)

    def chip(k, t, n, extra=""):
        cnt = f' <span class="n" data-n="{k}">{n}</span>' if n is not None else ""
        hide = " hidden" if k == "hidden" and not n_hidden else ""
        return (f'<button type="button" class="chip{" on" if k == "all" else ""}" data-chip="{k}" '
                f'aria-pressed="{"true" if k == "all" else "false"}"{hide}>{t}{cnt}</button>')
    chips = (chip("all", "All", len(avail)) + chip("new", "New", n_new) + chip("intern", "Internships", n_int)
             + f'<a class="chip fo" href="/discover?view=filtered">Filtered out{f" <span class=n>{filtered}</span>" if filtered else ""}</a>'
             + '<button type="button" class="chip" id="openmore" aria-haspopup="dialog">More <span aria-hidden="true">&#9662;</span></button>')
    more_chips = "".join((chip("selected", "Picked", 0), chip("stretch", "Stretch", None), chip("maybe", "Maybe", n_maybe), chip("hidden", "Hidden", n_hidden)))
    scope = "".join(f'<button type="button" class="chip{" on" if k == "all" else ""}" data-scope="{k}" aria-pressed="{"true" if k == "all" else "false"}">{t}</button>'
                    for k, t in (("all", "All"), ("roles", "Roles"), ("companies", "Companies"), ("cities", "Cities")))
    heads = "".join(f'<button type="button" data-sort="{k}">{t}</button>' for k, t in
                    (("company", "Company"), ("title", "Role"), ("loc", "Location"), ("posted", "Posted"), ("rank", "Match")))
    companies = sorted({r["company"] for r in rows}, key=str.lower)
    need_n = counts.get("needs", 0)
    greeting = f'{views._greeting(now)}{(", " + escape(name.strip()[:40])) if name.strip() else ""}'
    run = counts.get("run")
    warn = ""
    if run and run.get("bad") and ch and ch["state"] == "none":
        warn = (f'<p class="runwarn"><span class="runpill">Only {run["ok"]} of {run["attempted"]} boards could be read '
                '(network problem)</span> New roles may be missing.</p>')
    empty_text = "Nothing here yet. Run a check to find roles." if nothing else "No roles match."
    gavewrap = (f'<div class="gavewrap" id="gavewrap" hidden><button type="button" class="ghost" id="gavebtn" aria-expanded="false">'
                f'Gave up · <span id="gaven">{len(gave)}</span><small> {escape(_gave_reason(giveup_attempts))}. Still pickable. Show</small></button></div>'
                if gave else "")
    roles_html = "".join(_card(r, max_years) for r in rows + maybe_rows) + "".join(_card(r, max_years, hidden=True) for r in hidden_rows)
    fo_line = (f'<p class="foline">{filtered} {"role was" if filtered == 1 else "roles were"} filtered out because the title does not look like software. '
               '<a href="/discover?view=filtered">Review them</a></p>' if filtered else "")
    sort_sel = ('<label class="sortbox"><span>Sort:</span><select id="f-sort" aria-label="Sort roles"><option value="rank">Best fit first</option>'
                '<option value="newest">Newest first</option><option value="company">Company A to Z</option></select></label>')
    body = (
        f'{note}<div class="bp"><div class="toprow"><label class="search">{ICONS["search"]}'
        '<input type="search" id="filter" placeholder="Search roles, companies, cities" aria-label="Search roles, companies, cities" enterkeyhint="search">'
        f'<span class="scope"><span aria-hidden="true">In:</span>{scope}</span></label>'
        f'<a class="iconbtn" href="/needs" aria-label="Alerts, {need_n} need you">{ICONS["bell"]}{"<i></i>" if need_n else ""}</a></div>'
        f'<section class="hello"><h1 class="deskonly">{greeting}</h1>{_banner(ch)}{warn}{_check_card(ch)}</section>'
        f'{needs_block(needs or [], n_cos, progress)}'
        '<div class="lists"><section class="rolesec" id="roles" aria-label="Roles">'
        f'<div class="chiprow"><div class="chips" role="group" aria-label="Filter roles">{chips}</div>{sort_sel}</div>'
        f'<p class="hint" id="pickhint">{HINT}</p>'
        '<p class="dayline" id="dayline" hidden><span id="daytext"></span><button type="button" class="clearbtn" id="dayclear">Clear</button></p>'
        f'<p class="sr" id="sorthint"></p><div class="sortrow" id="sortrow">{heads}</div>'
        f'<ul class="list" id="board">{roles_html}</ul>{gavewrap}'
        f'<p id="empty" class="mut" data-none="{1 if nothing else 0}"{"" if nothing else " hidden"}>{escape(empty_text)}</p>'
        f'{fo_line}<div class="more-row"><span class="mut small" id="total"></span>'
        '<button type="button" id="showmore" class="ghost" hidden>Show 50 more</button></div>'
        f'<span id="rolecount" hidden>{len(avail)}</span></section>'
        '<section class="detsec" aria-label="Role details">'
        '<div class="sheet detwrap" id="detailsheet" role="dialog" aria-label="Role details"><div class="det">'
        '<span class="grab" aria-hidden="true"></span><button type="button" class="ghost js-close mobonly closebtn">Close</button>'
        '<h3 id="d-title">Pick a role</h3><div class="co" id="d-co"></div><div class="tags" id="d-tags"></div>'
        '<h4 id="d-rank-t">Why it fits</h4><p id="d-rank"></p><p class="small mut" id="d-score"></p>'
        '<h4>Why it is on your board</h4><p id="d-why"></p><h4>How you apply</h4><p id="d-apply"></p>'
        '<p class="mut small" id="d-status"></p>'
        '<div class="acts dacts"><button type="button" class="primary" id="d-select" aria-pressed="false">Pick this role</button>'
        '<button type="button" class="ghost" id="d-hide">Hide</button>'
        '<a id="d-open" class="ghost" target="_blank" rel="noopener noreferrer">Open posting &#8599;</a>'
        '</div></div></div></section></div>'
        f'{_week(week, tl or [], now)}'
        '</div>'
        '<div id="bar" class="bar" hidden><span id="selcount">0 picked</span>'
        '<button type="button" id="selnone" class="clear">Clear</button>'
        '<button type="button" id="go" class="go primary">Tailor &amp; apply 0 picked</button></div>'
        # sheets
        '<div class="sheet" id="moresheet" hidden role="dialog" aria-label="More filters"><div class="panel">'
        f'<h2>More filters</h2><div class="chips wrapchips" role="group" aria-label="More views">{more_chips}</div>'
        '<label>Company<select id="f-company"><option value="">Any</option>'
        + "".join(f'<option value="{escape(c.lower())}">{escape(c)}</option>' for c in companies) + '</select></label>'
        '<label>Location contains<input type="search" id="f-loc" placeholder="e.g. Toronto"></label>'
        '<label>Posted within<select id="f-posted"><option value="">Any time</option><option value="7">7 days</option>'
        '<option value="14">14 days</option><option value="30">30 days</option></select></label>'
        '<label class="chk"><input type="checkbox" id="f-flags"> Only roles with stretch flags</label>'
        '<label class="chk"><input type="checkbox" id="group"> Group by company</label>'
        f'<p><a href="/discover?view=unconfirmed">Location unconfirmed ({unconf})</a> · <a href="/manual">Manual-only companies</a></p>'
        '<button type="button" class="primary js-close">Done</button></div></div>'
        '<div class="sheet" id="confirmsheet" hidden role="dialog" aria-label="Confirm"><div class="panel">'
        '<h2 id="c-head">Tailor &amp; apply</h2><ul id="c-list"></ul>'
        '<p>The Mac will tailor and fill these. Nothing is sent until you check it and type submit on each one.</p>'
        '<p class="btnrow"><button type="button" class="ghost js-close">Cancel</button> <button type="button" id="c-start" class="primary" data-busy="Starting...">Start</button></p>'
        '<p id="msg" role="status" class="mut"></p></div></div>')
    return views.layout("Job board", body, csrf=csrf, active=active, counts=counts, roles=len(avail), page="board",
                        scripts=("ui.js", "again.js", "signin.js", "formlink.js"))


# ---------------------------------------------------------------------------------------------------------------
# Discover (UI reorg P1b): the role list and its details pane. discover.js filters, sorts, groups and picks over the
# rows rendered here. The older Board `page` above stays until Home has replaced it.

CLOSING_DAYS = 14
VIEWS = ("all", "new", "intern", "selected", "stretch", "maybe", "hidden")
VIEW_NAMES = {"all": "All", "new": "New", "intern": "Internships", "selected": "In Applications", "stretch": "Stretch", "maybe": "Maybe", "hidden": "Hidden"}
SORTS = (("rank", "Best fit"), ("newest", "Newest"), ("closes", "Closing soon"), ("company", "Company A to Z"))
SCOPES = (("all", "All"), ("roles", "Roles"), ("companies", "Companies"), ("cities", "Cities"))


def _ago(iso: str, today: date | None = None) -> str:
    """'2026-12-18' -> '1d ago' ('today', '3w ago', '2mo ago'); '' when unknown."""
    try:
        d = date.fromisoformat(iso[:10])
    except ValueError:
        return ""
    n = ((today or date.today()) - d).days
    if n <= 0:
        return "today"
    return f"{n}d ago" if n < 14 else f"{n // 7}w ago" if n < 60 else f"{n // 30}mo ago"


def _days_to(iso: str, today: date | None = None) -> int:
    """Whole days until an ISO date (-1 when unknown or already past)."""
    try:
        n = (date.fromisoformat(iso[:10]) - (today or date.today())).days
    except ValueError:
        return -1
    return n if n >= 0 else -1


_CITY_PREFIX = re.compile(r"^(?:canada|ca|can)\s*[-:]\s*", re.I)


def _city(location: str) -> str:
    """The first place's city for the City menu: 'Canada-Brampton, Dixie Rd (CU) Hybrid' -> 'Brampton'. '' for a
    remote-only, unknown or too long to be a city."""
    short = plain.short_location(location)
    first = _CITY_PREFIX.sub("", short.split(" +")[0].split(",")[0]).strip()
    first = re.sub(r"\s*\(.*$", "", first).strip()
    return "" if not first or first.lower().startswith(("remote", "canada")) or len(first) > 28 else first


def switch(filtered: int, *, active: str = "roles") -> str:
    """The Roles | Filtered out (N) switch at the top right of every Discover view."""
    on = ' class="on" aria-current="page"'
    return ('<div class="dseg" role="group" aria-label="Discover views">'
            f'<a href="/discover"{on if active == "roles" else ""}>Roles</a>'
            f'<a href="/discover?view=filtered"{on if active == "filtered" else ""}>Filtered out{f" ({filtered})" if filtered else ""}</a></div>')


def _row(r: dict, max_years: int, *, hidden: bool = False, need: dict | None = None) -> str:
    """One role. Everything the script needs is in data attributes; every value is escaped."""
    url = dashboard.safe_url(r["url"]) if r["url"] else ""
    flag_list = [f for f in r["flags"] if not (f == "Internship" and r.get("intern"))]
    place = r["location"] or "location n/a"
    short = plain.short_location(r["location"]) or "location n/a"
    posted = short_date(r["iso"])
    ago, closes = _ago(r["iso"]), r.get("closes", "")
    band, score = r.get("band", ""), int(r.get("rank", -1))
    whyrank = r.get("whyrank", "")
    text = " ".join((r["company"], r["title"], r["location"])).lower()
    src_key = link_add.source_group(r.get("source", ""))[0]
    when = (f'<span>Posted <b>{escape(ago)}</b></span>' if ago else "") + (f'<span>Closes <b>{escape(short_date(closes))}</b></span>' if closes else "")
    dot = band.lower() if band else "none"
    sc = (f'<span class="dsc"><i class="dd {dot}" aria-hidden="true"></i><span class="dscore" title="{escape(band or "Score")} match"><span class="sr">{escape(band)} score </span>{score}</span></span>'
          if score >= 0 else '<span class="dsc"></span>')
    new = '<span class="dnew">New</span>' if r["new"] else ""
    # the words for a role already in Applications come from the shared mapping: a Needs-you role says what Needs you
    # says (needs_kind chip), the rest use board.label. The free-text status message is not shown in the row.
    state = board.needs_kind(need)["chip"] if need else board.label(r["status"])
    attrs = (f'data-ref="{escape(r["ref"])}" data-company="{escape(r["company"].lower())}" data-cname="{escape(r["company"])}" '
             f'data-title="{escape(r["title"])}" data-loc="{escape(r["location"].lower())}" data-city="{escape(_city(r["location"]).lower())}" '
             f'data-text="{escape(text)}" data-rank="{score}" data-band="{escape(band)}" data-whyrank="{escape(whyrank)}" '
             f'data-whyfull="{escape(r.get("whyfull", "") or whyrank)}" data-hidden="{1 if hidden else 0}" data-gaveup="{1 if r.get("gave_up") else 0}" '
             f'data-marked="{1 if r.get("marked") else 0}" data-posted="{escape(ago)}" data-iso="{escape(r["iso"])}" data-flags="{len(flag_list)}" '
             f'data-new="{1 if r["new"] else 0}" data-seen="{escape(r.get("seen") or "")}" data-intern="{1 if r.get("intern") else 0}" data-remote="{1 if r.get("remote") else 0}" '
             f'data-closes="{escape(closes)}" data-closein="{_days_to(closes)}" data-maybe="{1 if r.get("maybe") else 0}" '
             f'data-maybewhy="{escape(r.get("maybe") or "")}" data-status="{escape(r["status"])}" data-pickable="{1 if r["pickable"] else 0}" '
             f'data-url="{escape(url)}" data-place="{escape(place)}" data-years="{escape(str(r["years"]) if r["years"] else "")}" '
             f'data-why="{escape(_why(r, max_years))}" data-apply="{escape((plain.ats_name(r.get("source", "")) + " · " + _APPLY.get(r.get("link", ""), "")).strip(" ·"))}" '
             f'data-flaglist="{escape(" · ".join(flag_list))}" data-statuslabel="{escape(state)}" '
             f'data-src="{escape(src_key)}" data-linkwarn="{escape(" · ".join(r.get("linkwarns") or []))}"')
    lk = '<span class="dlk">Added by link</span>' if src_key == "link" else ""
    return (f'<li class="job" {attrs}>{avatar(r["company"])}<div class="dmain"><button type="button" class="dtitle js-details">{escape(r["title"])}</button>{new}{lk}'
            f'<span class="dsub">{escape(r["company"])} · {escape(short)}</span></div>'
            f'<div class="dwhen">{when}</div>{sc}<div class="dact"><button type="button" class="dpick" aria-pressed="false" aria-label="Pick {escape(r["title"])}">Pick</button>'
            f'<span class="stcell"><span class="st st-{escape(r["status"])}">{escape(state)}</span></span><button type="button" class="unhide ghost" aria-label="Unhide {escape(r["title"])}">Unhide</button></div></li>')


def _reqs_block(rows: list[dict]) -> str:
    """Requirement assessments for the details pane, one data block (never executed, so the CSP allows it)."""
    data = {r["ref"]: r["reqs"] for r in rows if r.get("reqs")}
    return '<script type="application/json" id="d-reqs">' + json.dumps(data, separators=(",", ":")).replace("<", "\\u003c") + "</script>"


def discover(rows: list[dict], d: dict, *, csrf: str, worker: bool, counts: dict | None = None, max_years: int = 0,
             giveup_attempts: int = 4, filtered: int = 0, view: str = "all", needs: list[dict] | None = None,
             active: str = "/discover") -> str:
    counts = dict(counts or {})
    all_maybe = list(d.get("maybe_rows", []))
    gave = [r for r in all_maybe if r.get("gave_up")]
    maybe_rows = [r for r in all_maybe if not r.get("gave_up")] + gave  # waiting first, gave-up last
    hidden_rows = list(d.get("hidden_rows", []))
    unconf = len(d.get("unconfirmed", []))
    avail = [r for r in rows if r["status"] in AVAILABLE]
    nothing = not (rows or all_maybe or hidden_rows)
    note = "" if worker else '<p class="warn">Viewing only: the worker is off, so nothing will be tailored.</p>'
    n = len(avail)
    sub = (f'{n} {"role" if n == 1 else "roles"} passed your filters, ranked by fit. Pick the ones you want to apply to.' if n
           else "No roles to show yet. Run a check to find some.")
    seg = switch(filtered)

    def toggle(key: str, text: str) -> str:
        return f'<button type="button" class="dchip" data-toggle="{key}" aria-pressed="false">{text}</button>'

    def menu(key: str, label: str, opts: list[tuple[str, str]]) -> str:
        o = "".join(f'<option value="{escape(v)}">{escape(t)}</option>' for v, t in opts)
        return (f'<label class="dchip dsel"><span class="sr">{label}</span><select id="f-{key}" aria-label="{label}"><option value="">{label}</option>{o}</select></label>')
    companies = sorted({r["company"] for r in rows}, key=str.lower)
    by_city: dict[str, int] = {}
    for r in rows:
        c = _city(r["location"])
        if c:
            by_city[c] = by_city.get(c, 0) + 1
    cities = [c for c, _n in sorted(by_city.items(), key=lambda x: (-x[1], x[0].lower()))[:25]]  # the busiest 25
    groups: dict[str, str] = {}
    for r in rows + maybe_rows:
        k, t = link_add.source_group(r.get("source", ""))
        groups[k] = t
    src_menu = menu("src", "Source", sorted(groups.items(), key=lambda x: x[1])) if len(groups) > 1 else ""
    chips = (toggle("strong", "Best matches") + toggle("ok", "Worth a look") + toggle("closing", "Closing soon") + toggle("remote", "Remote")
             + menu("city", "City", [(c.lower(), c) for c in cities]) + toggle("week", "Posted this week")
             + menu("company", "Company", [(c.lower(), c) for c in companies]) + src_menu
             + pages_addlink.BUTTON.replace('class="ghost', 'class="dchip')
             + '<button type="button" class="dchip" id="openmore" aria-haspopup="dialog">More filters</button>')
    sort_sel = ('<label class="dsort"><span>Sort:</span><select id="f-sort" aria-label="Sort roles">'
                + "".join(f'<option value="{k}">{t}</option>' for k, t in SORTS) + '</select></label>')
    scope = ('<select id="f-scope" class="dscope" aria-label="Search in">' + "".join(f'<option value="{k}">{t}</option>' for k, t in SCOPES) + "</select>")
    n_view = {"all": n, "new": sum(1 for r in avail if r["new"]), "intern": sum(1 for r in avail if r.get("intern")),
              "selected": len(rows) - n, "stretch": sum(1 for r in avail if r["flags"]), "maybe": len(all_maybe) - len(gave),
              "hidden": len(hidden_rows)}
    view_chips = "".join(
        f'<button type="button" class="dchip{" on" if k == view else ""}" data-chip="{k}" aria-pressed="{"true" if k == view else "false"}"'
        f'{" hidden" if k == "hidden" and not hidden_rows else ""}>{VIEW_NAMES[k]} <span class="n" data-n="{k}">{n_view[k]}</span></button>'
        for k in VIEWS)
    gavewrap = (f'<div class="gavewrap" id="gavewrap" hidden><button type="button" class="ghost" id="gavebtn" aria-expanded="false">'
                f'Gave up · <span id="gaven">{len(gave)}</span><small> {escape(_gave_reason(giveup_attempts))}. Still pickable. Show</small></button></div>' if gave else "")
    need_by_ref = {n["ref"]: n for n in needs or [] if n.get("ref")}
    roles_html = ("".join(_row(r, max_years, need=need_by_ref.get(r["ref"])) for r in rows + maybe_rows)
                  + "".join(_row(r, max_years, hidden=True) for r in hidden_rows))
    empty = "Nothing here yet. Run a check to find roles." if nothing else "No roles match."
    body = (
        f'{note}<div class="dc" id="dc" data-view="{escape(view)}" data-labels="{escape(json.dumps({k: board.label(k) for k in board.LABELS}))}"><div class="dhead"><div><h1>Discover</h1><p class="mut" id="dsub">{escape(sub)}</p>'
        f'<p class="dayline small" id="dayline" hidden><span id="daytext"></span> <a class="textlink" href="/discover" id="dayclear">Show all</a></p></div>{seg}</div>'
        f'<label class="dsearch">{ICONS["search"]}<input type="search" id="filter" placeholder="Search roles, companies, cities" '
        f'aria-label="Search roles, companies, cities" enterkeyhint="search">{scope}</label>'
        f'<div class="dfilters"><div class="dchips" role="group" aria-label="Filter roles">{chips}</div>'
        f'<div class="dtools"><span class="dlegend"><span class="dnew">New</span> = since you last looked</span>{sort_sel}</div></div>'
        '<div id="bar" class="dbar" hidden><div class="dbarx"><b id="selcount">0 picked</b><span id="selnames"></span></div>'
        '<button type="button" id="selnone" class="dclear">Clear</button>'
        '<button type="button" id="go" class="dgo">Tailor &amp; apply 0 picked</button></div>'
        '<div class="dgrid"><section aria-label="Roles"><div id="dlist" class="dlist" role="list"><ul class="dul" id="dul">'
        f'{roles_html}</ul></div>{gavewrap}'
        f'<p id="empty" class="mut dempty" data-none="{1 if nothing else 0}"{"" if nothing else " hidden"}>{escape(empty)}</p>'
        '<div class="dmore"><span class="mut small" id="total"></span><button type="button" id="showmore" class="ghost" hidden>Show 50 more</button></div>'
        f'<p class="mut small dlinks"><a href="/discover?view=unconfirmed">Location unconfirmed ({unconf})</a> · <a href="/manual">Manual-only companies</a></p></section>'
        '<div class="dwrap" id="dsheet"><aside class="dpane" id="dpane" role="dialog" aria-label="Role details"><span class="grab" aria-hidden="true"></span>'
        '<button type="button" class="ghost js-close dclose">Close</button>'
        '<div class="dco"><span id="d-av"></span><div><b id="d-co"></b><div class="sm mut" id="d-meta"></div></div></div>'
        '<div class="dtop"><h2 id="d-title">Pick a role</h2><span id="d-ring"></span></div><div class="dtags" id="d-tags"></div>'
        '<section id="d-reqs-sec" hidden><h4>Requirements <span class="mut sm" id="d-reqn"></span></h4><div class="dreq" id="d-req"></div></section>'
        '<section id="d-rank-sec"><h4>Why it fits</h4><p id="d-rank"></p><p class="sm mut" id="d-score"></p></section>'
        '<h4>Why it is on your board</h4><p id="d-why"></p><h4>How you apply</h4><p id="d-apply"></p><p class="mut sm" id="d-status"></p>'
        '<div class="dacts"><button type="button" class="dprimary" id="d-select" aria-pressed="false">Pick this role</button>'
        '<button type="button" class="dghost" id="d-hide">Hide</button>'
        '<a id="d-open" class="dghost" target="_blank" rel="noopener noreferrer">Open posting &#8599;</a>'
        '<button type="button" class="dquiet" id="d-applied">Mark as applied</button></div></aside></div></div></div>'
        f'<div class="dspace" aria-hidden="true"></div>{_reqs_block(rows + maybe_rows)}{pages_addlink.PANEL}'
        '<div class="sheet" id="moresheet" hidden role="dialog" aria-label="More filters"><div class="panel">'
        f'<h2>More filters</h2><div class="dchips wrap" role="group" aria-label="More views">{view_chips}</div>'
        '<label>Location contains<input type="search" id="f-loc" placeholder="e.g. Toronto"></label>'
        '<label>Posted within<select id="f-posted"><option value="">Any time</option><option value="7">7 days</option>'
        '<option value="14">14 days</option><option value="30">30 days</option></select></label>'
        '<label class="chk"><input type="checkbox" id="f-flags"> Only roles with stretch flags</label>'
        '<label class="chk"><input type="checkbox" id="group"> Group by company</label>'
        '<button type="button" class="primary js-close">Done</button></div></div>'
        '<div class="sheet" id="confirmsheet" hidden role="dialog" aria-label="Confirm"><div class="panel">'
        '<h2 id="c-head">Tailor &amp; apply</h2><ul id="c-list"></ul>'
        '<p>The Mac will tailor and fill these. Nothing is sent until you check it and type submit on each one.</p>'
        '<p class="btnrow"><button type="button" class="ghost js-close">Cancel</button> <button type="button" id="c-start" class="primary" data-busy="Starting...">Start</button></p>'
        '<p id="msg" role="status" class="mut"></p></div></div>')
    return views.layout("Discover", body, csrf=csrf, active=active, counts=counts, roles=n, page="discover",
                        scripts=("ui.js", "again.js", "discover.js", "addlink.js"), styles=("discover.css", "addlink.css"))
