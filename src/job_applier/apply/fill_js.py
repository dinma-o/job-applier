"""Step 2 of the autofill flow: generate the JavaScript the USER pastes into the
DevTools Console to fill the form from a FillPlan.

The script fills text/select/radio/checkbox fields, outlines each one (green =
deterministic answer, orange = needs your review) and reports what it could not
find. It never submits: no form submission calls, no key events, no
navigation, no network, storage or cookie access, and it cannot touch file
inputs or buttons. The only click it performs is on a radio button, because
that is how radio groups are selected; it lives in a single function so a test
can pin that down. The user uploads the resume, solves any CAPTCHA and submits.

Plan data is embedded as JSON only (``js_json``); it is never concatenated into
code, and selectors are passed to ``querySelector`` as strings inside try/catch.
"""

from __future__ import annotations

import json
import re
from typing import Any

from ..validation import to_jsonable
from .fields import FillPlan

_FILL_JS = r"""
(function () {
  "use strict";
  var FILLS = __FILLS__;
  var MANUAL = __MANUAL__;
  var GREEN = "#2e9e44", ORANGE = "#f28c00";
  var TEXT_KINDS = { text: 1, email: 1, tel: 1, url: 1, number: 1, date: 1, textarea: 1 };
  // Controls this script refuses to write to, whatever the plan says.
  var BLOCKED_TYPES = { submit: 1, button: 1, reset: 1, image: 1, password: 1, hidden: 1, file: 1 };

  // Selectors are looked up in the document and in every OPEN shadow root (closed roots are unsupported).
  function findAll(selector) {
    var out = [];
    try {
      (function walk(root) {
        Array.prototype.forEach.call(root.querySelectorAll(selector), function (n) { out.push(n); });
        Array.prototype.forEach.call(root.querySelectorAll("*"), function (e) { if (e.shadowRoot) { walk(e.shadowRoot); } });
      })(document);
    } catch (e) { return []; }
    return out;
  }
  function find(selector) { return findAll(selector)[0] || null; }
  function norm(s) { return String(s == null ? "" : s).replace(/\s+/g, " ").trim().toLowerCase(); }
  function notify(el) {
    el.dispatchEvent(new Event("input", { bubbles: true }));
    el.dispatchEvent(new Event("change", { bubbles: true }));
  }
  // Frameworks (React, Vue) track the value setter on the prototype; assigning
  // el.value directly would not register as a user edit.
  function setNative(el, value) {
    var desc = Object.getOwnPropertyDescriptor(Object.getPrototypeOf(el), "value");
    if (desc && desc.set) { desc.set.call(el, value); } else { el.value = value; }
  }
  function mark(el, review, note) {
    el.style.outline = "3px solid " + (review ? ORANGE : GREEN);
    el.style.outlineOffset = "2px";
    var tip = note || (review ? "Review this answer before sending." : "");
    if (tip) { el.title = tip; }
  }

  function fillText(el, fill) {
    var tag = el.tagName;
    if (!(tag === "INPUT" || tag === "TEXTAREA") || BLOCKED_TYPES[(el.type || "").toLowerCase()]) { return null; }
    setNative(el, fill.value);
    notify(el);
    return el;
  }
  function fillSelect(el, fill) {
    if (el.tagName !== "SELECT") { return null; }
    var want = norm(fill.value), idx = -1, i;
    for (i = 0; i < el.options.length && idx < 0; i++) {
      if (norm(el.options[i].text) === want || norm(el.options[i].value) === want) { idx = i; }
    }
    for (i = 0; i < el.options.length && idx < 0 && want; i++) {
      if (norm(el.options[i].text).indexOf(want) >= 0) { idx = i; }
    }
    if (idx < 0) { return null; }
    el.selectedIndex = idx;
    notify(el);
    return el;
  }
  function fillCheckbox(el, fill) {
    if (el.tagName !== "INPUT" || (el.type || "").toLowerCase() !== "checkbox") { return null; }
    var want = /^(true|yes|y|1|on|checked)$/i.test(String(fill.value).trim());
    if (el.checked !== want) { el.checked = want; notify(el); }
    return el;
  }
  function radioLabel(el) {
    var parts = [], i;
    if (el.tagName !== "INPUT") { return el.textContent; }  // a button group: the button's own text
    if (el.labels) { for (i = 0; i < el.labels.length; i++) { parts.push(el.labels[i].textContent); } }
    if (!parts.length && el.getAttribute("aria-label")) { parts.push(el.getAttribute("aria-label")); }
    if (!parts.length) {
      var next = el.nextSibling;
      while (next && !parts.length) {
        if (next.nodeType === 3 || (next.nodeType === 1 && !/^(input|select|textarea)$/i.test(next.tagName))) {
          parts.push(next.textContent);
        }
        next = next.nextSibling;
      }
    }
    return parts.join(" ");
  }
  var SELECTED_CLASS = /(^|[\s_-])(selected|active|checked|pressed)([\s_-]|$)/i;
  function isPressed(n) {
    if (n.type === "radio") { return !!n.checked; }
    return n.getAttribute("aria-pressed") === "true" || n.getAttribute("aria-checked") === "true" ||
      n.getAttribute("aria-selected") === "true" || SELECTED_CLASS.test(typeof n.className === "string" ? n.className : "");
  }
  // Yes/No question rendered as sibling buttons (no radio inputs): the extractor lists them as a radio group.
  function isOptionButton(n) { return n.tagName === "BUTTON" || n.getAttribute("role") === "button"; }
  // The only place a click is performed: choosing a radio option (or the matching button of a Yes/No group).
  function fillRadio(fill) {
    var nodes = findAll(fill.selector).filter(function (n) {
      return !n.disabled && (n.type === "radio" || isOptionButton(n));
    });
    var want = norm(fill.value), hit = null, i;
    for (i = 0; i < nodes.length && !hit; i++) {
      if (norm(radioLabel(nodes[i])) === want || norm(nodes[i].value) === want) { hit = nodes[i]; }
    }
    for (i = 0; i < nodes.length && !hit && want; i++) {
      if (norm(radioLabel(nodes[i])).indexOf(want) >= 0) { hit = nodes[i]; }
    }
    if (!hit) { return null; }
    if (hit.tagName === "BUTTON" && hit.closest("form")) { hit.setAttribute("type", "button"); }  // a click here never sends the form
    if (!isPressed(hit)) { hit.click(); }
    return hit;
  }

  function apply(fill) {
    if (fill.kind === "radio") { return fillRadio(fill); }
    var el = find(fill.selector);
    if (!el) { return null; }
    if (TEXT_KINDS[fill.kind]) { return fillText(el, fill); }
    if (fill.kind === "select") { return fillSelect(el, fill); }
    if (fill.kind === "checkbox") { return fillCheckbox(el, fill); }
    return null;  // file inputs and anything unknown are left to the user
  }

  var rows = [], filled = 0, review = 0, missing = 0;
  FILLS.forEach(function (fill) {
    var el = null, status = "filled";
    try { el = apply(fill); } catch (e) { el = null; }
    if (el) {
      filled++;
      if (fill.needs_review) { review++; }
      mark(el, !!fill.needs_review, fill.note);
      var holder = el.type === "radio" ? (el.closest("label") || el.parentElement) : null;
      if (holder) { mark(holder, !!fill.needs_review, fill.note); }
    } else {
      missing++;
      status = "NOT FOUND";
    }
    rows.push({ field: fill.label, status: status, review: !!fill.needs_review, source: fill.source });
  });

  console.table(rows);
  if (MANUAL.length) { console.log("[job-applier] You must do these yourself:"); console.table(MANUAL); }
  if (__ALERT__) window.alert("Filled " + filled + " fields (" + review + " need review, " + missing +
               " not found). Review orange fields, upload your resume, complete any CAPTCHA, then submit yourself.");
  return rows;
})();
"""

