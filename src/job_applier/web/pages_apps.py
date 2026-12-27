"""The Applications page (was Queue) and the Needs-you page. One server-rendered body; static/apps.js swaps in a fresh
copy of ``body`` (from /applications?fragment=1) every few seconds, so the markup has a single source."""

from __future__ import annotations

import re
from html import escape

from . import board, outcomes, views
from .pages_board import needs_row
from .views import _plural, avatar

ACTIVE_AFTER = ("applied", "assessment", "screen", "interview", "offer")
_STEP_IN_MSG = re.compile(r"\s*\.?\s*\bstep \d of 5\b\.?", re.I)
_WORKING = {"selected": "Waiting to start", "tailoring": "Writing your resume and cover note", "filling": "Filling in your details"}
_CHANGE = {"filling": "started filling the form", "tailoring": "started tailoring", "ready_to_review": "is ready to check",
           "interrupted": "stopped", "submitted": "was sent"}


def step_bar(status: str) -> str:
    at = board.STEP_AT.get(status, 0)
    tone = "wait" if status in board.NEEDS_STATES else "ok" if status in ("ready_to_review", "submitted") else "now"
    segs = "".join(f'<i class="{"d" if i < at else (tone if i == at else "")}"></i>' for i in range(1, 6))
    name = board.STEP_NAMES[at - 1] if at else ""
    return (f'<div class="stepbar" role="img" aria-label="Step {at} of 5, {escape(name)}">{segs}</div>'
            f'<p class="stepn small">Step {at} of 5</p>')


def _clean_msg(msg: str, status: str) -> str:
    m = _STEP_IN_MSG.sub("", msg or "").strip(" .")
    return m or _WORKING.get(status, "")


def _card(r: dict) -> str:
    st = r["status"]
    ref = escape(r["ref"])
    mins = r.get("minutes")
    if st == "ready_to_review":
        chip, tone = "Ready to check", "g"
        age = f'waiting {escape(board.span_words(mins))}' if mins is not None and mins >= 1 else ""
        reopen = r.get("needs_reopen")
        action = f'<a class="btn primary" href="/review/{ref}">{"Re-open" if reopen else "Check and send"}</a>'
        line = "This form isn't open anymore. Re-open it to fill and check it again." if reopen else "Form filled. Nothing is sent until you type submit."
        live = ""
    else:
        chip, tone = {"selected": ("Picked", "y"), "tailoring": ("Tailoring", "y"), "filling": ("Filling the form", "y")}.get(st, (board.label(st), "y"))
        age = f'working {escape(board.span_words(mins))}' if st != "selected" and mins is not None and mins >= 1 else \
            (f'picked {escape(board.span_words(mins))} ago' if st == "selected" and mins is not None and mins >= 1 else "")
        action = (f'<button type="button" class="ghost js-cancel" data-ref="{ref}">Cancel</button>' if st == "selected" else "")
        line = _clean_msg(r.get("message", ""), st)
        live = '<span class="live"><i></i>Live</span>' if st in ("tailoring", "filling") else ""
    change = _CHANGE.get(st, "")
    return (f'<li class="card acard t-{tone}" id="a-{ref}" data-ref="{ref}" data-status="{escape(st)}" data-name="{escape(r["company"])}" data-change="{escape(change)}">'
            f'{avatar(r["company"])}<div class="ab"><div class="l1"><span class="aco">{escape(r["company"])}</span>'
            f'<span class="schip s-{tone}">{escape(chip)}</span>{live}<span class="mut small">{age}</span>'
            '<span class="chgtag small" hidden><i></i>Changed since <span class="chgat"></span></span></div>'
            f'<span class="arole">{escape(r["title"])}</span>{step_bar(st)}<p class="aline">{escape(line)}</p></div>'
            f'<div class="aact">{action}</div><span class="mut small" data-again-msg role="status"></span></li>')


