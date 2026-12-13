"""Step 1 of the autofill flow: a read-only script that lists the form's fields.

Run it in the DevTools Console, or let the Playwright driver evaluate it in a
page or frame. It returns (and, in DevTools, copies) a JSON-able snapshot that
``fields.parse_snapshot`` validates. It only reads the DOM: no clicks, no form
submission, no network, storage or cookie access.
"""

from __future__ import annotations

_EXTRACT_JS = r"""
(function () {
  "use strict";
  var SKIP_TYPES = { submit: 1, button: 1, reset: 1, image: 1, password: 1, hidden: 1 };
  var SKIP_NAMES = /g-recaptcha-response|h-captcha-response|cf-turnstile-response|^_/i;

  function text(s) { return String(s == null ? "" : s).replace(/\s+/g, " ").trim(); }
  function esc(s) {
    return (window.CSS && CSS.escape) ? CSS.escape(s) : String(s).replace(/[^a-zA-Z0-9_-]/g, "\\$&");
  }
  function visible(el) {
    if (el.type === "file") { return true; }  // file inputs are usually visually hidden
    var r = el.getBoundingClientRect(), cs = window.getComputedStyle(el);
    return cs.visibility !== "hidden" && cs.display !== "none" && (r.width > 0 || r.height > 0);
  }
  function uniq(sel) {
    try { return document.querySelectorAll(sel).length === 1; } catch (e) { return false; }
  }
  function selectorFor(el) {
    if (el.id) {
      var byId = "#" + esc(el.id);
      if (uniq(byId)) { return byId; }
    }
    var tag = el.tagName.toLowerCase();
    if (el.name) {
      var byName = tag + '[name="' + el.name.replace(/"/g, '\\"') + '"]';
      if (uniq(byName)) { return byName; }
    }
    var aid = el.getAttribute("data-automation-id");  // stable on Workday: far better than a position path
    if (aid) {
      var byAid = tag + '[data-automation-id="' + aid.replace(/"/g, '\\"') + '"]';
      if (uniq(byAid)) { return byAid; }
    }
    var parts = [], node = el;
    while (node && node.nodeType === 1 && node !== document.body) {
      var idx = 1, sib = node.previousElementSibling;
      while (sib) { if (sib.tagName === node.tagName) { idx++; } sib = sib.previousElementSibling; }
      parts.unshift(node.tagName.toLowerCase() + ":nth-of-type(" + idx + ")");
      node = node.parentElement;
    }
    return "body > " + parts.join(" > ");
  }
  function labelOf(el) {
    var out = "", i;
    if (el.labels && el.labels.length) {
      for (i = 0; i < el.labels.length; i++) { out += " " + el.labels[i].textContent; }
    }
    if (!text(out) && el.getAttribute("aria-labelledby")) {
      el.getAttribute("aria-labelledby").split(/\s+/).forEach(function (id) {
        var n = document.getElementById(id);
        if (n) { out += " " + n.textContent; }
      });
    }
    if (!text(out)) { out = el.getAttribute("aria-label") || ""; }
    if (!text(out)) {
      var wrap = el.closest("label");
      if (wrap) { out = wrap.textContent; }
    }
    if (!text(out)) { out = el.getAttribute("placeholder") || ""; }
    return text(out).replace(/\s*\*\s*$/, "");
  }
  function groupLabel(el) {
    var fs = el.closest("fieldset");
    if (fs) {
      var lg = fs.querySelector("legend");
      if (lg && text(lg.textContent)) { return text(lg.textContent).replace(/\s*\*\s*$/, ""); }
    }
    var g = el.closest('[role="radiogroup"],[role="group"]');
    if (g) {
      var al = g.getAttribute("aria-label");
      if (al) { return text(al); }
      var lb = g.getAttribute("aria-labelledby");
      var n = lb && document.getElementById(lb.split(/\s+/)[0]);
      if (n) { return text(n.textContent).replace(/\s*\*\s*$/, ""); }
    }
    var p = el.parentElement, hops = 0;
    while (p && hops < 4) {
      var prev = p.previousElementSibling;
      if (prev && /^(label|legend|p|div|span|h\d)$/i.test(prev.tagName) &&
          text(prev.textContent).length > 0 && text(prev.textContent).length < 200) {
        return text(prev.textContent).replace(/\s*\*\s*$/, "");
      }
      p = p.parentElement; hops++;
    }
    return "";
  }
  // Some widgets (Workday questionnaires) put the question in a plain element next to the control and give
  // the control only "Select One Required" as its name. Take the first real line of the smallest ancestor
  // that holds just this one control.
  function containerLabel(el, maxCtl) {
    var c = el.parentElement, hops = 0, own = text(el.innerText || el.value || "");
    while (c && hops < 6) {
      var ctl = c.querySelectorAll('button[aria-haspopup="listbox"], input:not([type="hidden"]), select, textarea');
      if (ctl.length <= (maxCtl || 2)) {
        var lines = String(c.innerText || "").split("\n").map(text).filter(function (t) {
          return t && t !== own && !/^(select one|required|month|day|year|mm|dd|yyyy|current value.*|\d{1,4}|[mdy]{2,4}([\/\-.][mdy]{2,4})*)$/i.test(t) && !/^[\/\-.,:\s]+$/.test(t) &&
                 !/^error\b/i.test(t);
        });
        if (lines.length && lines[0].length < 300) { return lines[0].replace(/\s*\*\s*$/, ""); }
      }
      c = c.parentElement; hops++;
    }
    return "";
  }
  function isRequired(el) {
    return !!el.required || el.getAttribute("aria-required") === "true" ||
      /\bRequired\s*$/.test(el.getAttribute("aria-label") || "");
  }

  var fields = [], seenGroups = {};
  var nodes = document.querySelectorAll('input, select, textarea, button[aria-haspopup="listbox"]');
  Array.prototype.forEach.call(nodes, function (el) {
    var type = (el.type || "").toLowerCase();
    // Workday's dropdowns are buttons that open a list; its page menus are buttons too (skipped)
    var isListBtn = el.tagName === "BUTTON" && el.getAttribute("aria-haspopup") === "listbox" &&
      el.getAttribute("data-automation-id") !== "utilityMenuButton";
    if (el.tagName === "BUTTON" && !isListBtn) { return; }
    if ((SKIP_TYPES[type] && !isListBtn) || el.disabled || SKIP_NAMES.test(el.name || "")) { return; }
    if (!visible(el)) { return; }
    var isCombo = el.getAttribute("role") === "combobox" || isListBtn ||
      !!el.closest('[data-automation-id="multiselectInputContainer"]');
    // react-select renders a hidden tabindex=-1 twin of every dropdown for validation: skip it
    if (!isCombo && el.tabIndex === -1 && el.closest('[class*="select"]') && type !== "radio" &&
        type !== "checkbox" && type !== "file") { return; }
    var tag = el.tagName.toLowerCase();
    var kind;
    if (isCombo) { kind = "combobox"; }
    else if (tag === "select") { kind = "select"; }
    else if (tag === "textarea") { kind = "textarea"; }
    else if (type === "radio" || type === "checkbox" || type === "file" || type === "email" ||
             type === "tel" || type === "url" || type === "number" || type === "date") { kind = type; }
    else { kind = "text"; }

    if ((kind === "radio" || kind === "checkbox") && el.name) {
      var gk = kind + ":" + el.name;
      var peers = Array.prototype.filter.call(
        document.querySelectorAll('input[type="' + kind + '"]'),
        function (n) { return n.name === el.name; });
      if (peers.length > 1) {
        if (seenGroups[gk]) { return; }
        seenGroups[gk] = true;
        fields.push({
          selector: 'input[type="' + kind + '"][name="' + el.name.replace(/"/g, '\\"') + '"]',
          kind: kind, label: groupLabel(el) || labelOf(el), name: el.name,
          required: peers.some(isRequired),
          options: peers.map(function (n) { return labelOf(n) || n.value; }),
          max_length: -1
        });
        return;
      }
    }
    var options = [];
    if (kind === "select") {
      options = Array.prototype.map.call(el.options, function (o) { return text(o.text); })
        .filter(function (t) { return t && !/^(select|choose|please select|--)/i.test(t); });
    }
    var lbl = labelOf(el) || groupLabel(el) || el.name || "";
    // A button's own name is its current value ("Yes Required") when no <label for> names it: use the question beside it.
    // date parts ("Month", "Day", "Year") are named by the question around them
    if (/^(month|day|year)$/i.test(lbl)) {
      var dq = containerLabel(el, 6);
      if (dq) { lbl = dq + " " + lbl; }
    }
    if (isCombo && (!lbl || /^select one\b/i.test(lbl) || !(el.labels && el.labels.length))) {
      lbl = containerLabel(el) || lbl;
    }
    if (kind === "file" && /^(attach|upload|choose|browse|select file|enter manually|drop)/i.test(lbl)) {
      lbl = groupLabel(el) || lbl;  // "Attach" says nothing; the heading above it says Resume/CV or Cover Letter
    }
    fields.push({
      selector: selectorFor(el), kind: kind,
      label: lbl,
      name: el.name || "", required: isRequired(el), options: options,
      max_length: el.maxLength > 0 ? el.maxLength : -1
    });
  });

  var frames = Array.prototype.map.call(document.querySelectorAll("iframe"), function (f) {
    var src = f.getAttribute("src") || "";
    try { return f.contentDocument ? "" : src; } catch (e) { return src; }
  }).filter(function (u) { return /^https?:/i.test(u); });

  var snapshot = {
    page_url: location.href, page_title: document.title, fields: fields, iframes: frames
  };
  if (typeof copy === "function") {
    try { copy(JSON.stringify(snapshot)); console.log("[job-applier] field list copied to the clipboard."); } catch (e) {}
  }
  return snapshot;
})()
"""


def extract_script() -> str:
    return _EXTRACT_JS.strip() + "\n"
