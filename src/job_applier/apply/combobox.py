"""Custom dropdowns (react-select comboboxes) driven through Playwright.

Typing into one of these does not select anything: the option has to be clicked.
So we open the menu, read the page's own options, and click the exact option the
mapper chose. A value is only counted as set after we read it back from the widget.
Nothing here ever clicks a submit control.
"""

from __future__ import annotations

import difflib
import json
import logging
import re
import unicodedata
from dataclasses import dataclass, field

from .fields import MAX_OPTIONS, SKILL_SEP, FillPlan, FormSnapshot, clean_text

log = logging.getLogger(__name__)

_WIDGET_JS = """
(sel) => {
  const el = document.querySelector(sel);
  if (!el) return '';
  if (el.tagName === 'BUTTON') return 'wdlist';
  if (el.closest('[data-automation-id="multiselectInputContainer"]')) return 'wdmulti';
  if (!/^(INPUT|TEXTAREA)$/.test(el.tagName) && !el.closest('.select__control')) return 'aria';  // a div/custom element: click, never fill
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
  if (!box && !/^(INPUT|TEXTAREA)$/.test(el.tagName)) return clean(el.innerText || el.getAttribute('aria-valuetext') || '');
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
      else {
        const box = el.closest('.select__control'); const sv = box && box.querySelector('.select__single-value');
        v = sv ? sv.textContent : (!box && !/^(INPUT|TEXTAREA)$/.test(el.tagName) ? (el.innerText || '') : '');
      }
    } else if (s.kind === 'select') {
      v = el.options && el.selectedIndex >= 0 ? el.options[el.selectedIndex].text : '';
    } else if (s.kind === 'radio') {
      const pressed = n => n.checked || n.getAttribute('aria-pressed') === 'true' || n.getAttribute('aria-checked') === 'true' ||
        n.getAttribute('aria-selected') === 'true' || /(^|[\s_-])(selected|active|checked|pressed)([\s_-]|$)/i.test(typeof n.className === 'string' ? n.className : '');
      const hit = nodes.find(pressed);
      if (hit) {
        const lab = hit.tagName !== 'INPUT' ? hit.textContent : (hit.labels && hit.labels.length ? hit.labels[0].textContent : (hit.value || ''));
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


# ============================================================== option matching (pure, offline-testable)
#
# The rule: select only when the option is the same thing after a conservative normalisation, or the one
# and only option that is. Two candidates, or low confidence, means "leave it for the human".

_STOP = {"of", "the", "at", "in", "and", "for"}
_PHRASES = [  # applied to the case/accent/punctuation-folded text, longest phrases first
    (r"bachelors? of applied science|b a sc|basc", "basc"),
    (r"bachelors? of science|b sc|bsc|bs", "bsc"),
    (r"bachelors? of engineering|b eng|beng|bachelors? of applied engineering", "beng"),
    (r"bachelors? of arts|ba|b a", "ba"),
    (r"bachelors? of commerce|bcomm|b com|bcom", "bcomm"),
    (r"masters? of science|m sc|msc|ms", "msc"),
    (r"masters? of engineering|m eng|meng", "meng"),
    (r"masters? of arts|ma|m a", "ma"),
    (r"masters? of business administration|mba", "mba"),
    (r"doctor of philosophy|ph d|phd", "phd"),
    (r"computing science|comp sci", "computer science"),
]
_PHRASE_RX = [(re.compile(r"\b(?:" + p + r")\b"), r) for p, r in _PHRASES]
_LEVEL = {"bsc": "bachelors", "basc": "bachelors", "beng": "bachelors", "ba": "bachelors", "bcomm": "bachelors",
          "msc": "masters", "meng": "masters", "ma": "masters", "mba": "masters", "phd": "doctorate"}
_PROV = {"ab": "alberta", "bc": "british columbia", "mb": "manitoba", "nb": "new brunswick",
         "nl": "newfoundland and labrador", "ns": "nova scotia", "nt": "northwest territories",
         "nu": "nunavut", "on": "ontario", "pe": "prince edward island", "qc": "quebec", "pq": "quebec",
         "sk": "saskatchewan", "yt": "yukon"}
_PROV_NAMES = set(_PROV.values())
_COUNTRIES = {"canada", "ca", "can", "usa", "us", "united states", "united states of america"}
_GENERIC_LEVEL = {"bachelors": "bachelors degree", "masters": "masters degree", "doctorate": "doctorate degree"}


def _fold(text: str) -> str:
    t = unicodedata.normalize("NFKD", text or "").encode("ascii", "ignore").decode().casefold()
    t = t.replace("&", " and ")
    t = re.sub(r"(?<=\w)['’]s\b", "s", t)  # bachelor's -> bachelors
    t = t.replace(".", "")                       # b.sc. -> bsc, ph.d. -> phd
    return " ".join(re.sub(r"[^a-z0-9]+", " ", t).split())


def _canon_text(folded: str) -> str:
    for rx, rep in _PHRASE_RX:
        folded = rx.sub(rep, folded)
    return " ".join(sorted(w for w in folded.split() if w not in _STOP))


def _variants(text: str, inner: bool = True) -> set[str]:
    """Canonical forms of a text: whole, without parentheses ('Doctor of Philosophy (Ph.D.)'), parenthetical alone."""
    out = {_canon_text(_fold(text))}
    outside = re.sub(r"\([^)]*\)", " ", text)
    if outside != text:
        out.add(_canon_text(_fold(outside)))
        if inner:  # only for page options: a value's '(Co-op)' must never stand for the whole thing
            for part in re.findall(r"\(([^)]*)\)", text):
                out.add(_canon_text(_fold(part)))
    out.discard("")
    return out


def _loc_parts(text: str) -> tuple[str, str] | None:
    """('toronto', 'ontario') for 'Toronto, ON, Canada' / 'Toronto, Ontario'; region '' if absent.
    None when the text has a comma part that is neither a province nor a country (so not a Canadian place)."""
    segs = [_fold(x) for x in re.split(r"[,/]", text) if _fold(x)]
    if not segs:
        return None
    city, region = segs[0], ""
    for seg in segs[1:]:
        if seg in _PROV:
            region = _PROV[seg]
        elif seg in _PROV_NAMES:
            region = seg
        elif seg in _COUNTRIES:
            continue
        else:
            return None
    return _canon_text(city), region


@dataclass
class Match:
    status: str                       # "match" | "ambiguous" | "none"
    option: str = ""
    candidates: list[str] = field(default_factory=list)  # at most 3
    reason: str = ""

    def note(self) -> str:
        if self.status == "ambiguous":
            return "several options fit: " + " | ".join(self.candidates)
        near = f"; closest: {' | '.join(self.candidates)}" if self.candidates else ""
        return "option not in the list" + near


def _closest(value: str, options: list[str]) -> list[str]:
    want = _fold(value)
    scored = sorted(((difflib.SequenceMatcher(None, want, _fold(o)).ratio(), o) for o in options), reverse=True)
    return [o for r, o in scored if r >= 0.5][:3]


def _unique(options: list[str]) -> list[str]:
    seen: list[str] = []
    for o in options:
        if o not in seen:
            seen.append(o)
    return seen


def _verdict(hits: list[str], reason: str, value: str, options: list[str]) -> Match | None:
    hits = _unique(hits)
    if not hits:
        return None
    if len(hits) == 1:
        return Match("match", hits[0], reason=reason)
    return Match("ambiguous", candidates=hits[:3], reason=reason)


_DIAL = re.compile(r"\(\s*\+\d[\d\s-]*\)|(?<!\w)\+\d[\d-]*(?!\w)")


def _strip_dial(text: str) -> str:
    """'Canada +1' / 'Canada (+1)' / '+1 (Canada)' / '+44-20 United Kingdom' -> the country name only."""
    t = " ".join(_DIAL.sub(" ", text or "").split())
    m = re.fullmatch(r"\(([^()]*)\)", t)
    return (m.group(1) if m else t).strip(" -,")


def match_option(value: str, options: list[str]) -> Match:
    """Which of ``options`` is ``value``? Exact after normalisation, or the single high-confidence option."""
    options = [o for o in (" ".join(x.split()) for x in options) if o]
    value = " ".join((value or "").split())
    if not value or not options:
        return Match("none")
    # 1. same text modulo case
    m = _verdict([o for o in options if o.casefold() == value.casefold()], "exact", value, options)
    if m:
        return m
    # 1b. country-code lists: 'Canada' is 'Canada +1'; a longer name ('... Minor Outlying Islands +1') is not
    sv = _strip_dial(value)
    if sv and any(_strip_dial(o) != o for o in options):
        m = _verdict([o for o in options if _strip_dial(o).casefold() == sv.casefold()], "dial-code", value, options)
        if m:
            return m
    # 2. same words after case/accent/punctuation, degree and school-name normalisation
    want = _variants(value, inner=False)
    m = _verdict([o for o in options if _variants(o) & want], "normalised", value, options)
    if m:
        return m
    # 3. Canadian city forms: 'Toronto, ON' == 'Toronto, Ontario, Canada'; a bare city meets 'City, Province'
    vloc = _loc_parts(value)
    if vloc:
        hits, same_city = [], []
        for o in options:
            oloc = _loc_parts(o)
            if oloc is None:
                if _canon_text(_fold(o.split(",")[0])) == vloc[0]:
                    same_city.append(o)  # 'London, UK': same city name, not a province we can compare
                continue
            if oloc[0] == vloc[0]:
                same_city.append(o)
                if not vloc[1] or not oloc[1] or vloc[1] == oloc[1]:
                    hits.append(o)
        regions = {_loc_parts(o)[1] for o in hits}
        if hits and not vloc[1] and (len(regions - {""}) > 1 or len(same_city) > len(hits)):
            return Match("ambiguous", candidates=_unique(same_city)[:3], reason="city in several places")
        if len(hits) > 1 and len(regions - {""}) <= 1:  # 'Toronto, Ontario' and 'Toronto, Ontario, Canada': one place
            best = max(hits, key=lambda o: difflib.SequenceMatcher(None, _fold(value), _fold(o)).ratio())
            return Match("match", best, reason="location")
        m = _verdict(hits, "location", value, options)
        if m:
            return m
    # 4. generic level: 'Bachelor of Science' with only "Bachelor's Degree" offered. The same level, not a guess.
    levels = [w for w in _canon_text(_fold(value)).split() if w in _LEVEL]
    if len(levels) == 1 and _only_degree_words(value):
        generic = _canon_text(_GENERIC_LEVEL[_LEVEL[levels[0]]])
        m = _verdict([o for o in options if generic in _variants(o, inner=True)], "generic-level", value, options)
        if m:
            return m
    return Match("none", candidates=_closest(value, options), reason="no match")


def _only_degree_words(value: str) -> bool:
    """True when the value names a degree only ('Bachelor of Science'), not a discipline ('BSc Computer Science')."""
    left = [w for w in _canon_text(_fold(value)).split() if w not in _LEVEL and w not in ("science", "engineering", "arts")]
    return not left


def search_queries(value: str) -> list[str]:
    """What to type into a remote-search box, most specific first. The full 'Toronto, ON, Canada' finds
    nothing in a server index of 'Toronto, Ontario, Canada', so also try the city, and a school's key words."""
    value = " ".join(value.split())
    if "," in value:  # a place: the full text, then the city alone
        return _dedupe([value, value.split(",")[0].strip()])
    out = [value]
    words = [w for w in value.split() if _fold(w) not in _STOP | {"university", "college", "institute", "school"}]
    if words and " ".join(words) != value:
        out.append(" ".join(words))
    lvl = [w for w in _canon_text(_fold(value)).split() if w in _LEVEL]
    if len(lvl) == 1:  # degrees are spelled 'BSc', 'B.Sc.', 'Bachelor of Science', "Bachelor's Degree": search the level
        out.append({"bachelors": "Bachelor", "masters": "Master", "doctorate": "Doctor"}[_LEVEL[lvl[0]]])
    elif len(words) > 1:
        out.append(words[-1] if len(words[-1]) > 3 else words[0])
    return _dedupe(out)[:4]