def _after_row(a: dict) -> str:
    key = outcomes.chip_key(a["key"])
    label = outcomes.stage_chip_label(key)
    tone = {"applied": "g", "assessment": "b", "interview": "g", "offer": "gs"}.get(key, "g")
    sent = outcomes.short_date(a["submitted_at"])
    fu = f". Follow-up due {escape(outcomes.short_date(a['next_follow_up']))}" if a["next_follow_up"] else ""
    return (f'<li><a class="card arow" href="/applications?tab=sent&stage={key}">{avatar(a["company"])}<div class="ab"><span><b>{escape(a["company"])}</b>'
            f'<span class="mut"> · {escape(a["title"])}</span></span><span class="small mut">Sent {escape(sent)}{fu}</span></div>'
            f'<span class="schip s-{tone}">{escape(label)}</span><span class="chev" aria-hidden="true">&#8250;</span></a></li>')


def body(rows: list[dict], needs: list[dict], apps: list[dict]) -> str:
    """Chips plus the four sections. ``rows`` are board.queue_rows, ``needs`` the server's Needs-you list, ``apps`` the
    outcomes.list_applications rows."""
    needs_refs = {r["ref"] for r in needs}
    ready = [r for r in rows if r["status"] == "ready_to_review" and r["ref"] not in needs_refs]
    prog = [r for r in rows if r["status"] in ("selected", "tailoring", "filling") and r["ref"] not in needs_refs]
    prog.sort(key=lambda r: {"filling": 0, "tailoring": 1}.get(r["status"], 2))
    after = [a for a in apps if a["key"] in ACTIVE_AFTER]
    n_needs, n_ready, n_prog, n_after = len(needs), len(ready), len(prog), len(after)
    active = n_needs + n_ready + n_prog
    chips = "".join(f'<button type="button" class="chip{" on" if k == "all" else ""}" data-asec="{k}" aria-pressed="{"true" if k == "all" else "false"}">{t} <span class="n">{n}</span></button>'
                    for k, t, n in (("all", "All active", active), ("needs", "Needs you", n_needs), ("ready", "Ready to check", n_ready),
                                    ("prog", "In progress", n_prog), ("after", "After you apply", n_after)))
    out = [f'<div class="chips achips" role="group" aria-label="Show">{chips}</div>']
    if not (active or n_after):
        out.append('<p class="mut empty">Nothing picked yet. Pick roles on the <a href="/">Board</a> and they show up here.</p>')
    if needs:
        out.append(f'<section class="asec" data-sec="needs"><h2>Needs you <span class="cnt">{n_needs}</span>'
                   '<span class="mut small"> Each one has one button. More options are on the <a href="/needs">Needs you</a> page.</span></h2>'
                   f'<div class="nlist">{"".join(needs_row(r) for r in needs)}</div></section>')
    if ready:
        out.append(f'<section class="asec" data-sec="ready"><h2>Ready to check <span class="cnt">{n_ready}</span></h2>'
                   f'<ul class="cards">{"".join(_card(r) for r in ready)}</ul></section>')
    if prog:
        out.append(f'<section class="asec" data-sec="prog"><h2>In progress <span class="cnt">{n_prog}</span></h2>'
                   f'<ul class="cards">{"".join(_card(r) for r in prog)}</ul></section>')
    if n_after:
        rej = sum(1 for a in apps if a["key"] in ("rejected", "ghosted"))
        wd = sum(1 for a in apps if a["key"] == "withdrawn")
        foot = "".join(f'<a class="chip" href="/applications?tab=sent&stage={k}">{t} <span class="n">{n}</span></a>' for k, t, n in
                       (("rejected", "Employer said no", rej), ("withdrawn", "Withdrawn", wd)) if n)
        out.append(f'<section class="asec" data-sec="after"><h2>After you apply <span class="cnt">{n_after}</span>'
                   '<a class="seeall" href="/applications?tab=sent">See all in Sent</a></h2>'
                   f'<ul class="cards">{"".join(_after_row(a) for a in after)}</ul>'
                   f'{f"<div class=chips>{foot}</div>" if foot else ""}</section>')
    elif apps:
        out.append('<section class="asec" data-sec="after"><h2>After you apply <a class="seeall" href="/applications?tab=sent">See all in Sent</a></h2>'
                   '<p class="mut">Nothing is waiting on an employer right now.</p></section>')
    return "".join(out)


