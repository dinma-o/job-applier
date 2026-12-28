"""Needs you /needs (same URL, wording, buttons and POST routes; UI reorg groups the rows by what to do).
Groups, in order: Answer questions, Sign-in, Form problems, Email asks you, Ready to check, Other. A group with no
rows is not shown, and a row that fits no group lands in Other so nothing is ever hidden."""

from __future__ import annotations

from html import escape

from ..mailtrack import apply as mail_apply
from . import board, views
from .pages_answers import answers_block
from .pages_board import action_buttons, needs_row
from .pagectx import PageCtx

_SIGNIN_KINDS = ("signin", "confirm", "account", "consent")
_FORM_KINDS = ("noform", "stopped")


def group_of(r: dict) -> str:
    """Which group a Needs-you application row belongs to: questions, signin, form or other."""
    k = board.needs_kind(r)["kind"]
    if k == "question" or r.get("fields"):
        return "questions"
    if k in _SIGNIN_KINDS:
        return "signin"
    if k in _FORM_KINDS:
        return "form"
    return "other"


def _head(title: str, n: int, key: str, note: str = "") -> str:
    return (f'<div class="ghead"><i class="gdot g-{key}" aria-hidden="true"></i><h2>{escape(title)}</h2>'
            f'<span class="nbadge">{n}</span></div>')


def _group(key: str, title: str, n: int, inner: str, note: str = "") -> str:
    return f'<section class="ngrp" id="g-{key}" data-group="{key}" aria-label="{escape(title)}">{_head(title, n, key, note)}{inner}</section>'


def card(inner: str, company: str, top: bool = False) -> str:
    """A light row card: the avatar, then the row (needs_row / ready_row / email_row) unchanged inside it."""
    return f'<div class="ncard{" top" if top else ""}">{views.avatar(company)}{inner}</div>'


def email_row(e: dict) -> str:
    """One 'Email asks you' row: plain buttons carrying data-* hooks (no behaviour yet; the email chunk adds it)."""
    ref = escape(e.get("ref") or "")
    mid = escape(str(e.get("message_id") or ""))
    kind = escape(str(e.get("kind") or ""))
    data = f'data-ref="{ref}" data-message-id="{mid}" data-kind="{kind}"'
    who = (f'<b>{escape(e.get("company") or "")}</b>' if e.get("company") else "") + (
        f'<span class="nrole">{escape(e["title"])}</span>' if e.get("title") else "")
    is_move = kind in ("move", "stage", "stage_change")
    main = (f'<button type="button" class="primary js-email-confirm" {data}>Confirm move</button>' if is_move else
            f'<button type="button" class="primary js-email-open" {data}>Read the email</button>')
    return (f'<div class="nrow k-email" {data}><div class="ntxt"><div class="nhead">{who}<span class="kchip">Email</span></div>'
            f'<div class="nline">{escape(e.get("text") or "")}</div></div>'
            f'<div class="nact">{main} <button type="button" class="ghost js-email-not" {data}>Not this</button></div>'
            '<span class="mut small" data-again-msg role="status"></span></div>')


def ready_row(r: dict) -> str:
    reopen = r.get("needs_reopen")
    return (f'<div class="nrow k-ready" data-ref="{escape(r["ref"])}"><div class="ntxt"><div class="nhead"><b>{escape(r["company"])}</b>'
            f'<span class="nrole">{escape(r["title"])}</span><span class="kchip">Ready</span></div>'
            + ('<div class="nline">Form closed; re-open it first.</div>' if reopen else
               '<div class="nline">Filled and tailored. Look it over, then send. Nothing is sent until you type submit.</div>')
            + f'</div><div class="nact"><a class="btn primary" href="/review/{escape(r["ref"])}">{"Re-open" if reopen else "Check and send"}</a></div></div>')


GROUPS = (("questions", "Answer questions", "Questions only you can answer."),
          ("signin", "Sign-in", "A portal wants a login, an account or a code."),
          ("form", "Form problems", "No form found, or the form closed part way."))


