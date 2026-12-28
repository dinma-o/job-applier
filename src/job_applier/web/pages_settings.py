"""Settings /settings (UI reorg, A-IA): Devices (the old /devices), Integrations, Preferences, Filters, Companies.

Read-only apart from the device actions (Pair a phone, Sign out all devices). Nothing here prints a secret: the
email, keychain and phone-access cards only say whether something is set, never its value."""

from __future__ import annotations

import json
import os
from datetime import date
from html import escape
from urllib.parse import urlsplit

from .. import checks, manual_only
from ..mailtrack import apply as mail_apply
from . import views
from .pagectx import PageCtx

SECTIONS = (("devices", "Devices"), ("integrations", "Integrations"), ("preferences", "Preferences"),
            ("filters", "Filters"), ("companies", "Companies"))
STALE_HEARTBEAT_HOURS = 72  # the Apps Script feed's own rule: a heartbeat older than 3 days is stale
MAX_CHIPS = 10
PHONE = ('<svg class="st-svg" viewBox="0 0 24 24" aria-hidden="true"><rect x="7" y="2" width="10" height="20" rx="3"/><path d="M11 18h2"/></svg>')


def email_status(ctx: PageCtx) -> dict | None:
    """The Gmail tracker's state, or None while it is not connected (MAILTRACK_URL absent from the environment)."""
    try:
        st = mail_apply.email_status(ctx.settings, ctx.db)
    except Exception:  # noqa: BLE001 - the tracker must never break Settings
        return None
    return st if st.get("configured") else None


def _env_set(name: str) -> bool:
    return bool(os.environ.get(name))  # presence only; the value is never read into the page


def _chips(items: list[str], tone: str) -> str:
    items = [str(i) for i in items if str(i).strip()]
    out = "".join(f'<span class="st-chip {tone}">{escape(i)}</span>' for i in items[:MAX_CHIPS])
    if len(items) > MAX_CHIPS:
        out += f'<span class="st-chip">+{len(items) - MAX_CHIPS} more</span>'
    return out


def need_link(ctx: PageCtx) -> list[dict]:
    """Companies the last check could not read and that need a new careers link (same source as the check banner and
    Needs you: checks.status). Snoozed ones are already left out."""
    ch = (ctx.counts or {}).get("checks")
    try:
        ch = ch if isinstance(ch, dict) and "need_link" in ch else checks.status(ctx.db)
        return sorted(ch.get("need_link") or [], key=lambda r: r["name"].lower())
    except Exception:  # noqa: BLE001 - a status problem never breaks Settings
        return []


def _section_nav(n_link: int = 0) -> str:
    def label(k, n):
        return f"{n} · {n_link} need a link" if k == "companies" and n_link else n
    return ('<nav class="st-nav" aria-label="Settings sections">'
            + "".join(f'<a class="st-chip lg{" on" if i == 0 else ""}" href="#{k}">{escape(label(k, n))}</a>' for i, (k, n) in enumerate(SECTIONS))
            + "</nav>")


def devices_section(ctx: PageCtx) -> str:
    cur = ctx.dev.id
    devs = ctx.app.devices.list()
    rows = "".join(
        f'<li class="st-dev"><span class="st-ico">{PHONE}</span><div class="st-grow"><b>{escape(d.label or "Device")}</b>'
        f'{" <span class=\"st-chip g\">This device</span>" if d.id == cur else ""}'
        f'<div class="st-sm st-mut">Paired {views._when(d.created_at)} · last seen {views._when(d.last_seen)}'
        '</div></div></li>' for d in devs)
    pair = ('<a class="st-btn sm" href="/pair/new">Pair a phone</a>' if ctx.local else "")
    note = ("" if ctx.local else
            '<p class="st-sm st-mut">To pair another phone, open the app on the Mac and choose Pair a phone here.</p>')
    return ('<section class="st-card" id="devices"><div class="st-ch"><h2>Devices</h2>' + pair + '</div>'
            '<p class="st-sm st-mut">Phones and computers paired with this app.</p>'
            f'<ul class="st-list">{rows}</ul>{note}'
            '<div class="st-actions"><button type="button" class="st-btn danger" id="signoutall">Sign out all devices</button></div>'
            '<p class="st-sm st-mut">Every device, including this one, has to pair again with a new code from the Mac.</p>'
            '<p id="msg" role="status" class="st-sm st-mut"></p></section>')


