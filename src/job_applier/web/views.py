"""HTML pages (phone-first). Every value is escaped; no inline scripts; no external resources (see the CSP)."""

from __future__ import annotations

from html import escape

from .. import dashboard
from .board import STEPS, label, reason_text

PAGE = 50
TABS = (("/", "Board", ""), ("/queue", "Queue", ""), ("/needs", "Needs you", "needs"), ("/review", "Review", "review"))


def layout(title: str, body: str, *, csrf: str = "", active: str = "", nav: bool = True, counts: dict | None = None,
           roles: int | None = None) -> str:
    counts = counts or {}
    meta = f'<meta name="csrf-token" content="{escape(csrf)}">' if csrf else ""
    top = bottom = ""
    if nav:
        bits = ([f"{roles} roles"] if roles is not None else []) + [f'{counts.get("needs", 0)} need you',
                                                                  f'{counts.get("review", 0)} to review']
        top = (f'<header class="top"><b>Job applier</b><span class="mut" id="counts">{" · ".join(bits)}</span></header>')
        tabs = []
        for href, name, key in TABS:
            n = counts.get(key, 0) if key else 0
            badge = f'<span class="badge">{n}</span>' if n else ""
            cur = ' aria-current="page"' if href == active else ""
            tabs.append(f'<a href="{href}"{cur}>{escape(name)}{badge}</a>')
        bottom = f'<nav class="tabs" aria-label="Main">{"".join(tabs)}</nav>'
    return ('<!DOCTYPE html>\n<html lang="en"><head><meta charset="utf-8">'
            '<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">'
            f'<meta name="robots" content="noindex">{meta}<title>{escape(title)}</title>'
            '<link rel="stylesheet" href="/static/app.css"></head><body>'
            f'{top}<main>{body}</main>{bottom}'
            '<script src="/static/board.js" defer></script></body></html>\n')


def pill(status: str, message: str = "") -> str:
    return (f'<span class="st st-{escape(status)}">{escape(label(status))}</span>'
            + (f'<small class="msg">{escape(message)}</small>' if message and status != "new" else ""))


def _card(r: dict) -> str:
    text = " ".join((r["company"], r["title"], r["location"])).lower()
    url = dashboard.safe_url(r["url"]) if r["url"] else ""
    title = (f'<a class="title" href="{escape(url)}" rel="noopener noreferrer" target="_blank">{escape(r["title"])}</a>'
             if url else f'<span class="title">{escape(r["title"])}</span>')
    box = (f'<label class="pickarea"><input type="checkbox" class="pick" aria-label="Select {escape(r["title"])}"></label>'
           if r["pickable"] else '<span class="pickarea"><input type="checkbox" disabled aria-label="Not selectable"></span>')
    meta = " · ".join([escape(r["location"] or "location n/a"), escape(r["posted"] or "date: n/a"),
                       escape(str(r["years"]) if r["years"] else "years not stated")])
    flags = "".join(f'<span class="tag">{escape(f)}</span>' for f in r["flags"])
    return (f'<li class="job" data-ref="{escape(r["ref"])}" data-company="{escape(r["company"].lower())}" '
            f'data-cname="{escape(r["company"])}" data-title="{escape(r["title"])}" data-loc="{escape(r["location"].lower())}" '
            f'data-text="{escape(text)}" data-pct="{r["pct"] if r["pct"] is not None else -1}" '
            f'data-posted="{escape(r["posted"])}" data-iso="{escape(r["iso"])}" data-flags="{len(r["flags"])}" data-new="{1 if r["new"] else 0}" data-status="{escape(r["status"])}" '
            f'data-pickable="{1 if r["pickable"] else 0}" data-url="{escape(url)}" data-meta="{meta}">'
            f'{box}<div class="body"><div class="l1"><span class="co">{escape(r["company"])}</span>'
            f'<span class="stcell">{pill(r["status"], r["message"])}</span></div>'
            f'<div class="l2">{title}</div><div class="l3 mut">{meta}</div>'
            f'<div class="l4">{flags}</div><button type="button" class="more js-details">Details</button></div></li>')


