"""Needs you /needs (same URL, wording, buttons and POST routes; UI reorg groups the rows by what to do).
Groups, in order: Answer questions, Sign-in, Form problems, Email asks you, Ready to check, Other. A group with no
rows is not shown, and a row that fits no group lands in Other so nothing is ever hidden."""

from __future__ import annotations

from html import escape

from . import board, views
from .pages_board import needs_row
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
            f'<span class="nbadge">{n}</span>' + (f'<span class="mut small gnote">{escape(note)}</span>' if note else "") + "</div>")


def _group(key: str, title: str, n: int, inner: str, note: str = "") -> str:
    return f'<section class="ngrp" id="g-{key}" data-group="{key}" aria-label="{escape(title)}">{_head(title, n, key, note)}{inner}</section>'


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


def render_body(rows: list[dict], ready: list[dict], email_rows: list[dict], *, csrf: str, counts: dict | None) -> str:
    ch = (counts or {}).get("checks") or {}
    unread = ch.get("unread", 0)
    link_only = 0 if unread else ch.get("link_n", 0)
    by: dict[str, list[dict]] = {"questions": [], "signin": [], "form": [], "other": []}
    for r in rows:
        by[group_of(r)].append(r)
    parts = []
    for key, title, note in GROUPS:
        if by[key]:
            parts.append(_group(key, title, len(by[key]), f'<div class="nlist full">{"".join(needs_row(r, full=True) for r in by[key])}</div>', note))
    if email_rows:
        parts.append(_group("email", "Email asks you", len(email_rows), f'<div class="nlist full">{"".join(email_row(e) for e in email_rows)}</div>',
                            "Something an email says needs your answer."))
    if ready:
        parts.append(_group("ready", "Ready to check", len(ready), f'<div class="nlist full">{"".join(ready_row(r) for r in ready)}</div>',
                            "Filled and waiting for your look."))
    if by["other"]:
        parts.append(_group("other", "Other", len(by["other"]), f'<div class="nlist full">{"".join(needs_row(r, full=True) for r in by["other"])}</div>'))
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
    sub = f'<p class="mut">{escape(" ".join(bits))}</p>' if bits else '<p class="mut">Each one says what to do. When you finish, it goes back to Applications.</p>'
    sug = (counts or {}).get("suggestions", 0)
    add = ('<p class="addrow"><a class="btn ghostlink" href="/companies/add">Add a company</a>'
           + (f' <a class="sugglink" href="/suggestions">{views._plural(sug, "suggestion", "suggestions")}</a>' if sug else "") + "</p>")
    nc = (counts or {}).get("needs", len(rows))
    total = (f'<small>{nc}: {views._plural((counts or {}).get("needs_apps", len(rows)), "application", "applications")}, '
             f'{views._plural((counts or {}).get("needs_cos", nc - len(rows)), "company", "companies")}</small>') if nc else ""
    refs = escape(" ".join(r["ref"] for r in rows))
    toggle = (f'<p class="boardtoggle"><button type="button" class="quietbtn" id="needsboardtoggle" data-refs="{refs}">'
              'Hide Needs you on the Board</button></p>')
    return (f'<h1 class="ph">Needs you {total}</h1>{sub}{add}{empty}<div class="ngroups">{"".join(parts)}</div>'
            f'{views._unchecked(ch)}{toggle}<p id="msg" role="status"></p>')


def render(ctx: PageCtx):
    ready = board.review_rows(ctx.db, ctx.app.worker)
    body = render_body(ctx.needs, ready, [], csrf=ctx.csrf, counts=ctx.counts)
    return views.layout("Needs you", body, csrf=ctx.csrf, active="/needs", counts=ctx.counts, page="needs", styles=("needs.css",),
                        scripts=("ui.js", "again.js", "signin.js", "formlink.js", "needs.js", "needs-hide.js"))