def _dedupe(items: list[str]) -> list[str]:
    uniq: list[str] = []
    for q in items:
        if q and q.casefold() not in [u.casefold() for u in uniq]:
            uniq.append(q)
    return uniq


_SEARCH_LABEL = re.compile(r"\b(school|university|college|institution|discipline|field of study|major|area of study|city|town)\b", re.I)


_EMPTY_LIST_RE = re.compile(r"^\s*no (items?|results?|matches|options?|data)\b", re.I)


def populate_options(frame, snapshot: FormSnapshot) -> None:
    """Open each combobox once, record its option list on the snapshot, close it."""
    for f in snapshot.fields:
        if f.kind != "combobox":
            continue
        try:
            widget = frame.evaluate(_WIDGET_JS, f.selector)
            f.searchable = widget == "wdmulti"
            frame.locator(f.selector).click(timeout=4000)
            frame.wait_for_timeout(400)
            opts = frame.evaluate(_MENU_OPTIONS_JS, f.selector)
            f.options = [clean_text(o) for o in opts if clean_text(o) and not _EMPTY_LIST_RE.match(clean_text(o))][:MAX_OPTIONS]
            if widget in ("rselect", "aria") and (len(f.options) >= 30 or _SEARCH_LABEL.search(f.label)):
                # School / Discipline / City boxes search a server index: what is rendered before typing is only a
                # page of it, so "no match in this list" proves nothing. The mapper types the value and choose() picks.
                f.searchable = True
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
        try:
            loc.fill("")
        except Exception:  # not an <input> after all (a custom element): type through the keyboard instead
            _clear_typed(frame)
    frame.wait_for_timeout(300)