def board_page(rows: list[dict], d: dict, *, csrf: str, worker: bool, counts: dict | None = None) -> str:
    unconf = len(d.get("unconfirmed", []))
    note = "" if worker else '<p class="warn">Viewing only: the worker is off, so nothing will be tailored.</p>'
    chips = "".join(f'<button type="button" class="chip{" on" if k == "all" else ""}" data-chip="{k}">{t}</button>'
                    for k, t in (("all", "All"), ("new", "New since last run"), ("unselected", "Not selected"),
                                 ("selected", "Selected")))
    heads = "".join(f'<button type="button" data-sort="{k}">{t}</button>' for k, t in
                    (("company", "Company"), ("title", "Role"), ("loc", "Location"), ("posted", "Posted"), ("pct", "Match")))
    companies = sorted({r["company"] for r in rows}, key=str.lower)
    return layout("Job board", (
        f'{note}<div class="searchbar"><input type="search" id="filter" placeholder="Search title, company, city" '
        'aria-label="Search title, company, city" enterkeyhint="search">'
        f'<div class="chips">{chips}<button type="button" class="chip" id="openmore">More</button></div></div>'
        f'<p class="mut small" id="total"></p><div class="sortrow" id="sortrow">{heads}</div>'
        f'<ul class="list" id="board">{"".join(_card(r) for r in rows)}</ul>'
        '<p id="empty" class="mut" hidden>No roles match.</p>'
        '<button type="button" id="showmore" class="wide" hidden>Show 50 more</button>'
        '<div id="bar" class="bar" hidden><span id="selcount">0 selected</span>'
        '<button type="button" id="selnone">Clear</button>'
        '<button type="button" id="go" class="primary">Tailor &amp; apply 0</button></div>'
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
        '<div class="sheet" id="detailsheet" hidden role="dialog" aria-label="Job details"><div class="panel">'
        '<h2 id="d-title"></h2><p id="d-co" class="mut"></p><p id="d-meta"></p><p id="d-status"></p>'
        '<p><a id="d-open" class="btn" target="_blank" rel="noopener noreferrer">Open posting</a> '
        '<button type="button" id="d-select">Select</button> <button type="button" class="js-close">Close</button></p></div></div>'
        '<div class="sheet" id="confirmsheet" hidden role="dialog" aria-label="Confirm"><div class="panel">'
        '<h2 id="c-head">Tailor &amp; apply</h2><ul id="c-list"></ul>'
        '<p>The Mac will tailor and fill these. Nothing is submitted until you type submit on each one.</p>'
        '<p><button type="button" class="js-close">Cancel</button> <button type="button" id="c-start" class="primary">Start</button></p>'
        '<p id="msg" role="status" class="mut"></p></div></div>'),
        csrf=csrf, active="/", counts=counts, roles=len(rows))


def unconfirmed_page(d: dict, *, csrf: str, counts: dict | None = None) -> str:
    items = d.get("unconfirmed", [])
    li = "".join(f'<li class="card"><span class="co">{escape(r["company"])}</span><b>{escape(r["title"])}</b>'
                 f'<span class="mut">{escape(r["location"])}</span></li>' for r in items)
    return layout("Location unconfirmed", f'<h1>Location unconfirmed <small>{len(items)}</small></h1>'
                  f'<p class="mut">Not counted on the board until the place is confirmed. Read only.</p><ul class="cards">{li}</ul>',
                  csrf=csrf, active="/", counts=counts)


def _steps(status: str) -> str:
    try:
        at = STEPS.index(status)
    except ValueError:
        at = -1
    names = ("Selected", "Tailoring", "Filling", "Waiting for you", "Ready to review", "Submitted")
    return ('<ol class="steps" aria-label="Progress">' + "".join(
        f'<li class="{"done" if i < at else "now" if i == at else ""}">{n}</li>' for i, n in enumerate(names)) + "</ol>")


