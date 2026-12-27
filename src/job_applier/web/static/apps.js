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
  function render(html) {
    body.innerHTML = html;  // the server's own escaped markup (same origin, same CSP)
    applyFilter(); since();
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
    var c = e.target.closest("[data-asec]"); if (!c) return;
    filter = c.dataset.asec; applyFilter();
  });
  document.getElementById("sinceseen").addEventListener("click", function () {
    baseline = {t: Date.now(), m: current()}; save(baseline.m, baseline.t); since();
  });
  function leave() { save(current(), Date.now()); }
  window.addEventListener("pagehide", leave);
  document.addEventListener("visibilitychange", function () { if (document.hidden) leave(); else { refresh().then(schedule); } });
  document.addEventListener("ja:apps", function () { refresh(); });
  baseline = load();
  if (!baseline) save(current(), Date.now());
  applyFilter(); since(); schedule();
})();