def _clear_typed(frame) -> None:
    try:
        frame.page.keyboard.press("Control+A")
        frame.page.keyboard.press("Backspace")
    except Exception:
        pass


def _type_query(frame, selector: str, query: str) -> None:
    """Type a search term into an open dropdown: into its own input when it is one, else through the keyboard."""
    loc = frame.locator(selector)
    try:
        loc.fill("")
        loc.type(query[:60], delay=15)
    except Exception:
        _clear_typed(frame)
        frame.page.keyboard.type(query[:60], delay=15)


def _explain(e: Exception) -> str:
    """A person-readable reason for an automation error (never a raw Playwright message)."""
    msg = str(e)
    first = msg.splitlines()[0] if msg else ""
    if "not an <input>" in first or "not fillable" in first:
        return "this dropdown cannot be typed into; choose it yourself"
    if "Timeout" in first or type(e).__name__ == "TimeoutError":
        return "the dropdown did not respond in time; choose it yourself"
    first = re.sub(r"^(Locator|Frame|Page|ElementHandle)\.\w+:\s*", "", first)
    return (first[:100] or type(e).__name__)


def _option_locators(frame, selector: str, kind: str):
    if kind == "aria":
        return frame.locator('[role="option"]:visible')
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
        exact = [i for i, t in enumerate(texts) if t.casefold() == want]  # the school itself beats its campuses
        near = [(len(t), i) for i, t in enumerate(texts) if _related(t, want)]
        if exact:
            near = [(0, exact[0])]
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


