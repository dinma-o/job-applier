/* Checks: the Check now popover/sheet, Start/Stop/Retry buttons, fixing a link, and the live progress of a running check.
   No inline scripts (CSP): this file is the only code. Same CSRF header and POST pattern as board.js. */
(function () {
  "use strict";
  var meta = document.querySelector('meta[name="csrf-token"]');
  var csrf = meta ? meta.content : "";
  function $(id) { return document.getElementById(id); }
  function all(sel) { return Array.prototype.slice.call(document.querySelectorAll(sel)); }

  function post(path, body) {
    return fetch(path, {method: "POST", credentials: "same-origin",
      headers: {"Content-Type": "application/json", "X-CSRF-Token": csrf}, body: JSON.stringify(body || {})})
      .then(function (r) { return r.json().catch(function () { return {}; }).then(function (j) { j.http = r.status; return j; }); })
      .catch(function () { return {ok: false, message: "Could not reach the app. Try again."}; });
  }
  function say(text) {
    var m = $("chkmsg"), n = $("msg");
    if (m && !m.closest("[hidden]")) m.textContent = text;
    if (n) n.textContent = text;
  }

  /* ---------- popover (desktop) / bottom sheet (phone) ---------- */
  var pop = $("chkpop"), scrim = $("chkscrim");
  function openPop(on) {
    if (!pop) return;
    pop.hidden = !on;
    scrim.hidden = !on;
    if (on) { var b = pop.querySelector("button:not([disabled])"); if (b) b.focus(); }
  }
  all("[data-open-checks]").forEach(function (b) { b.addEventListener("click", function () { openPop(pop.hidden); }); });
  if (scrim) scrim.addEventListener("click", function () { openPop(false); });
  document.addEventListener("keydown", function (e) { if (e.key === "Escape") openPop(false); });

  /* ---------- starting, retrying, stopping ---------- */
  function start(mode, ids, btn) {
    if (mode === "daily" || mode === "full") {
      window.JA.confirm("Daily check: keep your Mac open and plugged in until it finishes. Start?", "Start", "Not now").then(function (yes) { if (yes) go(mode, ids, btn); });
      return;
    }
    go(mode, ids, btn);
  }
  function go(mode, ids, btn) {
    if (btn) { btn.disabled = true; btn.dataset.busy = "Starting..."; }
    say("Starting...");
    post("/api/checks/start", {mode: mode, ids: ids}).then(function (j) {
      if (j.ok) { window.location.reload(); return; }
      say(j.message || "Could not start the check.");
      if (btn) btn.disabled = false;
    });
  }
  all("[data-start]").forEach(function (b) {
    b.addEventListener("click", function () { start(b.dataset.start, undefined, b); });
  });
  all("[data-retry]").forEach(function (b) {
    b.addEventListener("click", function () { start("retry", [b.dataset.retry], b); });
  });
  all("[data-retry-all]").forEach(function (b) {
    b.addEventListener("click", function () { start("retry", undefined, b); });
  });
  all("[data-stop]").forEach(function (b) {
    b.addEventListener("click", function () {
      b.disabled = true;
      post("/api/checks/stop", {}).then(function (j) { if (!j.ok) { say(j.message || ""); b.disabled = false; } });
    });
  });

  /* ---------- fix a link: test it first, then save ---------- */
  function poll(path, tries, done) {
    fetch(path, {credentials: "same-origin"}).then(function (r) { return r.json(); }).then(function (j) {
      if (j.state === "done" || tries <= 0) done(j); else window.setTimeout(function () { poll(path, tries - 1, done); }, 1500);
    }).catch(function () { done({state: "done", ok: false, found: 0}); });
  }
  all(".fx[data-id]").forEach(function (row) {
    var form = row.querySelector(".fixform"), open = row.querySelector("[data-fix]");
    if (!form || !open) return;
    var input = form.querySelector("input"), msg = form.querySelector(".fixmsg");
    var test = form.querySelector("[data-fixtest]"), save = form.querySelector("[data-fixsave]");
    function reset() { save.hidden = true; test.hidden = false; msg.textContent = ""; }
    open.addEventListener("click", function () { form.hidden = false; input.focus(); });
    input.addEventListener("input", reset);
    form.querySelector("[data-fixcancel]").addEventListener("click", function () { form.hidden = true; reset(); });
    form.addEventListener("submit", function (e) {
      e.preventDefault();
      test.disabled = true;
      msg.textContent = "Trying the link...";
      post("/api/checks/test-link", {company_id: row.dataset.id, url: input.value}).then(function (j) {
        if (!j.ok) { msg.textContent = j.message || "That does not look like a web address."; test.disabled = false; return; }
        poll("/api/checks/test-link?id=" + encodeURIComponent(j.id), 60, function (r) {
          test.disabled = false;
          test.hidden = true;
          save.hidden = false;
          if (r.ok && r.found > 0) { msg.textContent = "Found " + r.found + (r.found === 1 ? " opening" : " openings"); save.textContent = "Save"; }
          else { msg.textContent = "Couldn't read this link"; save.textContent = "Save anyway"; }
        });
      });
    });
    save.addEventListener("click", function () {
      save.disabled = true;
      post("/api/checks/fix-link", {company_id: row.dataset.id, url: input.value}).then(function (j) {
        msg.textContent = j.message || "";
        save.disabled = false;
        if (j.ok) { form.hidden = true; row.querySelector(".why").textContent = j.message; window.setTimeout(function () { window.location.reload(); }, j.sheet === false ? 6000 : 1200); }
      });
    });
  });

  /* ---------- snooze / stop tracking / manual-only ---------- */
  all("[data-exit]").forEach(function (b) {
    b.addEventListener("click", function () {
      var row = b.closest(".fx");
      function run() {
        b.disabled = true;
        post("/api/checks/exit", {company_id: row.dataset.id, action: b.dataset.exit}).then(function (j) {
          if (j.ok) { row.querySelector(".why").textContent = j.message; window.setTimeout(function () { window.location.reload(); }, j.message.length > 40 ? 6000 : 800); }
          else { b.disabled = false; say(j.message || "Could not do that."); }
        });
      }
      if (b.dataset.sure) window.JA.confirm(b.dataset.sure, "Yes, do it", "Not now").then(function (yes) { if (yes) run(); });
      else run();
    });
  });

  /* ---------- find a company / show all ---------- */
  var grid = $("ncgrid"), filter = $("cfilter"), showall = $("showall");
  if (grid && filter) {
    filter.addEventListener("input", function () {
      var q = filter.value.toLowerCase().trim();
      if (q) grid.classList.add("all");
      else if (!showall || showall.dataset.on !== "1") grid.classList.remove("all");
      Array.prototype.forEach.call(grid.children, function (c) { c.style.display = !q || c.dataset.name.indexOf(q) >= 0 ? "" : "none"; });
    });
  }
  if (grid && showall) {
    showall.hidden = grid.children.length <= 10;
    showall.addEventListener("click", function () {
      var on = showall.dataset.on !== "1";
      showall.dataset.on = on ? "1" : "0";
      grid.classList.toggle("all", on);
      showall.textContent = on ? "Show fewer" : "Show all " + grid.children.length;
    });
  }

  /* ---------- progress of a running check ---------- */
  var state = $("chkstate"), wasRunning = state ? state.dataset.running === "1" : false;
  function paint(j) {
    var title = j.stopping ? "Stopping..." : j.starting || !j.total ? "Starting the check..." : "Checking " + j.done + " of " + j.total;
    var sub = j.stopping ? "Finishing the companies already started" : j.starting || !j.total ? "" : j.new + (j.new === 1 ? " new role" : " new roles") + " so far";
    all('[data-ck="title"]').forEach(function (e) { e.textContent = title; });
    all('[data-ck="sub"]').forEach(function (e) { e.textContent = sub; });
    all('[data-ck="bar"]').forEach(function (e) { e.style.width = (j.stopping ? 100 : j.total ? Math.min(100, Math.round(100 * j.done / j.total)) : 0) + "%"; });
  }
  function poll() {
    fetch("/api/checks/status", {credentials: "same-origin"}).then(function (r) { return r.ok ? r.json() : null; }).then(function (j) {
      if (j) {
        if (j.running !== wasRunning) { window.location.reload(); return; }
        if (j.running) paint(j);
      }
      window.setTimeout(poll, wasRunning ? 3000 : 20000);
    }).catch(function () { window.setTimeout(poll, 10000); });
  }
  if (state) window.setTimeout(poll, wasRunning ? 3000 : 20000);
})();
