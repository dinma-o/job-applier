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
  // names starting with an underscore are NOT skipped: Ashby's Name/Email are _systemfield_name / _systemfield_email
  var SKIP_NAMES = /g-recaptcha-response|h-captcha-response|cf-turnstile-response|^_(csrf|token|honeypot|gotcha)/i;

  function text(s) { return String(s == null ? "" : s).replace(/\s+/g, " ").trim(); }
  function esc(s) {
    return (window.CSS && CSS.escape) ? CSS.escape(s) : String(s).replace(/[^a-zA-Z0-9_-]/g, "\\$&");
  }
  function visible(el) {
    if (el.type === "file") { return true; }  // file inputs are usually visually hidden
    var r = el.getBoundingClientRect(), cs = window.getComputedStyle(el);
    return cs.visibility !== "hidden" && cs.display !== "none" && (r.width > 0 || r.height > 0);
  }
  // Open shadow roots only (closed roots are invisible to scripts): every element in document order,
  // each host's shadow content right after the host. Ids are scoped per root, so look them up in the control's root.
  function deepAll(sel, root) {
    var out = [];
    (function walk(r) {
      var all = r.querySelectorAll("*"), i, e;
      for (i = 0; i < all.length; i++) {
        e = all[i];
        try { if (e.matches(sel)) { out.push(e); } } catch (err) { return; }
        if (e.shadowRoot) { walk(e.shadowRoot); }
      }
    })(root || document);
    return out;
  }
  function byId(el, id) {
    var r = el.getRootNode ? el.getRootNode() : document;
    return (r && r.getElementById ? r.getElementById(id) : null) || document.getElementById(id);
  }
  function inShadow(el) { var r = el.getRootNode && el.getRootNode(); return !!(r && r.host); }
  function uniq(sel) {
    try { return deepAll(sel).length === 1; } catch (e) { return false; }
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
    if (inShadow(el)) {
      // Playwright CSS pierces open shadow roots; the path starts at the root's first child. Add the host when ambiguous.
      var inner = parts.join(" > ");
      return uniq(inner) ? inner : selectorFor(el.getRootNode().host) + " " + inner;
    }
    return "body > " + parts.join(" > ");
  }
  // ---- label text hygiene: icons, hidden helpers, required markers, generic placeholders
  var reqSeen = false;
  var GENERIC = /^(type (your|a) (response|answer|here)|type here|enter (your )?(response|answer|text)|your (response|answer)|select\s*(one|\.\.\.|…)?|select an? (option|answer)|choose( one| an option)?(\.\.\.|…)?|please select|search|search\.\.\.|yes required|no required|(select one )?required|month|day|year|mm|dd|yyyy|\.\.\.|[\s\/\-.,:;|]+)$/i;
  function tidy(s) {
    var t = text(s).replace(/\bSVGs? not supported by this browser\.?/gi, " ");
    t = text(t);
    var prev;
    do {
      prev = t;
      t = t.replace(/\s*\(\s*required\s*\)\s*$/i, "").replace(/\s*[*✱∗]+\s*$/, "")
           .replace(/(^|\s)required\s*$/i, "").replace(/^\s*[*✱]+\s*/, "");
      if (t !== prev) { reqSeen = true; }
    } while (t !== prev);
    return text(t);
  }
  function isGeneric(s) { var t = tidy(s); return !t || GENERIC.test(t); }
  // text of a node without icons (svg and its <title>), styles/scripts, aria-hidden bits, nested controls
  function nodeText(n) {
    if (!n) { return ""; }
    var c = n.cloneNode(true);
    Array.prototype.forEach.call(c.querySelectorAll(
      'svg, style, script, noscript, template, select, textarea, input, button, [aria-hidden="true"], [hidden], ' +
      '[aria-live], [role="status"], [role="alert"], [class*="loading"], [class*="status"], [class*="error"], ' +
      '[class*="message"], [class*="hint"], [class*="help"], [class*="upload"], [class*="attach"], ' +
      'i[class*="icon"], span[class*="icon"]'),
      function (x) { if (x.parentNode) { x.parentNode.removeChild(x); } });
    // Stop at the required asterisk: anything after it is widget chrome, not the question.
    var full = text(c.textContent), star = full.search(/[*✱∗]/);
    if (star > 0) { reqSeen = true; full = full.slice(0, star); }
    return tidy(full);
  }
  function labelFor(el) {
    var out = "", i;
    if (el.labels && el.labels.length) {
      for (i = 0; i < el.labels.length; i++) { out += " " + nodeText(el.labels[i]); }
    }
    if (isGeneric(out) && el.getAttribute("aria-labelledby")) {
      var o2 = "";
      el.getAttribute("aria-labelledby").split(/\s+/).forEach(function (id) {
        var n = byId(el, id);
        if (n) { o2 += " " + nodeText(n); }
      });
      if (!isGeneric(o2)) { out = o2; }
    }
    if (isGeneric(out)) {
      var wrap = el.closest("label");
      if (wrap) { var w = nodeText(wrap); if (!isGeneric(w)) { out = w; } }
    }
    return isGeneric(out) ? "" : tidy(out);
  }
  function labelOf(el) {
    return labelFor(el) || tidy(el.getAttribute("aria-label")) || tidy(el.getAttribute("placeholder"));
  }
  function describedBy(el) {
    var ids = (el.getAttribute("aria-describedby") || "").split(/\s+/), out = "";
    ids.forEach(function (id) { var n = id && byId(el, id); if (n && !out) { var t = nodeText(n); if (!isGeneric(t) && t.length < 200) { out = t; } } });
    return out;
  }
  function hasControl(n) {
    return !!(n.matches && n.matches("input, select, textarea, button")) ||
      !!n.querySelector('input:not([type="hidden"]), select, textarea');
  }
  function groupLabel(el) {
    var fs = el.closest("fieldset");
    if (fs) {
      var lg = fs.querySelector("legend");
      var lt = lg && nodeText(lg);
      if (lt && !isGeneric(lt)) { return lt; }
    }
    var g = el.closest('[role="radiogroup"],[role="group"]');
    if (g) {
      var al = tidy(g.getAttribute("aria-label"));
      if (al && !isGeneric(al)) { return al; }
      var lb = g.getAttribute("aria-labelledby");
      var n = lb && byId(el, lb.split(/\s+/)[0]);
      var nt = n && nodeText(n);
      if (nt && !isGeneric(nt)) { return nt; }
    }
    return blockAbove(el);
  }
  // nearest preceding question-like text block within the field's container
  function blockAbove(el) {
    var p = el, hops = 0;
    while (p && p !== document.body && hops < 5) {
      var prev = p.previousElementSibling, steps = 0;
      while (prev && steps < 3) {
        if (/^(label|legend|p|div|span|h\d|dt|strong|b)$/i.test(prev.tagName) && !hasControl(prev)) {
          var t = nodeText(prev);
          if (t && t.length < 250 && !isGeneric(t)) { return t; }
        } else if (hasControl(prev)) { break; }
        prev = prev.previousElementSibling; steps++;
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
        var lines = String(c.innerText || "").split("\n").map(tidy).filter(function (t) {
          return t && t !== own && !GENERIC.test(t) && !/^(current value.*|\d{1,4}|[mdy]{2,4}([\/\-.][mdy]{2,4})*)$/i.test(t) && !/^[\/\-.,:\s]+$/.test(t) &&
                 !/^error\b/i.test(t);
        });
        if (lines.length && lines[0].length < 300) { return lines[0]; }
      }
      c = c.parentElement; hops++;
    }
    return "";
  }
  function isRequired(el) {
    return !!el.required || el.getAttribute("aria-required") === "true" ||
      /\bRequired\s*$/.test(el.getAttribute("aria-label") || "");
  }

  var fields = [], anchors = [], seenGroups = {};
  function add(el, f) { anchors.push(el); fields.push(f); }
  // ---- yes/no style button groups (Ashby): 2-3 sibling buttons with short option text, no radio inputs.
  var OPT = /^(yes|no|true|false|n\/a|not applicable|prefer not to (say|answer|disclose)|decline( to (answer|say|state|disclose))?|i (do not|don'?t) (wish|want) to .{1,30})$/i;
  var REQCLS = /(^|[\s_-])required([\s_-]|$)/i;
  var btnGroups = [], groupParents = [];
  deepAll('button, [role="button"]').forEach(function (b) {
    var p = b.parentElement;
    if (!p || groupParents.indexOf(p) >= 0) { return; }
    var kids = Array.prototype.filter.call(p.children, function (c) { return c.matches('button, [role="button"]'); });
    if (kids.length < 2 || kids.length > 3 || kids[0] !== b) { return; }
    var ok = kids.every(function (k) {
      var t = text(k.innerText || k.textContent);
      return t && t.length <= 40 && !k.disabled && visible(k);
    });
    if (!ok) { return; }
    var yn = kids.every(function (k) { return OPT.test(text(k.innerText || k.textContent)); });
    var tg = kids.every(function (k) { return k.hasAttribute("aria-pressed") || k.hasAttribute("aria-checked"); });
    if (!yn && !tg) { return; }
    groupParents.push(p); btnGroups.push({ parent: p, kids: kids });
  });
  function inButtonGroup(el) { return groupParents.indexOf(el.parentElement) >= 0; }
  btnGroups.forEach(function (g) {
    var first = g.kids[0];
    reqSeen = false;
    var lbl = tidy(g.parent.getAttribute("aria-label")) || groupLabel(first);
    var box = g.parent.parentElement, lab = box && box.querySelector("label, legend");
    var req = reqSeen || g.parent.getAttribute("aria-required") === "true" ||
      !!(lab && typeof lab.className === "string" && REQCLS.test(lab.className)) ||
      g.kids.some(function (k) { return k.getAttribute("aria-required") === "true"; });
    var tag = first.tagName.toLowerCase();
    add(first, {
      selector: selectorFor(g.parent) + " > " + (first.matches("button") ? "button" : '[role="button"]'),
      kind: "radio", label: lbl, name: "", required: req,
      options: g.kids.map(function (k) { return text(k.innerText || k.textContent); }), max_length: -1
    });
  });

  var nodes = deepAll('input, select, textarea, button[aria-haspopup="listbox"]');
  Array.prototype.forEach.call(nodes, function (el) {
    var type = (el.type || "").toLowerCase();
    // Workday's dropdowns are buttons that open a list; its page menus are buttons too (skipped)
    var isListBtn = el.tagName === "BUTTON" && el.getAttribute("aria-haspopup") === "listbox" &&
      el.getAttribute("data-automation-id") !== "utilityMenuButton";
    if (el.tagName === "BUTTON" && !isListBtn) { return; }
    if ((SKIP_TYPES[type] && !isListBtn) || el.disabled || SKIP_NAMES.test(el.name || "")) { return; }
    if (!visible(el)) { return; }
    if ((type === "checkbox" || type === "radio") && inButtonGroup(el)) { return; }  // Ashby's hidden twin of a Yes/No group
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
        deepAll('input[type="' + kind + '"]'),
        function (n) { return n.name === el.name; });
      if (peers.length > 1) {
        if (seenGroups[gk]) { return; }
        seenGroups[gk] = true;
        add(el, {
          selector: 'input[type="' + kind + '"][name="' + el.name.replace(/"/g, '\\"') + '"]',
          kind: kind, label: (reqSeen = false, groupLabel(el) || labelOf(el)), name: el.name,
          required: peers.some(isRequired) || reqSeen,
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
    reqSeen = false;
    var aria = tidy(el.getAttribute("aria-label")), ph = tidy(el.getAttribute("placeholder"));
    var lbl = labelFor(el) || (isGeneric(aria) ? "" : aria) || groupLabel(el) ||
      (isGeneric(ph) ? "" : ph) || describedBy(el);
    if (isCombo && !labelFor(el)) { lbl = containerLabel(el) || lbl; }  // the question beside a custom dropdown
    // date parts (Month/Day/Year inputs) are named by the question around them plus the part name
    var PART = /^(month|day|year|mm|dd|yyyy)$/i;
    var part = PART.test(labelFor(el)) ? labelFor(el) : (PART.test(aria) ? aria : (PART.test(ph) ? ph : ""));
    if (part || !lbl) {
      var dq = containerLabel(el, part ? 6 : 2);
      if (dq) { lbl = part ? dq + " " + part : dq; }
      else if (part && !lbl) { lbl = part; }
    }
    if (!lbl) { lbl = (isGeneric(aria) ? "" : aria) || aria || ph || el.name || ""; }
    if (kind === "file" && /^(attach|upload|choose|browse|select file|enter manually|drop)/i.test(lbl)) {
      lbl = groupLabel(el) || lbl;  // "Attach" says nothing; the heading above it says Resume/CV or Cover Letter
    }
    add(el, {
      selector: selectorFor(el), kind: kind,
      label: lbl,
      name: el.name || "", required: isRequired(el) || reqSeen, options: options,
      max_length: el.maxLength > 0 ? el.maxLength : -1
    });
  });

  // document order, whichever pass found the field
  var order = anchors.map(function (a, i) { return i; });
  order.sort(function (x, y) {
    if (anchors[x] === anchors[y]) { return x - y; }
    var pos = anchors[x].compareDocumentPosition(anchors[y]);
    return (pos & 4) ? -1 : (pos & 2) ? 1 : x - y;
  });
  fields = order.map(function (i) { return fields[i]; });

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