_LOADING_JS = """
(sel) => {
  const el = document.querySelector(sel);
  const root = (el && el.closest('.select__control') && el.closest('.select__control').parentElement) || document;
  return !!root.querySelector('.select__loading-message, .select__loading-indicator, [aria-busy="true"]')
    || /^\\s*loading/i.test((root.querySelector('.select__menu-notice--loading') || {}).textContent || '');
}
"""


def _settled_options(frame, selector: str, kind: str, wait_ms: int = 3000) -> list[str]:
    """Options of the open menu, waiting (bounded) for a remote search: loading indicator gone and the
    list unchanged across two reads. An empty list after the wait means the search found nothing."""
    last: list[str] | None = None
    waited = 0
    while True:
        loc = _option_locators(frame, selector, kind)
        try:
            cur = [" ".join((loc.nth(i).inner_text() or "").split()) for i in range(min(loc.count(), 200))]
        except Exception:
            cur = []
        try:
            busy = bool(frame.evaluate(_LOADING_JS, selector))
        except Exception:
            busy = False
        if not busy and cur == last and (cur or waited >= 1200):
            return cur
        if waited >= wait_ms:
            return cur
        last = cur
        frame.wait_for_timeout(250)
        waited += 250


def _click_option(frame, selector: str, kind: str, text: str) -> bool:
    opts = _option_locators(frame, selector, kind)
    for i in range(opts.count()):
        if " ".join((opts.nth(i).inner_text() or "").split()) == text:
            opts.nth(i).click(timeout=3000)
            frame.wait_for_timeout(400)
            return True
    return False


