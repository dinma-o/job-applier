"""Profile /profile (UI reorg): the facts that fill forms, VIEW-ONLY. No forms, no save buttons, no web writes.

Read through the project's own loader (config.load_profile) and answer bank. Values are escaped and never logged."""

from __future__ import annotations

from html import escape
from urllib.parse import urlsplit

from .. import config
from ..apply import answer_bank as bank
from . import views
from .pagectx import PageCtx

SECTIONS = (("education", "Education"), ("authorization", "Work authorization"), ("salary", "Salary"),
            ("basics", "Basics"), ("experience", "Experience"), ("skills", "Skills"), ("resumes", "Resumes"), ("answers", "Answer bank"))
MISSING = "Missing — add it in config/profile.toml"
MAX_BANK_ROWS = 500
_PLACEHOLDER_GPA = {"0", "0.0", "0.00"}


def _edu(p) -> list:
    return [e for e in p.experiences if e.kind == "education"]


def completeness(p) -> list[tuple[str, bool]]:
    """The 8 things forms need: [(label, present)]."""
    fa = p.fixed_answers
    edu = _edu(p)
    return [("Name", bool(p.name.strip())), ("Email", bool(p.email.strip())), ("Phone", bool(p.phone.strip())),
            ("City or address", bool(p.location.strip())),
            ("Work authorization", bool((fa.get("work_authorization") or "").strip())),
            ("Education (school and degree)", any(e.org.strip() and e.title.strip() for e in edu)),
            ("Graduation date", any(e.end.strip() for e in edu)),
            ("GPA", bool((fa.get("gpa") or "").strip()) and (fa.get("gpa") or "").strip() not in _PLACEHOLDER_GPA)]


def _kv(rows: list[tuple[str, str]], optional: tuple[str, ...] = ()) -> str:
    """Rows of label/value. An empty value is "Missing" (warning) when forms need it, else "Optional, not set" (neutral)."""
    out = ""
    for k, v in rows:
        gap = (f'<span class="pf-opt">Optional, not set</span>' if k in optional else f'<span class="pf-miss">{escape(MISSING)}</span>')
        val = escape(v) if v.strip() else gap
        out += f"<dt>{escape(k)}</dt><dd>{val}</dd>"
    return f'<dl class="pf-kv">{out}</dl>'


def _link_label(url: str) -> str:
    u = urlsplit(url)
    return (u.netloc + u.path).rstrip("/") if u.netloc else url


def _links(links: dict) -> str:
    out = ""
    for k, url in links.items():
        if not url:
            continue
        safe = url.startswith(("https://", "http://"))
        label = escape(_link_label(url))
        val = f'<a href="{escape(url, quote=True)}" rel="noopener noreferrer" target="_blank">{label}</a>' if safe else label
        out += f"<dt>{escape(k.capitalize())}</dt><dd>{val}</dd>"
    return f'<dl class="pf-kv">{out}</dl>' if out else '<p class="pf-sm pf-mut">No links in the profile.</p>'


def _span(e) -> str:
    return " to ".join(x for x in (e.start, e.end) if x)


def _timeline(items: list, tone_cycle=("y", "g", "b", "p")) -> str:
    out = ""
    for i, e in enumerate(items):
        meta = " · ".join(x for x in (e.org, _span(e), e.location) if x)
        bullets = "".join(f"<li>{escape(b.text)}</li>" for b in e.bullets[:4])
        extra = f'<li class="pf-mut">+{len(e.bullets) - 4} more</li>' if len(e.bullets) > 4 else ""
        out += (f'<div class="pf-e"><span class="pf-av {tone_cycle[i % 4]}">{escape((e.org or e.title or "?")[:1].upper())}</span>'
                f'<div><b>{escape(e.title)}</b><div class="pf-sm pf-mut">{escape(meta)}</div>'
                f'{f"<ul>{bullets}{extra}</ul>" if bullets else ""}</div></div>')
    return f'<div class="pf-tl">{out}</div>'


def _empty(msg: str) -> str:
    return f'<p class="pf-sm pf-mut">{escape(msg)}</p>'


