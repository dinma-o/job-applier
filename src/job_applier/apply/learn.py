"""Learn from what you entered: diff the form's final values against the fill plan.

Called with the values read from the browser just before you submit. Anything you
filled in (a blank the tool could not answer) or changed (the tool was wrong) is
saved to the answer bank as category "learned", so the next form with the same
question is filled with your answer. Short answers and dropdown choices are used
immediately; long free-text answers are saved unapproved because they are usually
specific to one company and need your OK before reuse.
"""

from __future__ import annotations

import re

from ..config import Settings
from .answer_bank import LEARNED, BankEntry, load_bank, normalize, save_learned
from .fields import FillPlan, FormSnapshot, clean_text

_SHORT = 160
_CHOICE = ("combobox", "select", "radio")


def _same(planned: str, final: str) -> bool:
    a, b = normalize(planned).replace(" ", ""), normalize(final).replace(" ", "")
    return bool(a) and (a == b or a.endswith(b) or b.endswith(a) or b.startswith(a) or a.startswith(b))  # "Canada +1" vs a widget showing "+1"


_JUNK_LABEL = re.compile(r"(\brequired|\bselect one)\s*$|^current value|^\d+\s|^(select one|month|day|year|mm|dd|yyyy|hh|ss)$", re.I)


def diff_answers(plan: FillPlan, snapshot: FormSnapshot, values: dict[str, str], *, job_id: str,
                 company_name: str = "") -> list[BankEntry]:
    fills = {f.selector: f for f in plan.fills}
    co = normalize(company_name)
    out: list[BankEntry] = []
    seen: set[str] = set()
    for f in snapshot.fields:
        if f.kind in ("file", "checkbox") or not f.label or _JUNK_LABEL.search(f.label.strip()):
            continue  # a placeholder or a date part is not a question: never learn under it
        final = " ".join(values.get(f.selector, "").split())
        if not final or normalize(final) in ("select", "select ..."):
            continue
        planned = fills.get(f.selector)
        if planned is not None and _same(planned.value, final):
            continue  # the tool's answer stood; nothing new to learn
        key = normalize(f.label)
        if not key or key in seen:
            continue
        seen.add(key)
        short = len(final) <= _SHORT
        company_specific = bool(co) and co in key
        out.append(BankEntry(
            question_pattern=clean_text(f.label, 200), answer=final, category=LEARNED,
            approved=(f.kind in _CHOICE or short) and not company_specific,
            source_job=job_id,
            # dropdown/radio answers depend on one site's option list ("Month 6", "Pursuing Bachelor's degree"),
            # so they are reused only for the company they were learned at; typed answers stay usable everywhere
            scope=co if f.kind in _CHOICE else "",
        ))
    return out


def learn(settings: Settings, plan: FillPlan, snapshot: FormSnapshot, values: dict[str, str], *,
          job_id: str, company_name: str = "") -> list[BankEntry]:
    entries = diff_answers(plan, snapshot, values, job_id=job_id, company_name=company_name)
    save_learned(settings.path(settings.paths.answer_bank), entries)
    return entries


def bank_size(settings: Settings) -> int:
    return len(load_bank(settings.path(settings.paths.answer_bank)))
