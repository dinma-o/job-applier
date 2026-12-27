"""The hand-off page's questions as real controls (A116). Every value is escaped; no inline scripts (static/answers.js
reads the data attributes). A consent or legal item is never pre-selected: the owner answers it."""

from __future__ import annotations

from html import escape


def _remember(fid: str, f: dict) -> str:
    on = " checked" if f.get("remember") else ""
    return (f'<label class="rem small"><input type="checkbox" data-rem="{escape(fid)}"{on}> '
            'Remember this answer for future forms</label>')


def _control(f: dict) -> str:
    fid = escape(f["id"])
    kind, opts = f["kind"], f.get("options") or []
    if kind == "select":
        o = "".join(f'<option value="{escape(x)}">{escape(x)}</option>' for x in opts)
        return (f'<select data-q="{fid}" aria-label="{escape(f["label"])}"><option value="">Choose one</option>{o}</select>')
    if kind == "radio":
        return "".join(f'<label class="opt"><input type="radio" name="{fid}" data-q="{fid}" value="{escape(x)}"> {escape(x)}</label>' for x in opts)
    if kind == "checkbox":
        return f'<label class="opt"><input type="checkbox" data-q="{fid}"> Yes, tick it</label>'
    if kind == "textarea":
        return f'<textarea data-q="{fid}" rows="3" maxlength="1000" aria-label="{escape(f["label"])}"></textarea>'
    hint = '<span class="mut small"> Type it as the site lists it; the site\'s list is searched.</span>' if f.get("searchable") else ""
    return f'<input type="text" data-q="{fid}" maxlength="1000" autocomplete="off" aria-label="{escape(f["label"])}">{hint}'


def steps_block(progress: dict) -> str:
    """Steps done and the current step, from the step log. Empty when nothing was logged."""
    if not progress:
        return ""
    items = "".join(f'<li class="st-{escape(s["state"])}">{escape(s["name"])}</li>' for s in progress["steps"])
    return (f'<div class="wprog"><p class="small"><b>{escape(progress["line"])}</b></p>'
            f'<ol class="wsteps" aria-label="Application steps">{items}</ol></div>')


def answers_block(ref: str, company: str, fields: list[dict]) -> str:
    """"BDO needs 3 answers: ...", then one control per question and one Send button."""
    n = len(fields)
    names = ", ".join(f["label"] for f in fields)
    head = (f'<h2 class="ansh">{escape(company)} needs {n} answer{"" if n == 1 else "s"}</h2>'
            f'<p class="mut ansq">{escape(names)}</p>')
    rows = []
    for f in fields:
        note = ('<p class="small warn">You answer this yourself. Nothing is pre-selected.</p>' if f.get("consent") else "")
        rows.append(f'<fieldset class="q" data-id="{escape(f["id"])}" data-kind="{escape(f["kind"])}"><legend>{escape(f["label"])}</legend>'
                    f'{note}<div class="qc">{_control(f)}</div>{_remember(f["id"], f)}</fieldset>')
    return (f'<form class="answers" id="answers" data-ref="{escape(ref)}" novalidate>{head}{"".join(rows)}'
            '<p class="btnrow"><button type="submit" class="primary" id="sendanswers">Send answers</button></p>'
            '<p id="ansmsg" role="status"></p></form>')
