/* Applications page: live refresh (3 s while something is working, 15 s otherwise, paused when the tab is hidden),
   the section chips, and "Since you left". The last-visit state lives in localStorage on this device only. */
(function () {
  "use strict";
  var body = document.getElementById("appsbody");
  if (!body) return;
  var KEY = "ja.apps.seen", filter = "all", baseline = null, timer = null;

  function load() { try { return JSON.parse(localStorage.getItem(KEY) || "null"); } catch (e) { return null; } }
  function save(map, t) { try { localStorage.setItem(KEY, JSON.stringify({t: t, m: map})); } catch (e) { /* private mode */ } }
  function hhmm(t) { return new Date(t).toLocaleTimeString("en-CA", {hour: "2-digit", minute: "2-digit", hour12: false}); }
  function current() {
    var m = {};
    Array.prototype.forEach.call(body.querySelectorAll("[data-ref][data-status]"), function (c) { m[c.dataset.ref] = c.dataset.status; });
    return m;
  }
  function applyFilter() {
    Array.prototype.forEach.call(body.querySelectorAll("[data-sec]"), function (s) {
      s.hidden = !(filter === "all" ? s.dataset.sec !== "xx" : s.dataset.sec === filter);
    });
    Array.prototype.forEach.call(body.querySelectorAll("[data-asec]"), function (c) {
      var on = c.dataset.asec === filter; c.classList.toggle("on", on); c.setAttribute("aria-pressed", on ? "true" : "false");
    });
  }
  function since() {
    var box = document.getElementById("since"), list = document.getElementById("sincelist");
    if (!baseline) { box.hidden = true; return; }
    list.textContent = "";
    var n = 0, at = hhmm(baseline.t);
    Array.prototype.forEach.call(body.querySelectorAll("[data-ref][data-status]"), function (c) {
      var tag = c.querySelector(".chgtag"), was = baseline.m[c.dataset.ref];
      var changed = was !== c.dataset.status && c.dataset.change;
      if (tag) { tag.hidden = !changed; var a = tag.querySelector(".chgat"); if (a) a.textContent = at; }
      if (!changed) return;
      n++;
      var li = document.createElement("li"), a2 = document.createElement("a");
      a2.href = "#a-" + c.dataset.ref;
      var b = document.createElement("b"); b.textContent = c.dataset.name;
      a2.appendChild(b); a2.appendChild(document.createTextNode(" " + c.dataset.change));
      li.appendChild(a2); list.appendChild(li);
    });
    document.getElementById("sinceat").textContent = at;
    box.hidden = n === 0;
  }
  var openCols = {};  // columns whose "+ N more" was opened, kept across the poll
  function cols() {
    Array.prototype.forEach.call(body.querySelectorAll(".bcol"), function (c) {
      if (!openCols[c.dataset.col]) return;
      Array.prototype.forEach.call(c.querySelectorAll(".bcard[hidden]"), function (x) { x.hidden = false; });
      var m = c.querySelector("[data-more]"); if (m) m.hidden = true;
    });
  }
  function boardEl() { return body.querySelector(".board"); }
  function focusBoard() {  // on a phone the board scrolls sideways: open on Needs you, else the first column with cards
    var b = boardEl(); if (!b || b.scrollWidth <= b.clientWidth) return;
    var col = b.querySelector(".bk-needs .bcard") ? b.querySelector(".bk-needs") : null;
    if (!col) { var c = b.querySelector(".bcard"); col = c ? c.closest(".bcol") : null; }
    if (col) b.scrollLeft = col.offsetLeft - b.offsetLeft - 8;
  }
  function render(html) {
    var old = boardEl(), keep = old ? old.scrollLeft : 0;
    body.innerHTML = html;  // the server's own escaped markup (same origin, same CSP)
    var nb = boardEl(); if (nb) nb.scrollLeft = keep;  // the poll must not snap the board back
    applyFilter(); since(); cols();
  }
  function refresh() {
    if (document.hidden || body.querySelector(".sform, .signing, .dismissed")) return Promise.resolve();  // never wipe a login being typed
    return fetch("/applications?fragment=1", {credentials: "same-origin"}).then(function (r) { return r.ok ? r.text() : null; }).then(function (h) {
      if (h === null) return;
      render(h);
      var l = document.getElementById("liveat"); if (l) l.textContent = "Updates by itself. Checked " + hhmm(Date.now());
    }).catch(function () {});
  }
  function schedule() {
    clearTimeout(timer);
    var busy = body.querySelector('[data-status="tailoring"],[data-status="filling"]');
    timer = setTimeout(function () { refresh().then(schedule); }, busy ? 3000 : 15000);
  }
  body.addEventListener("click", function (e) {
    var c = e.target.closest("[data-asec]");
    if (c) { filter = c.dataset.asec; applyFilter(); return; }
    var more = e.target.closest("[data-more]");
    if (more) { openCols[more.closest(".bcol").dataset.col] = true; cols(); return; }
    var t = e.target.closest(".js-startnow, .js-cancel");
    if (t && window.JA) {
      t.disabled = true;
      var start = t.classList.contains("js-startnow");
      window.JA.post(start ? "/api/start" : "/api/unselect", start ? {refs: [t.dataset.ref], force: []} : {refs: [t.dataset.ref]})
        .then(function () { refresh().then(schedule); });
      return;
    }
    /* a card is one big button: a click anywhere on it does what its primary button does */
    var card = e.target.closest(".bcard");
    if (!card || e.target.closest("a, button, input, select, textarea, summary, .sform, .signing, details")) return;
    var go = card.querySelector(".bprimary, .nact .primary");
    if (go) go.click();
  });
  /* Board | List, remembered on this device; a deep link (?tab=sent) wins */
  var root = document.getElementById("appsroot");
  function setView(v, save) {
    if (!root) return;
    root.dataset.view = v;
    Array.prototype.forEach.call(document.querySelectorAll(".vbtn"), function (b) { b.setAttribute("aria-pressed", b.dataset.view === v ? "true" : "false"); });
    if (save) { try { localStorage.setItem("ja.appsView", v); } catch (e) { /* private mode */ } }
    if (v === "board") focusBoard();
  }
  if (root && !root.dataset.force) {
    var sv = null; try { sv = localStorage.getItem("ja.appsView"); } catch (e) { /* ignore */ }
    if (sv === "list" || sv === "board") setView(sv, false);
  }
  Array.prototype.forEach.call(document.querySelectorAll(".vbtn"), function (b) { b.addEventListener("click", function () { setView(b.dataset.view, true); }); });
  if (location.hash && root && root.dataset.view === "list") {
    var tgt = document.getElementById(location.hash.slice(1));
    if (tgt) { tgt.scrollIntoView({block: "center"}); tgt.classList.add("flash"); }
  }
  document.getElementById("sinceseen").addEventListener("click", function () {
    baseline = {t: Date.now(), m: current()}; save(baseline.m, baseline.t); since();
  });
  function leave() { save(current(), Date.now()); }
  window.addEventListener("pagehide", leave);
  document.addEventListener("visibilitychange", function () { if (document.hidden) leave(); else { refresh().then(schedule); } });
  document.addEventListener("ja:apps", function () { refresh(); });
  baseline = load();
  if (!baseline) save(current(), Date.now());
  applyFilter(); since(); schedule(); focusBoard();
})();
