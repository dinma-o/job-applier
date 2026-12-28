/* Shared page helpers (2-B pages): post with the CSRF header, plain-language errors, an in-page confirm and an Undo toast.
   No inline scripts (CSP). Everything shown is set with textContent. */
(function () {
  "use strict";
  var meta = document.querySelector('meta[name="csrf-token"]');
  var csrf = meta ? meta.content : "";

  function post(path, body) {
    return fetch(path, {method: "POST", credentials: "same-origin",
      headers: {"Content-Type": "application/json", "X-CSRF-Token": csrf}, body: JSON.stringify(body || {})})
      .then(function (r) { return r.json().catch(function () { return {}; }).then(function (j) { j.http = r.status; return j; }); })
      .catch(function () { return {ok: false, http: 0, message: "Could not reach the app. Check that the Mac is awake and try again."}; });
  }
  function get(path) {
    return fetch(path, {credentials: "same-origin", cache: "no-store"})
      .then(function (r) { return r.json().catch(function () { return {}; }).then(function (j) { j.http = r.status; return j; }); })
      .catch(function () { return {ok: false, http: 0, message: "Could not reach the app. Check that the Mac is awake and try again."}; });
  }
  /* One sentence the owner can use: the server's own words when it sent some, else a plain line for the status. */
  function words(j, fallback) {
    if (j && typeof j.message === "string" && j.message) return j.message;
    var s = j ? j.http : 0;
    if (s === 401 || s === 403) return "This page is out of date. Reload it and try again.";
    if (s === 404) return "That is not there anymore. Reload the page.";
    if (s === 429) return "Too many at once. Wait a moment and try again.";
    if (s >= 500) return "The app hit a problem. Nothing was changed. Try again.";
    return fallback || "That did not work. Nothing was changed. Try again.";
  }
  function el(tag, cls, text) {
    var n = document.createElement(tag);
    if (cls) n.className = cls;
    if (text) n.textContent = text;
    return n;
  }
  /* In place of window.confirm: resolves true or false. */
  function confirmSheet(text, okLabel, cancelLabel) {
    return new Promise(function (resolve) {
      var back = document.activeElement;
      var sheet = el("div", "sheet"), panel = el("div", "panel");
      sheet.setAttribute("role", "dialog");
      sheet.setAttribute("aria-modal", "true");
      sheet.setAttribute("aria-label", "Please confirm");
      var p = el("p", "", text), row = el("p", "btnrow");
      var no = el("button", "ghost", cancelLabel || "Cancel"), yes = el("button", "primary", okLabel || "OK");
      no.type = yes.type = "button";
      row.appendChild(no); row.appendChild(yes); panel.appendChild(p); panel.appendChild(row); sheet.appendChild(panel);
      function done(v) {
        document.removeEventListener("keydown", key, true);
        sheet.remove();
        if (back && back.focus) back.focus();
        resolve(v);
      }
      /* Tab and Shift+Tab stay inside the sheet; Escape closes it. */
      function key(e) {
        if (e.key === "Escape") { e.preventDefault(); done(false); return; }
        if (e.key !== "Tab") return;
        var f = sheet.querySelectorAll("button:not([disabled])");
        if (!f.length) { e.preventDefault(); return; }
        var first = f[0], last = f[f.length - 1], at = document.activeElement;
        if (!sheet.contains(at)) { e.preventDefault(); (e.shiftKey ? last : first).focus(); }
        else if (e.shiftKey && at === first) { e.preventDefault(); last.focus(); }
        else if (!e.shiftKey && at === last) { e.preventDefault(); first.focus(); }
      }
      no.addEventListener("click", function () { done(false); });
      yes.addEventListener("click", function () { done(true); });
      sheet.addEventListener("click", function (e) { if (e.target === sheet) done(false); });
      document.addEventListener("keydown", key, true);
      document.body.appendChild(sheet);
      yes.focus();
    });
  }
  /* A short message at the bottom with an optional Undo button. Returns {close}. */
  function toast(text, undoLabel, onUndo, ms) {
    var old = document.getElementById("ja-toast");
    if (old) old.remove();
    var t = el("div", "jatoast"), s = el("span", "", text);
    t.id = "ja-toast";
    t.setAttribute("role", "status");
    t.appendChild(s);
    var timer = null;
    function close() { if (timer) clearTimeout(timer); t.remove(); }
    if (undoLabel && onUndo) {
      var b = el("button", "jatoastbtn", undoLabel);
      b.type = "button";
      b.addEventListener("click", function () { close(); onUndo(); });
      t.appendChild(b);
    }
    document.body.appendChild(t);
    timer = setTimeout(close, ms || 8000);
    return {close: close};
  }
  window.JA = {post: post, get: get, words: words, confirm: confirmSheet, toast: toast, csrf: csrf};
})();
/* ?back=applications|home on a hand-off or Check and send link: the page's back link returns there (fixed list, no open redirect) */
(function () {
  "use strict";
  var to = {applications: ["/applications", "Back to Applications"], home: ["/", "Back to Home"]}[new URLSearchParams(location.search).get("back") || ""];
  if (!to) return;
  function go() {
    Array.prototype.forEach.call(document.querySelectorAll("a.backlink"), function (a) { a.href = to[0]; a.textContent = to[1]; });
  }
  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", go); else go();
})();
