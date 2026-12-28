"""Settings /settings (UI reorg, A-IA): Devices (the old /devices), Integrations, Preferences, Filters, Companies."""

from __future__ import annotations

from html import escape

from ..mailtrack import apply as mail_apply
from . import views
from .pagectx import PageCtx


def email_section(ctx: PageCtx) -> str:
    try:
        st = mail_apply.email_status(ctx.settings, ctx.db)
    except Exception:  # noqa: BLE001
        return ""
    if not st["configured"]:
        steps = "".join(f"<li>{escape(x)}</li>" for x in st["steps"])
        return ('<section id="email"><h2>Email</h2><p class="mut">Not connected. Connect it to see which applications '
                f'were confirmed and to catch interview and test invites.</p><ol>{steps}</ol></section>')
    last = (f'Last sync {escape(st["last_sync_age"])}: {escape(st["status"])}' if st["last_sync"] else "Not synced yet")
    err = f'<p class="mut small">{escape(st["error"])}</p>' if st["error"] else ""
    hb = f' Tracker heartbeat {escape(st["heartbeat_age"])}.' if st["heartbeat_age"] else ""
    return ('<section id="email"><h2>Email</h2>'
            f'<p class="mut">{last}. {st["items"]} messages seen, {st["unmatched"]} unmatched.{hb}</p>{err}'
            '<p><button type="button" class="ghost js-mail-sync">Sync now</button> '
            '<span class="mut small" id="mailmsg" role="status"></span></p></section>')


def render(ctx: PageCtx):
    devs = ctx.app.devices.list()
    cur = ctx.dev.id
    li = "".join(f'<li class="card"><div class="qb"><b>{escape(d.label or "Device")}</b>'
                 f'<span class="mut small">Paired {views._when(d.created_at)} · last seen {views._when(d.last_seen)}'
                 f'{" · this device" if d.id == cur else ""}</span></div></li>' for d in devs)
    pair = ('<p><a class="btn primary" href="/pair/new">Pair a phone</a></p>' if ctx.local else
            '<p class="mut small">To pair another phone, open the app on the Mac and choose Pair a phone here.</p>')
    body = ('<h1 class="ph">Settings</h1>'
            '<section id="devices"><h2>Devices</h2><p class="mut">Phones and computers paired with this app.</p>'
            f'<ul class="cards">{li}</ul>{pair}'
            '<p><button type="button" class="ghost" id="signoutall">Sign out all devices</button></p>'
            '<p class="mut small">Every device, including this one, has to pair again with a new code from the Mac.</p>'
            '<p id="msg" role="status" class="mut"></p></section>'
            '<section id="companies"><h2>Companies</h2><p class="btnrow"><a class="btn ghostlink" href="/companies/add">Add a company</a>'
            '<a class="btn ghostlink" href="/suggestions">Suggestions</a><a class="btn ghostlink" href="/manual">Manual-only</a></p></section>'
            + email_section(ctx))
    return views.layout("Settings", body, csrf=ctx.csrf, active="/settings", counts=ctx.counts, scripts=("ui.js", "devices.js", "email.js"), page="settings")
