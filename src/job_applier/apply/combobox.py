"""Custom dropdowns (react-select comboboxes) driven through Playwright.

Typing into one of these does not select anything: the option has to be clicked.
So we open the menu, read the page's own options, and click the exact option the
mapper chose. A value is only counted as set after we read it back from the widget.
Nothing here ever clicks a submit control.
"""

from __future__ import annotations

import json
import logging
import re

from .fields import MAX_OPTIONS, FillPlan, FormSnapshot, clean_text

log = logging.getLogger(__name__)

_WIDGET_JS = """
(sel) => {
  const el = document.querySelector(sel);
  if (!el) return '';
  if (el.tagName === 'BUTTON') return 'wdlist';
  if (el.closest('[data-automation-id="multiselectInputContainer"]')) return 'wdmulti';
  return 'rselect';
}
"""
_MENU_OPTIONS_JS = """
(sel) => {
  const el = document.querySelector(sel);
  if (!el) return [];
  const clean = t => (t || '').replace(/\\s+/g, ' ').trim();
  if (el.tagName === 'BUTTON') {  // Workday single dropdown: the open list is the listbox that is not the "selected items" one
    const lists = Array.from(document.querySelectorAll('[role="listbox"]'))
      .filter(l => l.getAttribute('data-automation-id') !== 'selectedItemList' && l.offsetParent !== null);
    const opts = lists.flatMap(l => Array.from(l.querySelectorAll('[role="option"]')));
    return opts.map(o => clean(o.textContent)).filter(t => t && !/^select one$/i.test(t));
  }
  if (el.closest('[data-automation-id="multiselectInputContainer"]')) {  // Workday multi-select prompt
    const seen = [];
    document.querySelectorAll('[data-automation-id="activeListContainer"] [data-automation-id="menuItem"]').forEach(o => {
      const t = clean(o.textContent); if (t && !seen.includes(t)) seen.push(t); });
    return seen;
  }
  // react-select gives each option the id "react-select-<input id>-option-<n>": only this widget's own
  let opts = el.id ? document.querySelectorAll('[id^="react-select-' + el.id + '-option-"]') : [];
  if (!opts.length) {
    const box = el.closest('.select__control');
    opts = (box ? box.parentElement : document).querySelectorAll('[role="option"]');
  }
  return Array.from(opts).map(o => clean(o.textContent));
}
"""
_SHOWN_JS = """
(sel) => {
  const el = document.querySelector(sel);
  if (!el) return '';
  const clean = t => (t || '').replace(/\\s+/g, ' ').trim();
  if (el.tagName === 'BUTTON') { const t = clean(el.innerText); return /^select one$/i.test(t) ? '' : t; }
  const mc = el.closest('[data-automation-id="multiSelectContainer"]');
  if (mc) { const t = clean(mc.innerText); return /^0 items selected/i.test(t) ? '' : t; }
  const box = el.closest('.select__control');
  const v = box && box.querySelector('.select__single-value');
  return v ? clean(v.textContent) : '';
}
"""
_VALUES_JS = r"""
(specs) => {
  const out = {};
  specs.forEach(s => {
    let nodes = [];
    try { nodes = Array.from(document.querySelectorAll(s.selector)); } catch (e) {}
    if (!nodes.length) return;
    const el = nodes[0];
    let v = '';
    if (s.kind === 'combobox') {
      const clean = t => (t || '').replace(/\s+/g, ' ').trim();
      const mc = el.closest('[data-automation-id="multiSelectContainer"]');
      if (el.tagName === 'BUTTON') { const t = clean(el.innerText); v = /^select one$/i.test(t) ? '' : t; }
      else if (mc) { const t = clean(mc.innerText); v = /^0 items selected/i.test(t) ? '' : t.replace(/^\d+ items? selected,?\s*/i, ''); }
      else { const box = el.closest('.select__control'); const sv = box && box.querySelector('.select__single-value'); v = sv ? sv.textContent : ''; }
    } else if (s.kind === 'select') {
      v = el.options && el.selectedIndex >= 0 ? el.options[el.selectedIndex].text : '';
    } else if (s.kind === 'radio') {
      const hit = nodes.find(n => n.checked);
      if (hit) {
        const lab = hit.labels && hit.labels.length ? hit.labels[0].textContent : (hit.value || '');
        v = lab;
      }
    } else if (s.kind !== 'file' && s.kind !== 'checkbox') {
      v = el.value || '';
    }
    out[s.selector] = String(v).replace(/\s+/g, ' ').trim();
  });
  return out;
}
"""