def preview(top: tuple[str, dict] | None) -> str:
    """Desktop right column: the first item. Open questions show the same answers form as /live."""
    if not top:
        return ""
    kind, r = top
    ref = escape(r.get("ref") or "")
    who = f'{escape(r.get("title") or "")} &middot; {escape(r.get("company") or "")}'.strip(" &middot;")
    if kind == "app" and r.get("fields"):
        n = len(r["fields"])
        inner = (f'<h2 class="pvt">Answer {n} question{"" if n == 1 else "s"}</h2><p class="mut pvwho">{who}</p>'
                 + answers_block(r["ref"], r["company"], r["fields"])
                 + f'<p class="pvlinks"><a class="textlink" href="/live/{ref}">See the page</a></p>'
                 '<p class="mut small">New answers can be saved to your answer bank for next time.</p>')
    elif kind == "app":
        inner = (f'<h2 class="pvt">{escape(board.needs_kind(r)["chip"])}</h2><p class="mut pvwho">{who}</p>'
                 f'<p class="pvtext">{escape(r.get("text") or "")}</p><div class="nact pvact">{action_buttons(r, full=False)}</div>'
                 f'<p class="pvlinks"><a class="textlink" href="/live/{ref}">See the page</a></p>')
    elif kind == "ready":
        inner = (f'<h2 class="pvt">Ready to check</h2><p class="mut pvwho">{who}</p>'
                 '<p class="pvtext">Filled and tailored. Look it over, then send.</p>'
                 f'<div class="nact pvact"><a class="btn primary" href="/review/{ref}">{"Re-open" if r.get("needs_reopen") else "Check and send"}</a></div>')
    else:
        inner = (f'<h2 class="pvt">Email asks you</h2><p class="mut pvwho">{who}</p><p class="pvtext">{escape(r.get("text") or "")}</p>')
    return f'<aside class="npreview" aria-label="Top item"><div class="pvhead"><span class="pvchip">Top item</span></div>{inner}</aside>'