def _card(sec_id: str, title: str, body: str, note: str = "") -> str:
    return (f'<section class="pf-card" id="{sec_id}"><div class="pf-ch"><h2>{escape(title)}</h2>{note}</div>{body}</section>')


def _resumes(ctx: PageCtx) -> str:
    s = ctx.settings
    base = s.path(s.resume.template).is_file()
    base_row = ('<div class="pf-li base"><div class="pf-tx"><b>Base resume template</b><span>' + escape(s.resume.template) +
                '</span></div><span class="pf-chip w">Base</span></div>' if base else
                '<div class="pf-li"><div class="pf-tx"><b>No base resume template</b>'
                f'<span>Expected at {escape(s.resume.template)}</span></div></div>')
    rows = ""
    try:
        from . import outcomes
        apps = outcomes.list_applications(ctx.db)[:8]
        outcomes.sent_files(ctx.db, s, apps)
        for r in apps:
            res = next((h for lab, h in r.get("files", []) if lab == "Resume"), "")
            if not res:
                continue
            rows += (f'<div class="pf-li"><div class="pf-tx"><b>{escape(r["title"])} · {escape(r["company"])}</b>'
                     f'<span>Tailored for this application</span></div><span class="pf-chip g">{escape(r["stage"])}</span>'
                     f'<a class="pf-btn" href="{escape(res, quote=True)}">Open</a></div>')
    except Exception:  # noqa: BLE001 - a missing packet never breaks the page
        rows = ""
    tail = rows or _empty("No tailored resumes yet. They show here after you apply.")
    return _card("resumes", "Resumes", f'<div class="pf-list">{base_row}{rows}</div>' + ("" if rows else tail))


def _bank(ctx: PageCtx) -> str:
    s = ctx.settings
    try:
        entries = bank.load_bank(s.path(s.paths.answer_bank))
    except Exception:  # noqa: BLE001
        entries = []
    if not entries:
        return _card("answers", "Answer bank", _empty("No saved answers yet. The app saves one when you ask it to remember an answer."))
    rows = ""
    for e in entries[:MAX_BANK_ROWS]:
        learned = bool(e.source_job)
        state = ("" if e.approved else '<span class="pf-chip y">Not approved</span> ')
        rows += (f'<div class="pf-bank" data-q="{escape((e.question_pattern + " " + e.answer + " " + e.scope).lower(), quote=True)}">'
                 f'<b class="pf-bq">{escape(e.question_pattern)}</b><span class="pf-ba">{escape(e.answer)}</span>'
                 f'<span class="pf-bm">{state}<span class="pf-chip {"b" if learned else "g"}">{"Learned" if learned else "Set"}</span> '
                 f'<span class="pf-chip line">{escape(e.scope) if e.scope else "Everywhere"}</span></span></div>')
    more = (f'<p class="pf-sm pf-mut">Showing the first {MAX_BANK_ROWS} of {len(entries)}.</p>' if len(entries) > MAX_BANK_ROWS else "")
    search = ('<label class="pf-search"><span class="pf-sr">Search answers</span>'
              '<input type="search" id="bank-q" placeholder="Search answers" autocomplete="off"></label>')
    note = f'<span class="pf-mut pf-n">· {len(entries)} answer{"" if len(entries) == 1 else "s"}</span>'
    body = (f'<div class="pf-bar">{search}</div><div class="pf-banklist" id="banklist">{rows}</div>'
            '<p class="pf-sm pf-mut" id="bank-none" hidden>No answers match.</p>' + more)
    return _card("answers", "Answer bank", body, note)


def _nav() -> str:
    return ('<nav class="pf-nav" aria-label="Profile sections">'
            + "".join(f'<a class="pf-chip lg{" on" if i == 0 else ""}" href="#{k}">{escape(n)}</a>' for i, (k, n) in enumerate(SECTIONS))
            + "</nav>")


def _layout(ctx: PageCtx, body: str, scripts=("ui.js",)):
    return views.layout("Profile", f'<div class="pf-page">{body}</div>', csrf=ctx.csrf, active="/profile", counts=ctx.counts,
                        scripts=scripts, styles=("profile.css",), page="profile")