def populate_options(frame, snapshot: FormSnapshot) -> None:
    """Open each combobox once, record its option list on the snapshot, close it."""
    for f in snapshot.fields:
        if f.kind != "combobox":
            continue
        try:
            f.searchable = frame.evaluate(_WIDGET_JS, f.selector) == "wdmulti"
            frame.locator(f.selector).click(timeout=4000)
            frame.wait_for_timeout(400)
            opts = frame.evaluate(_MENU_OPTIONS_JS, f.selector)
            f.options = [clean_text(o) for o in opts if clean_text(o)][:MAX_OPTIONS]
            if not f.options:  # could not read the list: at least know the value it already holds
                shown = clean_text(frame.evaluate(_SHOWN_JS, f.selector))
                if shown:
                    f.options = [shown]
        except Exception as e:
            log.debug("combobox %s: could not read options: %s", f.selector, e)
        finally:
            _close_menus(frame)


def _open(frame, selector: str, kind: str) -> None:
    loc = frame.locator(selector)
    loc.click(timeout=4000)
    if kind == "rselect":
        loc.fill("")
    frame.wait_for_timeout(300)


def _option_locators(frame, selector: str, kind: str):
    if kind == "wdlist":
        return frame.locator('[role="listbox"]:not([data-automation-id="selectedItemList"]) [role="option"]')
    if kind == "wdmulti":
        return frame.locator('[data-automation-id="activeListContainer"] [data-automation-id="menuItem"]')
    own = frame.locator(f'[id^="react-select-{selector.lstrip("#")}-option-"]') if selector.startswith("#") else None
    return own if own is not None and own.count() else frame.locator('[role="option"]')


_TYPEAHEAD_RESULTS = '[data-automation-id="promptOption"]:not([data-automation-id="selectedItem"] *)'


def _queries(value: str) -> list[str]:
    """The full phrase first, then shorter tails of it: 'Computer Software Engineering' -> 'Software Engineering'."""
    words = value.split()
    out: list[str] = []
    for q in (value, " ".join(words[1:]), " ".join(words[-2:]), words[-1] if words else ""):
        if q and q not in out:
            out.append(q)
    return out[:4]


def _held(frame, selector: str) -> str:
    """What the widget currently holds: no "N items selected," prefix, newlines flattened, pill text de-doubled."""
    raw = frame.evaluate(_SHOWN_JS, selector)
    return _collapse_repeat(" ".join(re.sub(r"^\d+ items? selected,?\s*", "", raw).split()))


def _related(text: str, want: str) -> bool:
    t = " ".join(text.split()).casefold()
    return bool(t) and (t in want or want in t)


def _typeahead(frame, selector: str, value: str) -> bool:
    """Search for the value (then for shorter tails of it); take a result that clearly relates to it."""
    want = " ".join(value.split()).casefold()
    page = frame.page
    for n, query in enumerate(_queries(value)):
        if n:
            _close_menus(frame)  # the previous attempt's list would otherwise stay open and swallow the keys
        frame.locator(selector).focus()  # a click can land on an already-selected pill instead of the box
        page.keyboard.press("Control+A")
        page.keyboard.press("Backspace")
        page.keyboard.type(query[:60], delay=30)
        frame.wait_for_timeout(400)
        page.keyboard.press("Enter")
        for _ in range(8):  # results arrive from the server
            held = _held(frame, selector)
            if held != "Expanded" and (_matches(held, value) or _related(held, want)):
                return True  # Enter alone picked a single result
            if frame.locator(_TYPEAHEAD_RESULTS).count():
                break
            frame.wait_for_timeout(500)
        results = frame.locator(_TYPEAHEAD_RESULTS)
        texts = [" ".join((results.nth(i).inner_text() or "").split()) for i in range(min(results.count(), 40))]
        log.debug("typeahead %r query %r: shown=%r results=%s", selector, query, frame.evaluate(_SHOWN_JS, selector), texts[:6])
        near = [(len(t), i) for i, t in enumerate(texts) if _related(t, want)]
        if near:
            results.nth(min(near)[1]).click(timeout=3000)
            frame.wait_for_timeout(400)
            return True
        _close_menus(frame)  # while the list is open the container only says "Expanded": read the settled state
        if _related(_held(frame, selector), want):
            return True
    return False


def _close_menus(frame) -> None:
    """Escape does not close Workday's prompt; click somewhere inert so it cannot block the next field."""
    try:
        frame.page.keyboard.press("Escape")
        h = frame.locator("h2, h1").first
        if h.count():
            h.click(timeout=1500, position={"x": 2, "y": 2})
    except Exception:
        pass