def _choose_rselect(frame, selector: str, value: str, why: list[str] | None, kind: str = "rselect",
                    location: str = "") -> bool:
    """react-select (or a custom role=combobox element): read the open list, then search with progressively
    shorter terms. Select only a match that is exact after normalisation or the single high-confidence option."""
    last = Match("none")
    seen: list[str] = []
    for n, query in enumerate([""] + search_queries(value)):  # "" = the unfiltered (preloaded) list
        if query:
            _type_query(frame, selector, query)
        opts = _settled_options(frame, selector, kind, 3000 if query else 600)
        if not opts:
            continue
        seen = opts
        last = match_option(value, opts)
        if last.status == "ambiguous":
            broken = tiebreak_location(value, opts, location)
            if broken is None:
                break
            last = broken
        if last.status == "match":
            if _click_option(frame, selector, kind, last.option):
                shown = frame.evaluate(_SHOWN_JS, selector)
                if match_option(value, [shown]).status == "match" or _matches(shown, last.option):
                    return True
            break
    if why is not None:
        if last.status == "none" and not last.candidates and seen:
            last.candidates = _closest(value, seen)
        why.append(last.note() if last.status != "match" else "option not in the list")
    return False


_COUNTRY_ALIAS = {"ca": "canada", "can": "canada", "us": "united states", "usa": "united states",
                  "united states of america": "united states", "uk": "united kingdom", "gb": "united kingdom"}


def _loc_tokens(text: str) -> list[str]:
    """Folded comma parts of a place, with province codes and country codes spelled out."""
    out = []
    for seg in re.split(r"[,/]", text or ""):
        f = _fold(seg)
        if f:
            out.append(_PROV.get(f, _COUNTRY_ALIAS.get(f, f)))
    return out


def tiebreak_location(value: str, options: list[str], location: str) -> Match | None:
    """Several options are the same city name in different places ('Edmonton, Alberta, Canada' | 'Edmonton,
    England, United Kingdom'): the owner's own location ('City, Province, Country') picks the one it agrees
    with. Needs a single best agreement on region or country, else None (the human decides)."""
    if not location:
        return None
    city = _fold(value.split(",")[0])
    pool = _unique([o for o in options if _fold(o.split(",")[0]) == city])
    if len(pool) < 2:
        return None
    mine = set(_loc_tokens(location)[1:])
    if not mine:
        return None
    scored = sorted(((len(mine & set(_loc_tokens(o)[1:])), o) for o in pool), reverse=True)
    if scored[0][0] > 0 and scored[0][0] > scored[1][0]:
        return Match("match", scored[0][1], reason="tie broken by your location")
    return None