_PLACEHOLDER_RE = re.compile(r"__(FILLS|MANUAL|ALERT)__")


def js_json(value: Any) -> str:
    """JSON that is safe to embed inside a JavaScript source (and a <script> tag).

    ``ensure_ascii`` already escapes U+2028/U+2029 and all non-ASCII; the extra
    replacements close the ``</script>`` and ``<!--`` HTML-parser loopholes.
    """
    text = json.dumps(value, ensure_ascii=True)
    return (
        text.replace("</", "<\\/")
        .replace("<!--", "\\u003c!--")
        .replace(" ", "\\u2028")
        .replace(" ", "\\u2029")
    )


def fill_script(plan: FillPlan, *, alert: bool = True) -> str:
    """The Step 2 console script for ``plan``. Only ``plan.fills`` are applied."""
    data = {
        "FILLS": js_json(to_jsonable([f for f in plan.fills if f.kind != "combobox"])),
        "MANUAL": js_json([{"field": m.label, "note": m.note} for m in plan.manual]),
        "ALERT": "true" if alert else "false",  # the pop-up is for the paste-in-DevTools flow only
    }
    # Single pass: inserted data is never re-scanned for placeholders.
    return _PLACEHOLDER_RE.sub(lambda m: data[m.group(1)], _FILL_JS).strip() + "\n"