def _matches(shown: str, want: str) -> bool:
    shown = " ".join(shown.split()).casefold()
    want = " ".join(want.split()).casefold()
    # some widgets show only part of the option ("+1" for "Canada +1") or wrap it ("1 item selected, Canada (+1)")
    return bool(shown) and (shown == want or want.replace(" ", "").endswith(shown.replace(" ", ""))
                            or want in shown)


def choose(frame, selector: str, value: str, why: list[str] | None = None) -> bool:
    """Select the option whose text equals ``value``. True only if the widget shows it afterwards."""
    want = " ".join(value.split()).casefold()
    try:
        kind = frame.evaluate(_WIDGET_JS, selector) or "rselect"
        if kind == "wdmulti":
            held = _held(frame, selector)
            if _matches(held, value) or _related(held, want):
                return True  # already set (a default such as the phone country code)
        _open(frame, selector, kind)
        if kind == "rselect":
            frame.locator(selector).type(value[:60], delay=15)
            frame.wait_for_timeout(250)
        if kind == "wdmulti" and not _option_locators(frame, selector, kind).count():
            ok = _typeahead(frame, selector, value)  # School, Field of Study, Skills: search as you type
            _close_menus(frame)
            return ok
        for _level in range(3 if kind == "wdmulti" else 1):  # Workday prompts nest: category, then leaf
            opts = _option_locators(frame, selector, kind)
            hit = None
            for i in range(opts.count()):
                text = " ".join((opts.nth(i).inner_text() or "").split())
                if text.casefold() == want:
                    hit = opts.nth(i)
                    break
            if hit is None:
                if _level == 0 and kind == "wdmulti":  # not in the rendered part of the list: search for it
                    ok = _typeahead(frame, selector, value)
                    _close_menus(frame)
                    if not ok and why is not None:
                        why.append("search found no result close to it")
                    return ok
                if why is not None:
                    why.append("option not in the list")
                break
            hit.click(timeout=3000)
            frame.wait_for_timeout(400)
            if _matches(frame.evaluate(_SHOWN_JS, selector), value):
                _close_menus(frame)
                return True
        _close_menus(frame)
        return False
    except Exception as e:
        log.debug("combobox %s: choose failed: %s", selector, e)
        if why is not None:
            why.append(f"{type(e).__name__}: {str(e).splitlines()[0][:100]}")
    try:
        frame.page.keyboard.press("Escape")
    except Exception:
        pass
    return False


def fill_comboboxes(frame, plan: FillPlan) -> tuple[list[str], list[str]]:
    """Returns (labels set, labels that could not be set). Failed ones become manual."""
    done: list[str] = []
    failed: list[str] = []
    for fill in list(plan.fills):
        if fill.kind != "combobox":
            continue
        why: list[str] = []
        if choose(frame, fill.selector, fill.value, why):
            done.append(fill.label)
            _outline(frame, fill.selector, fill.needs_review)
        else:
            failed.append(fill.label + (f" [{why[0]}]" if why else ""))
            plan.fills.remove(fill)
            fill.source, fill.note = "manual", f"could not select {fill.value!r} in the dropdown; choose it yourself"
            plan.manual.append(fill)
    return done, failed


def _outline(frame, selector: str, review: bool) -> None:
    color = "#f28c00" if review else "#2e9e44"
    try:
        frame.evaluate(
            "([s,c]) => { const e=document.querySelector(s); const b=e&&(e.closest('.select__control')||e);"
            " if(b){ b.style.outline='3px solid '+c; b.style.outlineOffset='2px'; } }", [selector, color])
    except Exception:
        pass


def read_values(frame, snapshot: FormSnapshot) -> dict[str, str]:
    """Current value of every non-file, non-checkbox field, keyed by selector."""
    specs = [{"selector": f.selector, "kind": f.kind} for f in snapshot.fields if f.kind not in ("file", "checkbox")]
    try:
        raw = frame.evaluate(_VALUES_JS, specs)
    except Exception:
        return {}
    return {k: _collapse_repeat(clean_text(v, 2000)) for k, v in raw.items()} if isinstance(raw, dict) else {}


def _collapse_repeat(text: str) -> str:
    """Workday shows a chosen item twice in one string ("Canada (+1) Canada (+1)"): keep one copy."""
    words = text.split()
    n = len(words)
    if n >= 2 and n % 2 == 0 and words[: n // 2] == words[n // 2:]:
        return " ".join(words[: n // 2])
    return text


def dumps(values: dict[str, str]) -> str:  # for debugging
    return json.dumps(values, indent=2, ensure_ascii=False)