def _starts_with_city(option: str, city: str) -> bool:
    o, c = _fold(option), _fold(city)
    return bool(c) and (o == c or o.startswith(c + " "))


def _city_fallback(frame, selector: str, kind: str, cities: list[str], why: list[str] | None,
                   location: str = "") -> bool:
    """A city box that lists places as 'Toronto, ON, Canada': type the city, take the option that starts with it.
    One option, or several that are the same place, is taken; different places stay for the human."""
    for city in cities:
        city = city.split(",")[0].strip()
        if not city:
            continue
        _type_query(frame, selector, city)
        opts = _settled_options(frame, selector, kind, 3000)
        starts = _unique([o for o in opts if _starts_with_city(o, city)])
        if not starts:
            continue
        places = {_loc_parts(o) for o in starts}
        if len(starts) > 1 and (None in places or len(places) > 1):
            broken = tiebreak_location(city, starts, location)
            if broken is not None:
                starts = [broken.option]
        if len(starts) > 1 and (None in places or len(places) > 1):
            if why is not None:
                why.append("several options fit: " + " | ".join(starts[:3]))
            return False
        if _click_option(frame, selector, kind, starts[0]):
            shown = frame.evaluate(_SHOWN_JS, selector)
            if not shown or _fold(city) in _fold(shown):
                return True
    return False


def choose(frame, selector: str, value: str, why: list[str] | None = None,
           city_hints: list[str] | None = None, location: str = "") -> bool:
    """Select the option that is ``value`` (exact after normalisation, or the one clear match).
    True only if the widget shows it afterwards. Ties and weak matches are left alone.

    ``city_hints`` (not None only for a City box): the profile city, tried before ``value``; and when nothing
    matches, the city is typed and the option that starts with it is taken."""
    want = " ".join(value.split()).casefold()
    try:
        kind = frame.evaluate(_WIDGET_JS, selector) or "rselect"
        if kind == "wdmulti":
            held = _held(frame, selector)
            if _matches(held, value) or _related(held, want):
                return True  # already set (a default such as the phone country code)
        _open(frame, selector, kind)
        if kind in ("rselect", "aria"):
            tries = list(dict.fromkeys([*(city_hints or []), value]))
            ok, notes = False, []
            for v in tries:
                notes = []
                if _choose_rselect(frame, selector, v, notes, kind, location):
                    ok = True
                    break
                if any(n.startswith("several options fit") for n in notes):
                    break  # a tie stays for the human
            if not ok and city_hints is not None and not any(n.startswith("several options fit") for n in notes):
                fb: list[str] = []
                ok = _city_fallback(frame, selector, kind, tries, fb, location)
                if fb:
                    notes = fb
            if not ok and why is not None:
                why.extend(notes[-1:])
            _close_menus(frame)
            return ok
        if kind == "wdmulti" and not _option_locators(frame, selector, kind).count():
            ok = _typeahead(frame, selector, value)  # School, Field of Study, Skills: search as you type
            _close_menus(frame)
            return ok
        for _level in range(3 if kind == "wdmulti" else 1):  # Workday prompts nest: category, then leaf
            opts = _option_locators(frame, selector, kind)
            texts = [" ".join((opts.nth(i).inner_text() or "").split()) for i in range(opts.count())]
            m = match_option(value, texts)
            hit = None
            if m.status == "match":
                hit = opts.nth(texts.index(m.option))
            if hit is None:
                if _level == 0 and kind == "wdmulti" and m.status != "ambiguous":  # not in the rendered part: search
                    ok = _typeahead(frame, selector, value)
                    _close_menus(frame)
                    if not ok and why is not None:
                        why.append("search found no result close to it")
                    return ok
                if why is not None:
                    why.append(m.note())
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
            why.append(_explain(e))
    try:
        frame.page.keyboard.press("Escape")
    except Exception:
        pass
    return False