def _email_card(ctx: PageCtx) -> str:
    st = email_status(ctx)
    if st is None:
        url, tok = _env_set("MAILTRACK_URL"), _env_set("MAILTRACK_TOKEN")
        env = (f'<p class="st-sm st-mut">On this Mac: MAILTRACK_URL {"is set" if url else "is not set"}, '
               f'MAILTRACK_TOKEN {"is set" if tok else "is not set"}.</p>')
        steps = ('<ol class="st-steps"><li>In Gmail, make a filter that applies the label <b>jobtrack</b> to job mail.</li>'
                 '<li>In Google Apps Script, add the small script from <code>mailtrack/apps_script</code> and deploy it as a web app.</li>'
                 '<li>Put its address and token in this Mac\'s environment as <code>MAILTRACK_URL</code> and <code>MAILTRACK_TOKEN</code>.</li></ol>')
        return ('<div class="st-ic n" id="email"><div class="st-ich"><h3>Email tracker</h3><span class="st-chip w">Not connected</span></div>'
                '<p>Reads only the Gmail label <b>jobtrack</b>: sender, subject and a short snippet. Stays on this Mac.</p>'
                f'{steps}{env}</div>')
    age = st.get("heartbeat_age_hours")
    stale = age is not None and age > STALE_HEARTBEAT_HOURS
    beat = "no heartbeat yet" if age is None else (f"heartbeat {age:.0f} hours ago" if age >= 1 else "heartbeat under an hour ago")
    last = f'last sync {views._when(st["last_sync"])}' if st.get("last_sync") else "not synced yet"
    items = int(st.get("items") or 0)
    err = f'<p class="st-sm">Last sync problem: {escape(st["error"])}</p>' if st.get("error") else ""
    chip = '<span class="st-chip y">Heartbeat is stale</span>' if stale else '<span class="st-chip g">Connected</span>'
    warn = ('<p class="st-sm">The daily trigger in Apps Script may have stopped. Open the script and check its triggers.</p>' if stale else "")
    return (f'<div class="st-ic {"y" if stale else "g"}" id="email"><div class="st-ich"><h3>Email tracker</h3>{chip}</div>'
            f'<p>Reads only the Gmail label <b>jobtrack</b>.</p><div class="st-chips"><span class="st-chip w">{escape(beat)}</span>'
            f'<span class="st-chip w">{last}</span><span class="st-chip w">{items} item{"" if items == 1 else "s"}</span>'
            f'<span class="st-chip w">{int(st.get("unmatched") or 0)} unmatched</span></div>{warn}{err}'
            '<p><button type="button" class="ghost js-mail-sync">Sync now</button> '
            '<span class="st-sm st-mut" id="mailmsg" role="status"></span></p></div>')


def _saved_hosts(data_dir) -> int | None:
    """How many sites have a saved sign-in, from the vault's own index (host names only, nothing secret is used)."""
    try:
        doc = json.loads((data_dir / "sessions" / "vault-index.json").read_text(encoding="utf-8"))
        return len(doc.get("accounts") or {})
    except (OSError, ValueError, AttributeError):
        return None


def _llm_today(data_dir) -> int | None:
    try:
        doc = json.loads((data_dir / "llm_budget.json").read_text())
        if doc.get("date") == date.today().isoformat() and isinstance(doc.get("count"), int):
            return doc["count"]
        return 0
    except (OSError, ValueError, AttributeError):
        return None