def queue_page(rows: list[dict], needs: list[dict], apps: list[dict], *, csrf: str, worker: bool, counts: dict | None = None) -> str:
    note = "" if worker else '<p class="warn">Viewing only: the worker is off.</p>'
    since = ('<section class="since" id="since" hidden aria-label="Since you left"><div class="sh2"><h2>Since you left at <span id="sinceat"></span></h2>'
             '<button type="button" class="textbtn" id="sinceseen">Mark all seen</button></div><ul id="sincelist"></ul>'
             '<p class="mut small">Remembered on this device only, so another phone or browser starts fresh.</p></section>')
    head = ('<h1 class="ph">Applications <span class="live"><i></i><small class="mut" id="liveat">Updates by itself</small></span></h1>'
            '<p class="mut pgsub">Everything you picked. What needs you comes first.</p>')
    return views.layout("Applications", f'{head}{note}{since}<div id="appsbody" aria-live="polite">{body(rows, needs, apps)}</div>',
                        csrf=csrf, active="/applications", counts=counts, scripts=("ui.js", "again.js", "signin.js", "formlink.js", "apps.js"), page="apps")


def needs_page(rows: list[dict], *, csrf: str, counts: dict | None = None) -> str:
    ch = (counts or {}).get("checks") or {}
    unread = ch.get("unread", 0)
    link_only = 0 if unread else ch.get("link_n", 0)
    apps = ""
    if rows:
        apps = (f'<section class="sec pk" id="picked"><div class="sh"><h2>Roles you picked <span class="nbadge">{len(rows)}</span></h2></div>'
                f'<div class="nlist full">{"".join(needs_row(r, full=True) for r in rows)}</div></section>')
    bits = []
    if rows:
        bits.append(f"{_plural(len(rows), 'application needs', 'applications need')} you.")
    if unread:
        stopped = "Today's check stopped early, so " if ch["state"] == "red" and ch["today"] else ""
        y, can = ch.get("run_link_n", 0), ch.get("retry_n", 0) + ch.get("wait_n", 0)
        parts = ([f"{y} {'needs' if y == 1 else 'need'} a new link"] if y else []) + ([f"{can} can be retried"] if can else []) \
            + ([f"{unread - y - can} not checked"] if unread - y - can > 0 else [])
        if parts:  # the same words and numbers as the badge and the banner
            text = " and ".join(parts) if stopped else ". ".join(p[0].upper() + p[1:] for p in parts)
            bits.append(stopped + text + ".")
        else:
            bits.append(stopped + (f"{unread} companies weren't checked." if unread != 1 else "1 company wasn't checked."))
    if link_only:
        bits.append(f"{link_only} {'company needs' if link_only == 1 else 'companies need'} a new link.")
    empty = "" if (rows or unread or link_only) else '<p class="mut empty">Nothing needs you right now.</p>'
    sub = f'<p class="mut">{escape(" ".join(bits))}</p>' if bits else '<p class="mut">Each one says what to do. When you finish, it goes back to Applications.</p>'
    sug = (counts or {}).get("suggestions", 0)
    add = ('<p class="addrow"><a class="btn ghostlink" href="/companies/add">Add a company</a>'
           + (f' <a class="sugglink" href="/suggestions">{_plural(sug, "suggestion", "suggestions")}</a>' if sug else "") + "</p>")
    nc = (counts or {}).get("needs", len(rows))
    total = (f'<small>{nc}: {_plural((counts or {}).get("needs_apps", len(rows)), "application", "applications")}, '
             f'{_plural((counts or {}).get("needs_cos", nc - len(rows)), "company", "companies")}</small>') if nc else ""
    refs = escape(" ".join(r["ref"] for r in rows))
    toggle = (f'<p class="boardtoggle"><button type="button" class="quietbtn" id="needsboardtoggle" data-refs="{refs}">'
              'Hide Needs you on the Board</button></p>')
    return views.layout("Needs you", f'<h1 class="ph">Needs you {total}</h1>{sub}{add}{empty}{apps}{views._unchecked(ch)}{toggle}<p id="msg" role="status"></p>',
                        csrf=csrf, active="/needs", counts=counts, scripts=("ui.js", "again.js", "signin.js", "formlink.js", "needs.js", "needs-hide.js"), page="needs")