MAX_PICKED = 8


def choose_many(frame, selector: str, values: list[str], limit: int = MAX_PICKED) -> list[str]:
    """Pick each value in a multi-select prompt (search, wait, take the best match); an item with no matching
    option is skipped. Stops after ``limit`` picks. Returns the values that were picked."""
    picked: list[str] = []
    for v in values:
        if len(picked) >= limit:
            break
        if not v.strip():
            continue
        try:
            if choose(frame, selector, v.strip(), None):
                picked.append(v.strip())
        except Exception as e:  # noqa: BLE001 - one skill failing must not stop the others
            log.debug("combobox %s: skill %r failed: %s", selector, v, e)
    return picked


_CITY_LABEL = re.compile(r"\b(city|town)\b", re.I)
_NOT_CITY = re.compile(r"\b(country|state|province|region|postal|zip)\b", re.I)


def fill_comboboxes(frame, plan: FillPlan, profile_city: str = "",
                    profile_location: str = "") -> tuple[list[str], list[str]]:
    """Returns (labels set, labels that could not be set). Failed ones become manual.
    ``profile_city`` is the owner's own city (job-agnostic); City boxes try it before the job's value.
    ``profile_location`` ('City, Province, Country') breaks a tie between same-named cities."""
    done: list[str] = []
    failed: list[str] = []
    for fill in list(plan.fills):
        if fill.kind != "combobox":
            continue
        why: list[str] = []
        if SKILL_SEP in fill.value:  # a multi-select: several wanted items, each searched and picked
            picked = choose_many(frame, fill.selector, fill.value.split(SKILL_SEP))
            plan.fills.remove(fill)
            if picked:
                done.append(fill.label)
                _outline(frame, fill.selector, True)
                fill.value = ", ".join(picked)
                fill.note = f"picked {len(picked)} of your skills; the others had no matching option"
                plan.fills.append(fill)
            else:
                failed.append(fill.label + " [no skill matched an option]")
                fill.source, fill.note, fill.value = "manual", "none of your skills matched an option; add some yourself", ""
                plan.manual.append(fill)
            continue
        is_city = bool(_CITY_LABEL.search(fill.label) and not _NOT_CITY.search(fill.label))
        hints = ([profile_city] if profile_city else []) if is_city else None
        if choose(frame, fill.selector, fill.value, why, hints, profile_location if is_city else ""):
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


_STATES_JS = r"""
(specs) => {
  const out = {};
  specs.forEach(s => {
    let nodes = [];
    try { nodes = Array.from(document.querySelectorAll(s.selector)); } catch (e) {}
    if (!nodes.length) return;
    if (s.kind === 'file') {
      out[s.selector] = nodes.map(n => Array.from(n.files || []).map(f => f.name).join(',')).join('|');
    } else {
      out[s.selector] = nodes.map(n => (n.checked || n.getAttribute('aria-checked') === 'true') ? '1' : '0').join('');
    }
  });
  return out;
}
"""


def read_states(frame, snapshot: FormSnapshot) -> dict[str, str]:
    """Checked state of every checkbox and the file names of every file input, keyed by selector."""
    specs = [{"selector": f.selector, "kind": f.kind} for f in snapshot.fields if f.kind in ("file", "checkbox")]
    try:
        raw = frame.evaluate(_STATES_JS, specs)
    except Exception:
        return {}
    return {k: clean_text(v, 2000) for k, v in raw.items()} if isinstance(raw, dict) else {}