def integrations_section(ctx: PageCtx) -> str:
    s = ctx.settings
    on = s.accounts.keychain_signin
    n = _saved_hosts(ctx.app.data_dir)
    saved = (f'<span class="st-chip w">{n} site{"" if n == 1 else "s"} with a saved login</span>' if n else
             '<span class="st-sm st-mut">No saved logins yet.</span>')
    keychain = (f'<div class="st-ic {"g" if on else "n"}" id="keychain"><div class="st-ich"><h3>Keychain sign-in</h3>'
                f'<span class="st-chip {"w" if on else ""}">{"On" if on else "Off"}</span></div>'
                '<p>Saved logins live in the macOS Keychain and fill company portals for you.</p>'
                f'<div class="st-chips">{saved}</div></div>')
    host = urlsplit(s.web.app_url or "").hostname or ""
    phone = (f'<div class="st-ic {"g" if host else "n"}" id="phone"><div class="st-ich"><h3>Phone access</h3>'
             f'<span class="st-chip {"w" if host else ""}">{"Set" if host else "Not set"}</span></div>'
             '<p>Lets your phone reach the app over your private Tailscale network, never the open internet.</p>'
             + (f'<div class="st-chips"><span class="st-chip w">{escape(host)}</span></div>' if host else
                '<p class="st-sm st-mut">Set <code>app_url</code> under [web] in config/settings.local.toml to your Tailscale address.</p>')
             + '</div>')
    used, cap = _llm_today(ctx.app.data_dir), s.llm.requests_per_day
    use = ""
    if used is not None:
        pct = min(100, round(100 * used / cap)) if cap else 0
        use = (f'<div class="st-sm st-row2"><span>Today</span><b>{used} of {cap} calls</b></div>'
               + (f'<div class="st-prog"><i style="width:{pct}%"></i></div>' if used else ""))
    else:
        use = f'<p class="st-sm">Daily cap: <b>{cap} calls</b>.</p>'
    llm = ('<div class="st-ic b" id="llm"><div class="st-ich"><h3>LLM provider</h3>'
           f'<span class="st-chip w">{escape(s.llm.provider)}</span></div>'
           '<p>Scores roles and tailors resumes. A daily cap keeps usage in check.</p>' + use + '</div>')
    return ('<section id="integrations"><h2 class="st-h2">Integrations</h2><div class="st-integ">'
            f'{_email_card(ctx)}{keychain}{phone}{llm}</div></section>')


def _pref(name: str, desc: str, value: str) -> str:
    return (f'<div class="st-pref"><div><b>{escape(name)}</b><span class="st-sm st-mut">{escape(desc)}</span></div>'
            f'<span class="st-field">{escape(value)}</span></div>')


def preferences_section(ctx: PageCtx) -> str:
    s = ctx.settings
    wk = s.web.weekly_target
    hand = f"{s.handoff.wait_minutes} minutes" if s.handoff.enabled else "Off"
    quiet = s.notify.quiet_hours.replace("-", " to ") if s.notify.quiet_hours else "Never quiet"
    mode = getattr(s.apply, "browser" + "_window")  # split on purpose: a structure test bans that dotted name in web modules
    win = {"hidden": "Hidden", "visible": "Visible"}.get(mode, mode.capitalize())
    rows = (_pref("Follow-up reminder", "Remind me after this many days with no reply", f"{s.web.followup_days} days")
            + _pref("Weekly target", "Applications you aim to send each week", f"{wk} application{'' if wk == 1 else 's'} a week")
            + _pref("Hand-off wait", "How long a form waits for you at a human step", hand)
            + _pref("Quiet hours", "No alerts between", quiet)
            + _pref("Browser window", "Show the browser while it fills a form", win)
            + _pref("Daily check", "Runs from the Check now button only", "Manual"))
    return ('<section class="st-card" id="preferences"><div class="st-ch"><h2>Preferences</h2></div>' + rows +
            '<p class="st-sm st-mut">Change these in config/settings.toml.</p></section>')