def queue_card(r: dict) -> str:
    cancel = (f'<button type="button" class="js-cancel" data-ref="{escape(r["ref"])}">Cancel</button>'
              if r["status"] == "selected" else "")
    extra = f'<a class="btn" href="/live/{escape(r["ref"])}">Open</a>' if r["status"] == "needs_you" else ""
    return (f'<li class="card" data-ref="{escape(r["ref"])}"><div><span class="co">{escape(r["company"])}</span> '
            f'{pill(r["status"])}</div><b>{escape(r["title"])}</b>{_steps(r["status"])}'
            f'<span class="mut small">{escape(r["message"])}</span><div>{extra} {cancel}</div></li>')


def queue_page(rows: list[dict], *, csrf: str, worker: bool, counts: dict | None = None) -> str:
    note = "" if worker else '<p class="warn">Viewing only: the worker is off.</p>'
    empty = '<p class="mut" id="qempty"' + (" hidden" if rows else "") + '>Nothing selected. Pick jobs on the <a href="/">board</a>.</p>'
    return layout("Queue", f'<h1>Queue</h1>{note}{empty}'
                  f'<ul class="cards" id="queue" aria-live="polite">{"".join(queue_card(r) for r in rows)}</ul>',
                  csrf=csrf, active="/queue", counts=counts)


def needs_page(rows: list[dict], *, csrf: str, counts: dict | None = None) -> str:
    if not rows:
        body = '<p class="mut">Nothing needs you right now.</p>'
    else:
        body = '<ul class="cards">' + "".join(
            f'<li class="card"><b>{escape(reason_text(r["reason"], r["company"]))}</b>'
            f'<span class="mut">{escape(r["title"])}</span>'
            + (f'<span class="mut small">{escape(r["message"])}</span>' if r["message"] else "")
            + f'<div><a class="btn primary" href="/live/{escape(r["ref"])}">Open</a> '
            + (f'<button type="button" class="js-signal" data-act="skip" data-ref="{escape(r["ref"])}">Skip</button>'
               if r.get("waiting") else "") + '</div></li>' for r in rows) + "</ul>"
    return layout("Needs you", f'<h1>Needs you</h1>{body}<p id="msg" role="status"></p>', csrf=csrf, active="/needs", counts=counts)


def review_page(rows: list[dict], *, csrf: str, counts: dict | None = None) -> str:
    li = "".join(f'<li class="card"><span class="co">{escape(r["company"])}</span><b>{escape(r["title"])}</b></li>' for r in rows)
    body = ('<h1>Review</h1><p class="mut">Review and submit are coming soon. Filled applications waiting for you:</p>'
            + (f'<ul class="cards">{li}</ul>' if rows else '<p class="mut">Nothing to review yet.</p>'))
    return layout("Review", body, csrf=csrf, active="/review", counts=counts)


def live_placeholder(ref: str, title: str, waiting: bool, *, csrf: str, counts: dict | None = None) -> str:
    ref_e = escape(ref)
    buttons = (f'<p><button type="button" class="js-signal primary" data-act="continue" data-ref="{ref_e}">Continue</button> '
               f'<button type="button" class="js-signal" data-act="skip" data-ref="{ref_e}">Skip this job</button></p>'
               if waiting else '<p class="mut">This job is not waiting at a step right now.</p>')
    body = (f'<h1>{escape(title)}</h1><p>Live view coming. For now, finish the step on the Mac, then press Continue.</p>'
            f'{buttons}<p id="msg" role="status"></p><p><a href="/needs">Back</a></p>')
    return layout("Needs you", body, csrf=csrf, active="/needs", counts=counts)


def manual_page(rows: list[dict], removed: list[dict], *, csrf: str, counts: dict | None = None) -> str:
    def cell(url: str) -> str:
        u = dashboard.safe_url(url) if url else ""
        return (f'<a href="{escape(u)}" rel="noopener noreferrer" target="_blank">{escape(url)}</a>' if u else escape(url))
    li = "".join(
        f'<li class="card"><b>{escape(r.get("company", ""))}</b><span class="mut">{escape(r.get("location_note", ""))}</span>'
        f'<span>{cell(r.get("website_or_contact_page", ""))}</span><span>{escape(r.get("email", ""))}</span>'
        f'<span class="mut small">{escape(r.get("note", ""))}</span></li>' for r in rows)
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
        + '<form method="post" action="/pair"><input name="code" inputmode="numeric" autocomplete="one-time-code" '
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