def render(ctx: PageCtx):
    note = '<p class="pf-note">Read-only. Edit config/profile.toml on the Mac; the app reads it on the next run.</p>'
    try:
        p = config.load_profile(ctx.settings)
    except FileNotFoundError:
        return _layout(ctx, '<h1 class="pf-h1">Profile</h1>' + note + '<div class="pf-card"><h2>No profile yet</h2>'
                       '<p>Copy config/profile.example.toml to config/profile.toml on the Mac and fill it in. '
                       'Your details will show here, read-only.</p></div>')
    except Exception:  # noqa: BLE001 - never echo the file's content in an error
        return _layout(ctx, '<h1 class="pf-h1">Profile</h1>' + note + '<div class="pf-card"><h2>The profile could not be read</h2>'
                       '<p>config/profile.toml has a mistake. Fix it on the Mac; run ./run doctor if it helps.</p></div>')
    fa = p.fixed_answers
    comp = completeness(p)
    got = sum(1 for _, ok in comp if ok)
    missing = [n for n, ok in comp if not ok]
    meter = (f'<div class="pf-meter"><b>{got} of {len(comp)} needed for forms</b>'
             f'<div class="pf-prog"><i style="width:{round(100 * got / len(comp))}%"></i></div>'
             + (f'<span class="pf-sm pf-mut">Missing: {escape(", ".join(missing))}</span>' if missing else
                '<span class="pf-sm pf-mut">Everything forms ask for is here.</span>') + '</div>')
    meta = "".join(f"<span>{escape(x)}</span>" for x in (p.location, p.email) if x)
    head = (f'<div class="pf-top"><span class="pf-avl">{escape((p.name or "?")[:1].upper())}</span><div class="pf-who">'
            f'<h1 class="pf-h1">{escape(p.name) if p.name else "Profile"}</h1><div class="pf-meta">{meta}</div></div>{meter}</div>')
    basics = _card("basics", "Basics and address",
                   _kv([("Name", p.name), ("Email", p.email), ("Phone", p.phone), ("City or address", p.location)])
                   + '<h3 class="pf-h3">Links</h3>' + _links(p.links)
                   + (f'<h3 class="pf-h3">Summary</h3><p class="pf-sm">{escape(p.summary)}</p>' if p.summary else ""))
    auth = _card("authorization", "Work authorization and sponsorship", _kv([
        ("Authorized to work", fa.get("work_authorization", "")), ("Needs sponsorship", fa.get("sponsorship_required", "")),
        ("Willing to relocate", fa.get("willing_to_relocate", "")), ("Available from", fa.get("available_from", ""))],
        optional=("Needs sponsorship", "Willing to relocate", "Available from")))
    salary = _card("salary", "Salary", _kv([("Expectation", fa.get("salary_expectation", "")), ("Posted range is fine", fa.get("salary_ok", ""))],
        optional=("Expectation", "Posted range is fine")))
    edu = _edu(p)
    gpa = (fa.get("gpa") or "").strip()
    edu_body = ((_timeline(edu) if edu else f'<p class="pf-miss">{escape(MISSING)}</p>')
                + _kv([("GPA", "" if gpa in _PLACEHOLDER_GPA else gpa)]))
    work = [e for e in p.experiences if e.kind != "education"]
    skills = ""
    for cat, items in p.skills.items():
        if items:
            skills += (f'<div class="pf-skg"><h4>{escape(cat.replace("_", " ").capitalize())}</h4><div class="pf-chips">'
                       + "".join(f'<span class="pf-chip g">{escape(i)}</span>' for i in items) + '</div></div>')
    body = (head + note + _nav() + '<div class="pf-cols">' + _card("education", "Education", edu_body) + auth + "</div>"
            + '<div class="pf-cols">' + salary + basics + "</div>"
            + _card("experience", "Experience", _timeline(work) if work else _empty("No work or project entries in the profile."))
            + _card("skills", "Skills", f'<div class="pf-cols3">{skills}</div>' if skills else _empty("No skills listed."))
            + _resumes(ctx) + _bank(ctx))
    return _layout(ctx, body, scripts=("ui.js", "profile.js"))