def render_body(rows: list[dict], ready: list[dict], email_rows: list[dict], *, csrf: str, counts: dict | None) -> str:
    ch = (counts or {}).get("checks") or {}
    unread = ch.get("unread", 0)
    link_only = 0 if unread else ch.get("link_n", 0)
    by: dict[str, list[dict]] = {"questions": [], "signin": [], "form": [], "other": []}
    for r in rows:
        by[group_of(r)].append(r)
    parts, chips = [], []
    top: tuple[str, dict] | None = None
    first = True
    for key, title, note in GROUPS:
        if by[key]:
            cards = "".join(card(needs_row(r, full=True), r["company"], top=first and i == 0) for i, r in enumerate(by[key]))
            if first:
                top = ("app", by[key][0])
            first = False
            parts.append(_group(key, title, len(by[key]), f'<div class="nlist full">{cards}</div>'))
            chips.append((key, title, len(by[key])))
    if email_rows:
        cards = "".join(card(email_row(e), e.get("company") or "", top=first and i == 0) for i, e in enumerate(email_rows))
        top = top or ("email", email_rows[0])
        first = False
        parts.append(_group("email", "Email asks you", len(email_rows), f'<div class="nlist full">{cards}</div>'))
        chips.append(("email", "Email asks you", len(email_rows)))
    if ready:
        cards = "".join(card(ready_row(r), r["company"], top=first and i == 0) for i, r in enumerate(ready))
        top = top or ("ready", ready[0])
        first = False
        rtitle = board.ready_label(ready)
        parts.append(_group("ready", rtitle, len(ready), f'<div class="nlist full">{cards}</div>'))
        chips.append(("ready", rtitle, len(ready)))
    if by["other"]:
        cards = "".join(card(needs_row(r, full=True), r["company"], top=first and i == 0) for i, r in enumerate(by["other"]))
        top = top or ("app", by["other"][0])
        parts.append(_group("other", "Other", len(by["other"]), f'<div class="nlist full">{cards}</div>'))
        chips.append(("other", "Other", len(by["other"])))
    items = len(rows) + len(email_rows) + len(ready)
    bits = []
    if rows:
        bits.append(f"{views._plural(len(rows), 'application needs', 'applications need')} you.")
    if unread:
        stopped = "Today's check stopped early, so " if ch["state"] == "red" and ch["today"] else ""
        y, can = ch.get("run_link_n", 0), ch.get("retry_n", 0) + ch.get("wait_n", 0)
        pts = ([f"{y} {'needs' if y == 1 else 'need'} a new link"] if y else []) + ([f"{can} can be retried"] if can else []) \
            + ([f"{unread - y - can} not checked"] if unread - y - can > 0 else [])
        if pts:
            text = " and ".join(pts) if stopped else ". ".join(p[0].upper() + p[1:] for p in pts)
            bits.append(stopped + text + ".")
        else:
            bits.append(stopped + (f"{unread} companies weren't checked." if unread != 1 else "1 company wasn't checked."))
    if link_only:
        bits.append(f"{link_only} {'company needs' if link_only == 1 else 'companies need'} a new link.")
    empty = "" if (parts or unread or link_only) else '<p class="mut empty">Nothing needs you right now.</p>'
    nc = (counts or {}).get("needs", len(rows))
    cos = (counts or {}).get("needs_cos", 0)
    # the big number is the nav badge's number plus email asks (the P4 email phase adds those to the badge too), so the
    # two agree; Ready to check is not "blocked on you" and is said apart
    big = nc - (counts or {}).get("needs_email", 0) + len(email_rows)  # the badge already holds the email asks
    waiting = ((f'{big} thing{" is" if big == 1 else "s are"} waiting on you. Do the top one first.' if big else "")
               + (f' {len(ready)} ready to check.' if ready else "")).strip()
    if cos:
        chips.append(("unchecked", "Companies", cos))
    sub = f'<p class="mut">{escape(" ".join(bits))}</p>' if bits else '<p class="mut">Each one says what to do. When you finish, it goes back to Applications.</p>'
    total = (f'<small>{nc}: {views._plural((counts or {}).get("needs_apps", len(rows)), "application", "applications")}, '
             f'{views._plural((counts or {}).get("needs_cos", nc - len(rows)), "company", "companies")}</small>') if nc else ""
    chiphtml = "".join(f'<a class="gchip" href="#{k if k == "unchecked" else "g-" + k}">{n} {escape(t)}</a>' for k, t, n in chips)
    hero = (f'<div class="nhero">{f"<span class=nbig>{big}</span>" if big else ""}<div class="nherotx">'
            f'<h1 class="ph">Needs you {total}</h1>' + (f'<p class="herosay">{escape(waiting)}</p>' if waiting else "") + f'{sub}</div>'
            + (f'<nav class="gchips" aria-label="Groups">{chiphtml}</nav>' if chips else "") + "</div>")
    sug = (counts or {}).get("suggestions", 0)
    add = ('<p class="addrow small"><a class="textlink" href="/companies/add">Add a company</a>'
           + (f' <a class="textlink" href="/suggestions">{views._plural(sug, "suggestion", "suggestions")}</a>' if sug else "") + "</p>")
    refs = escape(" ".join(r["ref"] for r in rows))
    toggle = (f'<p class="boardtoggle"><button type="button" class="quietbtn" id="needsboardtoggle" data-refs="{refs}">'
              'Hide Needs you on Home</button></p>')
    grid = (f'<div class="needsgrid"><div class="ngroups">{"".join(parts)}</div>{preview(top)}</div>') if parts else ""
    return (f'{hero}{empty}{grid}{views._unchecked(ch)}{add}{toggle}<p id="msg" role="status"></p>')


def render(ctx: PageCtx):
    ready = board.review_rows(ctx.db, ctx.app.worker)
    try:
        emails = mail_apply.email_rows(ctx.db)
    except Exception:  # noqa: BLE001 - the tracker must never break Needs you
        emails = []
    body = render_body(ctx.needs, ready, emails, csrf=ctx.csrf, counts=ctx.counts)
    return views.layout("Needs you", body, csrf=ctx.csrf, active="/needs", counts=ctx.counts, page="needs", styles=("needs.css",),
                        scripts=("ui.js", "again.js", "signin.js", "formlink.js", "needs.js", "needs-hide.js", "email.js"))
