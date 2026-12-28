"""The Applications page (was Queue) and the Needs-you page. One server-rendered body; static/apps.js swaps in a fresh
copy of ``body`` (from /applications?fragment=1) every few seconds, so the markup has a single source."""

from __future__ import annotations

import re
from html import escape

from . import board, outcomes, views
from .pages_board import action_buttons, needs_row
from .views import _plural, _waited, avatar, pill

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


def _link_tag(r: dict) -> str:
    """\"Added by link\" plus the advisory notes, for a job the owner added by link."""
    if not r.get("by_link"):
        return ""
    notes = "".join(f'<span class="lkwarn">{escape(w)}</span>' for w in r.get("link_warns") or [])
    return f'<span class="lktags"><span class="lktag">Added by link</span>{notes}</span>'


def _card(r: dict, step: str = "") -> str:
    st = r["status"]
    ref = escape(r["ref"])
    mins = r.get("minutes")
    if st == "ready_to_review":
        chip, tone = "Ready to check", "g"
        age = f'waiting {escape(board.span_words(mins))}' if mins is not None and mins >= 1 else ""
        reopen = r.get("needs_reopen")
        action = action_html(r, "ready")
        line = "This form isn't open anymore. Re-open it to fill and check it again." if reopen else "Form filled. Nothing is sent until you type submit."
        live = ""
    else:
        chip, tone = {"selected": ("Picked", "y"), "tailoring": ("Tailoring", "y"), "filling": ("Filling the form", "y")}.get(st, (board.label(st), "y"))
        age = f'working {escape(board.span_words(mins))}' if st != "selected" and mins is not None and mins >= 1 else \
            (f'picked {escape(board.span_words(mins))} ago' if st == "selected" and mins is not None and mins >= 1 else "")
        action = action_html(r, "picked" if st == "selected" else "filling")
        line = step or _clean_msg(r.get("message", ""), st)
        live = '<span class="live"><i></i>Live</span>' if st in ("tailoring", "filling") else ""
    change = _CHANGE.get(st, "")
    return (f'<li class="card acard t-{tone}" id="a-{ref}" data-ref="{ref}" data-status="{escape(st)}" data-name="{escape(r["company"])}" data-change="{escape(change)}">'
            f'{avatar(r["company"])}<div class="ab"><div class="l1"><span class="aco">{escape(r["company"])}</span>'
            f'{pill(st)}{live}<span class="mut small">{age}</span>'
            '<span class="chgtag small" hidden><i></i>Changed since <span class="chgat"></span></span></div>'
            f'<span class="arole">{escape(r["title"])}</span>{_link_tag(r)}{step_bar(st)}<p class="aline">{escape(line)}</p></div>'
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


def body(rows: list[dict], needs: list[dict], apps: list[dict], steps: dict | None = None) -> str:
    """The polled body: the Board (``kview``) and the List of what is in flight (``lview``). ``rows`` are
    board.queue_rows, ``needs`` the server's Needs-you list, ``apps`` the outcomes.list_applications rows and ``steps``
    {ref: "Application Questions, 3 of 4"} for the jobs being filled."""
    steps = steps or {}
    return f'<div class="kview">{kanban(rows, needs, apps, steps)}</div><div class="lview">{_list_body(rows, needs, apps, steps)}</div>'


def _list_body(rows: list[dict], needs: list[dict], apps: list[dict], steps: dict) -> str:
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
        out.append('<p class="mut empty">Nothing picked yet. Pick roles in <a href="/discover">Discover</a> and they show up here.</p>')
    if needs:
        out.append(f'<section class="asec" data-sec="needs"><h2>Needs you <span class="cnt">{n_needs}</span>'
                   '<span class="mut small"> Each one has one button. More options are on the <a href="/needs">Needs you</a> page.</span></h2>'
                   f'<div class="nlist">{"".join(needs_row(r) for r in needs)}</div></section>')
    if ready:
        out.append(f'<section class="asec" data-sec="ready"><h2>{escape(board.ready_label(ready))} <span class="cnt">{n_ready}</span></h2>'
                   f'<ul class="cards">{"".join(_card(r, steps.get(r["ref"], "")) for r in ready)}</ul></section>')
    if prog:
        out.append(f'<section class="asec" data-sec="prog"><h2>In progress <span class="cnt">{n_prog}</span></h2>'
                   f'<ul class="cards">{"".join(_card(r, steps.get(r["ref"], "")) for r in prog)}</ul></section>')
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


def progress_counts(rows: list[dict], needs: list[dict]) -> dict:
    """What is in flight: needs (the Needs-you list), ready (to check) and prog (picked, tailoring, filling)."""
    needs_refs = {r["ref"] for r in needs}
    ready = sum(1 for r in rows if r["status"] == "ready_to_review" and r["ref"] not in needs_refs)
    prog = sum(1 for r in rows if r["status"] in ("selected", "tailoring", "filling") and r["ref"] not in needs_refs)
    return {"needs": len(needs), "ready": ready, "prog": prog, "total": len(needs) + ready + prog}


def step_text(progress: dict | None) -> str:
    """'Application Questions, 3 of 4' from answers.progress (the saved step log); '' when nothing was logged."""
    if not progress or not progress.get("total"):
        return ""
    at = min(progress["done"] + 1, progress["total"])
    cur = progress.get("current") or ""
    return f"{cur}, {at} of {progress['total']}" if cur else f"Step {at} of {progress['total']}"


_ACT_CLASS = {"start": "js-startnow", "reopen": "js-again", "unselect": "js-cancel", "confirm": "js-mailconfirm",
              "markconfirmed": "js-mailconfirm"}


def action_html(r: dict, col: str) -> str:
    """The one primary button (plus quiet secondary ones) for a card, from board.card_action. Needs-you cards use
    pages_board.action_buttons so the Keychain, email-code, consent and form-link flows are the Needs you page's own."""
    ref = escape(r["ref"])
    if col == "needs":
        return action_buttons(r, full=False)
    ca = board.card_action(r, col)
    mid = f' data-message-id="{escape(str(r["email_message_id"]))}"' if r.get("email_message_id") and ca["act"] == "confirm" else ""
    if ca["href"]:
        prim = f'<a class="btn primary bprimary" href="{escape(ca["href"])}">{escape(ca["label"])}</a>'
    else:
        prim = f'<button type="button" class="primary bprimary {_ACT_CLASS.get(ca["act"], "")}" data-ref="{ref}"{mid}>{escape(ca["label"])}</button>'
    sec = "".join(f'<button type="button" class="ghost {_ACT_CLASS.get(x["act"], "")}" data-ref="{ref}">{escape(x["label"])}</button>'
                  for x in ca["secondary"])
    note = f'<span class="small mut">{escape(ca["note"])}</span>' if ca["note"] else ""
    hint = ""
    if ca.get("hint"):
        link = (f' <a href="{escape(ca["hint_url"])}" target="_blank" rel="noopener">Open the link</a>' if ca.get("hint_url") else "")
        hint = f'<span class="small mut lkhint">{escape(ca["hint"])}{link}</span>'
    return f'{prim}{sec}{note}{hint}'


BOARD_MAX = 4
KCOLS = (("selected", "picked"), ("filling", "filling"), ("needs_you", "needs"), ("ready_to_review", "ready"), ("submitted", "sent"))


def _bavatar_card(r: dict, cls: str, inner: str, extra: str = "") -> str:
    ref = escape(r["ref"])
    return (f'<li class="bcard {cls}" id="k-{ref}" data-bref="{ref}"{extra}>{avatar(r["company"])}<div class="bb">'
            f'<b class="bco">{escape(r["company"])}</b><span class="brole">{escape(r["title"])}</span>{_link_tag(r)}{inner}</div></li>')


def _k_picked(r: dict) -> str:
    mins = r.get("minutes")
    age = f'picked {escape(board.span_words(mins))} ago' if mins is not None and mins >= 1 else ""
    return _bavatar_card(r, "bc-picked", f'<span class="bmeta small mut">{age}</span><div class="nact">{action_html(r, "picked")}</div>')


def _k_filling(r: dict, step: str) -> str:
    st = r["status"]
    mins = r.get("minutes")
    age = f'working {escape(board.span_words(mins))}' if mins is not None and mins >= 1 else ""
    line = step or _clean_msg(r.get("message", ""), st)
    return _bavatar_card(r, "bc-filling", f'<span class="aline small">{escape(line)}</span>{step_bar(st)}'
                         f'<span class="bmeta small mut"><span class="live"><i></i>Live</span> {age}</span><div class="nact">{action_html(r, "filling")}</div>')


def _k_needs(r: dict) -> str:
    k = board.needs_kind(r)
    ref = escape(r["ref"])
    prog = f'<span class="small mut">{escape(r["progress"]["line"])}</span>' if r.get("progress") else ""
    return (f'<li class="bcard bc-needs nrow k-{k["kind"]}" id="k-{ref}" data-bref="{ref}">{avatar(r["company"])}<div class="bb">'
            f'<b class="bco">{escape(r["company"])}</b><span class="brole">{escape(r["title"])}</span>{_link_tag(r)}'
            f'<span class="kchip">{escape(k["chip"])}</span><span class="nline">{escape(r["text"])}</span>{prog}'
            f'<span class="bmeta small mut">{escape(_waited(r))}</span></div>'
            f'<div class="nact">{action_html(r, "needs")}</div><span class="mut small" data-again-msg role="status"></span></li>')


def _k_ready(r: dict) -> str:
    ref = escape(r["ref"])
    mins = r.get("minutes")
    age = f'waiting {escape(board.span_words(mins))}' if mins is not None and mins >= 1 else ""
    reopen = r.get("needs_reopen")
    line = "This form isn't open anymore." if reopen else "Form filled. Nothing is sent until you type submit."
    return _bavatar_card(r, "bc-ready", f'<span class="aline small">{line}</span><span class="bmeta small mut">{age}</span>'
                         f'<div class="nact">{action_html(r, "ready")}</div>')


def _k_sent(a: dict, today=None) -> str:
    key = a["key"]
    tag = outcomes.OUTCOME_TAG.get(key, "")
    age = outcomes.age_text(a["submitted_at"], today)
    if a.get("confirmed_by_email"):
        conf = '<span class="mtag em">Confirmed by email</span>'
    elif a.get("email_configured") and a.get("no_confirmation", outcomes.age_days(a["submitted_at"], today) >= 2):
        conf = '<span class="mtag">No confirmation yet</span>'
    else:
        conf = ""
    due = '<span class="warn">follow-up due</span>' if a["due"] else ""
    otag = f'<span class="otag o-{escape(outcomes.chip_key(key))}">{escape(tag)}</span>' if tag else ""
    return (f'<li class="bcard bc-sent" id="k-{escape(a["ref"])}" data-bref="{escape(a["ref"])}">{avatar(a["company"])}<div class="bb">'
            f'<b class="bco">{escape(a["company"])}</b><span class="brole">{escape(a["title"])}</span>'
            f'<span class="bmeta small mut">{escape(age)}{" · " if age and due else ""}{due}</span>'
            f'{otag}{conf}{outcomes._tags({"manual": a.get("manual")})}<div class="nact">{action_html(a, "sent")}</div></div></li>')


def _kcol(status: str, key: str, cards: list[str], *, cap: bool = True, addnote: str = "", title: str = "") -> str:
    shown = cards if not cap else cards[:BOARD_MAX]
    rest = len(cards) - len(shown)
    items = "".join(shown) + "".join(c.replace('class="bcard', 'class="bcard xtra', 1).replace("<li ", "<li hidden ", 1) for c in cards[BOARD_MAX:] if cap)
    more = f'<button type="button" class="bmore" data-more>+ {rest} more</button>' if rest > 0 else ""
    empty = "" if cards else '<p class="bnone mut small">None</p>'
    return (f'<section class="bcol bk-{key}" data-col="{key}" aria-label="{escape(title or board.label(status))}">'
            f'<h3>{pill(status) if not title else f'<span class="st st-{escape(status)}">{escape(title)}</span>'}<span class="bn">{len(cards)}</span></h3><ul class="bcards">{items}</ul>{empty}{more}{addnote}</section>')


def kanban(rows: list[dict], needs: list[dict], apps: list[dict], steps: dict, today=None) -> str:
    """The Board: Picked, Filling, Needs you, Ready to check, Sent, then a collapsed Closed row. Status words and
    colours are the shared ones (board.label and the .st-<status> classes)."""
    needs_refs = {r["ref"] for r in needs}
    free = [r for r in rows if r["ref"] not in needs_refs]
    sel = [r for r in free if r["status"] == "selected"]
    for n, r in enumerate(sel):
        r["ahead"] = n
    picked = [_k_picked(r) for r in sel]
    filling = [_k_filling(r, steps.get(r["ref"], "")) for r in sorted(free, key=lambda r: {"filling": 0}.get(r["status"], 1))
               if r["status"] in ("tailoring", "filling")]
    ready = [_k_ready(r) for r in free if r["status"] == "ready_to_review"]
    sent_rows = sorted((a for a in apps if not outcomes.is_closed_key(a["key"])), key=lambda a: a["submitted_at"] or "", reverse=True)
    closed = [a for a in sorted(apps, key=lambda a: a["submitted_at"] or "", reverse=True) if outcomes.is_closed_key(a["key"])]
    if not (rows or needs or apps):
        return ('<section class="card dayone"><div class="d1art" aria-hidden="true"><i class="y"></i><i class="b"></i><i class="g"></i></div>'
                '<h2>Nothing in progress yet</h2><p class="mut">Pick roles in Discover and they move across this board: picked, filling, '
                'needs you, ready to check, then sent.</p><p class="d1btns"><a class="btn primary" href="/discover">Open Discover</a>'
                '<button type="button" class="btn js-addopen">+ Add an application</button></p></section>')
    cols = (_kcol("selected", "picked", picked) + _kcol("filling", "filling", filling)
            + _kcol("needs_you", "needs", [_k_needs(r) for r in needs], cap=False) + _kcol("ready_to_review", "ready", ready, title=board.ready_label(r for r in free if r["status"] == "ready_to_review").lower())
            + _kcol("submitted", "sent", [_k_sent(a, today) for a in sent_rows]))
    cl = ""
    if closed:
        by = {k: sum(1 for a in closed if outcomes.chip_key(a["key"]) == k) for k in ("rejected", "withdrawn")}
        parts = " · ".join(f"{t} {by[k]}" for k, t in (("rejected", "Employer said no"), ("withdrawn", "Withdrawn")) if by[k])
        cl = (f'<details class="bclosed"><summary><b>Closed</b> <span class="cn">{len(closed)}</span><span class="cparts">{escape(parts)}</span></summary>'
              f'<ul class="bcards cl">{"".join(_k_sent(a, today) for a in closed)}</ul></details>')
    return f'<div class="board">{cols}</div>{cl}'


def page_head(live: bool = False, view: str = "board") -> str:
    """The Applications header: title on the left, the Board | List switch on the right."""
    liv = ' <span class="live"><i></i><small class="mut" id="liveat">Updates by itself</small></span>' if live else ""
    sw = ('<div class="vswitch" role="group" aria-label="View">'
          f'<button type="button" class="vbtn" data-view="board" aria-pressed="{"true" if view == "board" else "false"}">Board</button>'
          f'<button type="button" class="vbtn" data-view="list" aria-pressed="{"true" if view == "list" else "false"}">List</button></div>')
    return f'<div class="apphead"><h1 class="ph">Applications{liv}</h1>{sw}</div>'


def queue_page(rows: list[dict], needs: list[dict], apps: list[dict], *, csrf: str, worker: bool, counts: dict | None = None,
               steps: dict | None = None, sent_html: str = "", add_html: str = "", view: str = "board", force: bool = False) -> str:
    """The Applications page: one Board of progress through the tool (Picked, Filling, Needs you, Ready to check, Sent)
    and a List of the same plus the Sent list. ``view`` is the server's first choice; apps.js applies the device's saved
    choice unless ``force`` (a deep link such as ?tab=sent)."""
    note = "" if worker else '<p class="warn">Viewing only: the worker is off.</p>'
    since = ('<section class="since" id="since" hidden aria-label="Since you left"><div class="sh2"><h2>Since you left at <span id="sinceat"></span></h2>'
             '<button type="button" class="textbtn" id="sinceseen">Mark all seen</button></div><ul id="sincelist"></ul>'
             '<p class="mut small">Remembered on this device only, so another phone or browser starts fresh.</p></section>')
    head = page_head(live=True, view=view) + '<p class="mut pgsub">Everything you picked, from pick to sent. What needs you comes first.</p>'
    inner = (f'{head}{note}{since}<div class="toolbar">{add_html}</div>'
             f'<div id="appsbody" aria-live="polite">{body(rows, needs, apps, steps)}</div><div class="lview">{sent_html}</div>')
    return views.layout("Applications", f'<div id="appsroot" data-view="{view}"{" data-force=\"1\"" if force else ""}>{inner}</div>',
                        csrf=csrf, active="/applications", counts=counts,
                        scripts=("ui.js", "again.js", "signin.js", "formlink.js", "apps.js", "applied.js", "email.js", "addlink.js"), page="apps",
                        styles=("apps.css", "addlink.css"))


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