def _collapse_repeat(text: str) -> str:
    """Workday shows a chosen item twice in one string ("Canada (+1) Canada (+1)"): keep one copy."""
    words = text.split()
    n = len(words)
    if n >= 2 and n % 2 == 0 and words[: n // 2] == words[n // 2:]:
        return " ".join(words[: n // 2])
    return text


def dumps(values: dict[str, str]) -> str:  # for debugging
    return json.dumps(values, indent=2, ensure_ascii=False)


# ============================================================== numeric ranges (GPA, scores)

_NUM = r"(\d+(?:[.,]\d+)?)"


def _f(x: str) -> float:
    return float(x.replace(",", "."))


def _parse_number(value: str) -> tuple[float, float | None] | None:
    """('3.75 / 4.0' | '3.75 out of 4.0' | '3.75') -> (3.75, 4.0 | None)."""
    m = re.search(_NUM + r"\s*(?:/|out of)\s*" + _NUM, value or "", re.I)
    if m:
        return _f(m.group(1)), _f(m.group(2))
    m = re.search(_NUM, value or "")
    return (_f(m.group(1)), None) if m else None


def match_numeric_range(value: str, options: list[str]) -> Match:
    """Pick the option that CONTAINS a number: '3.5 - 4.0', '3.0 to 3.49', 'Below 3.0', '3.5 or above',
    '90%+'. Point options ('3.7 out of 4.0', one per tenth) take the highest one not above the value (never
    overstate). 'Not applicable' style options are never picked. A value on a different scale ('3.75/4.0' vs
    options out of 5.0) is converted. A boundary shared by two ranges is ambiguous, so the human decides."""
    parsed = _parse_number(value)
    if parsed is None or not options:
        return Match("none")
    v, vscale = parsed
    ranges: list[tuple[str, float, float, bool]] = []  # option, lo, hi, hi_inclusive
    points: list[tuple[float, str]] = []
    scale = None
    for o in options:
        m = re.search(r"(?:out of|/)\s*" + _NUM + r"\s*$", o.strip(), re.I)
        if m:
            scale = _f(m.group(1))
    if vscale and scale and abs(vscale - scale) > 1e-9:
        v = v * scale / vscale
    for o in options:
        t = " ".join(o.split())
        t = re.sub(r"\s*(?:out of|/)\s*" + _NUM + r"\s*$", "", t, flags=re.I) if re.match(r"^" + _NUM + r"\s*(?:out of|/)", t, re.I) else t
        m = re.match(r"^(?:below|under|less than|<)\s*" + _NUM, t, re.I)
        if m:
            ranges.append((o, float("-inf"), _f(m.group(1)), False)); continue
        m = re.match(r"^(?:above|over|more than|greater than|>)\s*" + _NUM, t, re.I)
        if m:
            ranges.append((o, _f(m.group(1)), float("inf"), True)); continue
        m = re.match(r"^" + _NUM + r"\s*(?:\+|%?\s*\+|or (?:above|higher|more|greater|over))", t, re.I)
        if m:
            ranges.append((o, _f(m.group(1)), float("inf"), True)); continue
        m = re.match(r"^" + _NUM + r"\s*%?\s*(?:-|\u2013|\u2014|to)\s*" + _NUM, t, re.I)
        if m:
            ranges.append((o, _f(m.group(1)), _f(m.group(2)), True)); continue
        m = re.match(r"^" + _NUM + r"$", t)
        if m:
            points.append((_f(m.group(1)), o))
    hits = [o for o, lo, hi, inc in ranges if v >= lo and (v <= hi if inc else v < hi)]
    if len(hits) == 1:
        return Match("match", hits[0], reason="inside the range")
    if len(hits) > 1:
        return Match("ambiguous", candidates=hits[:3], reason="on a boundary between ranges")
    below = [(p, o) for p, o in points if p <= v + 1e-9]
    if below:
        return Match("match", max(below)[1], reason="highest listed value not above yours")
    return Match("none", reason="no range contains it")