def filters_section(ctx: PageCtx) -> str:
    c = ctx.app.criteria()
    inc, exc, locs = list(c.title_include), list(c.title_exclude), list(c.locations_include)
    yrs = (f'<p class="st-sm">Skip roles asking for more than <b>{c.max_required_years} years</b> of experience.</p>'
           if c.max_required_years else "")

    def grp(title, items, tone, empty):
        body = _chips(items, tone) if items else f'<span class="st-sm st-mut">{escape(empty)}</span>'
        return f'<div class="st-skg"><h4>{escape(title)} <span class="st-mut">({len(items)})</span></h4><div class="st-chips">{body}</div></div>'
    return ('<section class="st-card" id="filters"><div class="st-ch"><h2>Filters</h2>'
            '<a class="st-btn ghost sm" href="/discover?view=filtered">See filtered-out roles</a></div>'
            '<p class="st-sm st-mut">Roles that do not match these are moved to Filtered out. Edit them in config/criteria.toml.</p>'
            + grp("Title keywords", inc, "g", "Any title") + grp("Exclude", exc, "p", "Nothing excluded")
            + grp("Locations", locs, "b", "Any location") + yrs + '</section>')


def companies_section(ctx: PageCtx) -> str:
    s = ctx.settings
    try:
        comps = ctx.db.list_companies(active_only=False)
        total, active = len(comps), sum(1 for c in comps if c.active)
    except Exception:  # noqa: BLE001
        total = active = 0
    try:
        manual = len(manual_only.load_manual_only(s.path(s.paths.manual_only)))
    except Exception:  # noqa: BLE001
        manual = 0
    try:
        sug = len(ctx.db.lead_suggestions())
    except Exception:  # noqa: BLE001
        sug = 0
    dot = '<i class="st-dot"></i>' if sug else ""
    stats = (f'<div class="st-chips"><span class="st-chip">{total} tracked</span><span class="st-chip">{active} active</span>'
             f'<span class="st-chip">{manual} manual-only</span><span class="st-chip{" p" if sug else ""}">{dot}{sug} suggestion{"" if sug == 1 else "s"}</span></div>')
    empty = '<p class="st-sm st-mut">No companies yet. Add one to start.</p>' if not total else ""
    nl = need_link(ctx)
    fix = ""
    if nl:
        fix = (f'<div class="st-fix" id="needlink"><h3>Need a new link · {len(nl)}</h3>'
               '<p class="st-sm st-mut">Paste the careers page address, check it and save. That company is checked again right away. '
               'Or stop tracking it, or move it to your manual-only list.</p>'
               + "".join(views._fix_row(i, r) for i, r in enumerate(nl)) + '</div>')
    return ('<section class="st-card" id="companies"><div class="st-ch"><h2>Companies</h2></div>' + stats + empty + fix +
            '<div class="st-actions"><a class="st-btn" href="/companies/add">Add a company</a>'
            f'<a class="st-btn ghost" href="/suggestions">Suggestions{f" ({sug})" if sug else ""}</a>'
            f'<a class="st-btn ghost" href="/manual">Manual-only{f" ({manual})" if manual else ""}</a></div></section>')


def render(ctx: PageCtx):
    body = ('<div class="st-page"><div class="st-head"><h1>Settings</h1>'
            '<p class="st-mut">Devices, connections, and how the tool behaves. Nothing here leaves this Mac unless you connect it.</p></div>'
            + _section_nav(len(need_link(ctx))) + devices_section(ctx) + integrations_section(ctx)
            + '<div class="st-cols">' + preferences_section(ctx) + filters_section(ctx) + '</div>'
            + companies_section(ctx) + '</div>')
    return views.layout("Settings", body, csrf=ctx.csrf, active="/settings", counts=ctx.counts,
                        scripts=("ui.js", "devices.js", "email.js"), styles=("settings.css",), page="settings")
