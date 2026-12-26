"""Add a company (name + careers link, tested before it is saved) and the Suggestions list.

Nothing is fetched or saved by rendering these pages. The test and the save go through checks.preview_company and
checks.add_company, which hold the URL checks and the private-address guard."""

from __future__ import annotations

from html import escape

from .. import checks, dashboard
from . import views

NAME_ATTR = f'maxlength="{checks.ADD_NAME_MAX}"'


def add_page(name: str = "", url: str = "", *, csrf: str, counts: dict | None = None) -> str:
    name = " ".join(str(name or "").split())[: checks.ADD_NAME_MAX]
    url = (str(url or "").strip())[:500]
    body = (
        '<h1 class="ph">Add a company</h1>'
        '<p class="mut">Type its name and paste the page where it lists jobs. The app tests the link first and only then saves it.</p>'
        '<form id="addform" class="addform" autocomplete="off">'
        f'<label for="aname">Company name</label><input id="aname" name="name" {NAME_ATTR} required value="{escape(name)}">'
        '<label for="aurl">Careers page link</label>'
        f'<input id="aurl" name="url" type="url" inputmode="url" autocapitalize="off" autocorrect="off" spellcheck="false" '
        f'placeholder="https://..." required value="{escape(url)}">'
        '<p class="btnrow"><button type="submit" class="primary" id="atest">Check link</button></p></form>'
        '<div id="aresult" class="aresult" role="status" aria-live="polite"></div>'
        '<p class="btnrow" id="asave-row" hidden><button type="button" class="primary" id="asave">Save company</button>'
        '<button type="button" class="ghost" id="aedit">Change the link</button></p>'
        '<p class="mut small">Nothing is saved until you tap Save. A saved company is checked right away.</p>')
    return views.layout("Add a company", body, csrf=csrf, active="/companies/add", counts=counts, scripts=("ui.js", "add.js"))


def suggestions_page(items: list[dict], *, csrf: str, counts: dict | None = None) -> str:
    rows = []
    for it in items:
        key = escape(it["name_key"])
        url = dashboard.safe_url(it.get("apply_url") or "")
        add = "/companies/add?name=" + _q(it["name"]) + ("&url=" + _q(url) if url else "")
        sample = "; ".join(escape(str(x)[:80]) for x in (it.get("sample") or [])[:2] if isinstance(x, str))
        why = escape(it.get("reason") or "") or (f"{int(it.get('role_count') or 0)} roles" if it.get("role_count") else "")
        rows.append(
            f'<li class="sg-row" data-key="{key}"><label class="sg-pick"><input type="checkbox" data-pick '
            f'aria-label="Select {escape(it["name"])}"></label><div class="sg-main"><b>{escape(it["name"])}</b>'
            f'<span class="sub">{why}{(" · e.g. " + sample) if sample else ""}</span></div>'
            f'<div class="sg-act"><a class="btn primary" href="{escape(add)}">Add</a>'
            '<button type="button" class="ghost" data-dismiss>Dismiss</button><span class="sg-msg" role="status"></span></div></li>')
    n = len(rows)
    tools = (f'<div class="sg-tools" id="sgtools"><button type="button" class="ghost" data-act="all">Select all</button>'
             '<button type="button" class="ghost" data-act="none">Select none</button>'
             f'<button type="button" class="primary" data-act="addall">Add all ({n})</button></div>'
             '<p class="sg-live" id="sglive" role="status" aria-live="polite" hidden></p>'
             '<div class="aresult good" id="sgsum" hidden></div>') if rows else ""
    bar = ('<div class="sg-bar" id="sgbar" hidden><span class="sg-barlive" id="sgbarlive"></span>'
           '<button type="button" class="primary" data-act="addsel">Add selected (0)</button>'
           f'<button type="button" class="ghost" data-act="addall">Add all ({n})</button>'
           '<button type="button" class="ghost" data-act="none">Select none</button></div>') if rows else ""
    body = ('<h1 class="ph">Suggested companies</h1>'
            '<p class="mut">Found in public lists of Canadian new-grad jobs. Nothing is added until you tap Add and the link tests well. '
            'Tick several to test and add them together; each link is tested first and only the ones that work are saved.</p>'
            + tools
            + (f'<ul class="sg-list" id="sg">{"".join(rows)}</ul>' if rows else
               '<p class="mut empty">No suggestions right now. They show up here after the importer runs.</p>') + bar)
    return views.layout("Suggested companies", body, csrf=csrf, active="/suggestions", counts=counts, scripts=("ui.js", "suggestions.js"))


def _q(text: str) -> str:
    from urllib.parse import quote

    return quote(str(text)[:500], safe="")
