/* Suggestions: Dismiss hides one suggestion for good. Add is a plain link to the Add-company form, prefilled.
   Bulk: tick rows (or Add all), the app tests every link in the background, saves the ones that work, and offers one Undo. */
(function () {
  "use strict";
  var list = document.getElementById("sg");
  if (!list || !window.JA) return;
  var JA = window.JA, MAX = 200;
  var tools = document.getElementById("sgtools"), bar = document.getElementById("sgbar");
  var live = document.getElementById("sglive"), sum = document.getElementById("sgsum"), barlive = document.getElementById("sgbarlive");
  var running = false, undoTimer = null, jobId = "";

  function rows() { return Array.prototype.slice.call(list.querySelectorAll(".sg-row")); }
  function picked() { return rows().filter(function (r) { return r.querySelector("[data-pick]").checked; }); }
  function setAll(on) { rows().forEach(function (r) { r.querySelector("[data-pick]").checked = on; }); refresh(); }
  function each(sel, fn) { document.querySelectorAll(sel).forEach(fn); }

  function refresh() {
    var n = picked().length, all = rows().length;
    each('[data-act="addsel"]', function (b) { if (!running) b.textContent = "Add selected (" + n + ")"; b.disabled = running || !n; });
    each('[data-act="addall"]', function (b) { if (!running) b.textContent = "Add all (" + all + ")"; b.disabled = running || !all; });
    if (bar) bar.querySelector('[data-act="addall"]').hidden = running;
    each('[data-act="all"],[data-act="none"]', function (b) { b.disabled = running; });
    bar.hidden = !(n || running);
    document.body.classList.toggle("sg-baron", !bar.hidden);
    rows().forEach(function (r) {
      r.querySelector("[data-pick]").disabled = running;
      var d = r.querySelector("[data-dismiss]"); if (d) d.disabled = running;
    });
  }
  function emptyIfNone() {
    if (rows().length) return;
    var p = document.createElement("p");
    p.className = "mut empty";
    p.textContent = "No suggestions right now. They show up here after the importer runs.";
    list.replaceWith(p);
    if (tools) tools.hidden = true;
  }
  function plural(n, one, many) { return n + " " + (n === 1 ? one : many); }

  /* ---- one row: Dismiss */
  list.addEventListener("click", function (e) {
    var b = e.target.closest("[data-dismiss]");
    if (!b) return;
    var row = b.closest(".sg-row"), msg = row.querySelector(".sg-msg");
    b.disabled = true;
    JA.post("/api/suggestions/dismiss", {key: row.dataset.key}).then(function (j) {
      if (!j.ok) { b.disabled = false; msg.textContent = JA.words(j); return; }
      row.remove();
      emptyIfNone();
      refresh();
    });
  });
  list.addEventListener("change", refresh);

  /* ---- bulk */
  function showLive(text) {
    live.hidden = !text; live.textContent = text || "";
    barlive.textContent = text || "";
  }
  function liveLine(j) {
    return "Testing " + Math.min(j.tested + 1, j.total) + " of " + j.total + "… " + j.ok + " passed, " +
      j.unreadable + " couldn't be read, " + j.duplicate + " already tracked";
  }
  function start(keys) {
    if (running) return;
    running = true; sum.hidden = true; clearUndo();
    keys = keys.slice(0, MAX);
    each('[data-act="addsel"],[data-act="addall"]', function (b) { b.textContent = "Starting…"; });
    refresh();
    JA.post("/api/suggestions/bulk-add", {keys: keys}).then(function (j) {
      if (!j.ok) { running = false; refresh(); showLive(JA.words(j)); return; }
      jobId = j.id;
      showLive("Testing 1 of " + j.total + "…");
      poll(0);
    });
  }
  function poll(fails) {
    JA.get("/api/suggestions/bulk-status?id=" + encodeURIComponent(jobId)).then(function (j) {
      if (j.http !== 200 || j.state === "none") {
        if (fails < 5) { setTimeout(function () { poll(fails + 1); }, 2000); return; }
        running = false; refresh(); showLive("Lost track of the batch. Reload the page to see what was added.");
        return;
      }
      if (j.state === "running") {
        showLive(liveLine(j));
        each('[data-act="addsel"],[data-act="addall"]', function (b) { b.textContent = "Testing " + Math.min(j.tested + 1, j.total) + " of " + j.total + "\u2026"; });
        setTimeout(function () { poll(0); }, 1000);
        return;
      }
      finish(j);
    });
  }
  function summaryText(j) {
    var t = [];
    t.push(j.added ? "Added " + plural(j.added, "company", "companies") + "." : "Nothing was added.");
    if (j.unreadable) t.push(plural(j.unreadable, "link", "links") + " couldn't be read — add " + (j.unreadable === 1 ? "it" : "them") + " one by one.");
    if (j.duplicate) t.push(j.duplicate + (j.duplicate === 1 ? " was" : " were") + " already on your list.");
    if (j.error) t.push(j.error);
    return t.join(" ");
  }
  function mark(j) {
    rows().forEach(function (r) {
      var res = (j.results || {})[r.dataset.key], msg = r.querySelector(".sg-msg");
      if (res === "added" || res === "duplicate") { r.remove(); return; }
      if (res === "unreadable") {
        r.classList.add("sg-unread");
        r.querySelector("[data-pick]").checked = false;
        msg.textContent = "Couldn't read the link";
      }
    });
  }
  function clearUndo() { if (undoTimer) { clearInterval(undoTimer); undoTimer = null; } }
  function finish(j) {
    running = false;
    mark(j);
    showLive("");
    renderSummary(j);
    emptyIfNone();
    refresh();
  }
  function renderSummary(j) {
    sum.textContent = "";
    sum.hidden = false;
    sum.className = "aresult " + (j.added ? "good" : "warn2");
    var p = document.createElement("p");
    p.textContent = summaryText(j);
    sum.appendChild(p);
    if (j.added && !j.sheet) {
      var q = document.createElement("p");
      q.textContent = "Your company sheet is not a CSV, so it was not changed. They are saved in the app only.";
      sum.appendChild(q);
    }
    clearUndo();
    if (j.added && j.undo_left > 0 && !j.undone) {
      var row = document.createElement("p"), b = document.createElement("button"), left = j.undo_left;
      row.className = "btnrow"; b.type = "button"; b.className = "ghost";
      function label() { b.textContent = "Undo this batch (" + Math.floor(left / 60) + ":" + ("0" + (left % 60)).slice(-2) + ")"; }
      label();
      undoTimer = setInterval(function () { left -= 1; if (left <= 0) { clearUndo(); row.remove(); } else label(); }, 1000);
      b.addEventListener("click", function () {
        b.disabled = true; b.textContent = "Undoing…";
        JA.post("/api/suggestions/bulk-undo", {id: j.id}).then(function (r) {
          if (!r.ok) { b.disabled = false; label(); var m = document.createElement("p"); m.textContent = JA.words(r); sum.appendChild(m); return; }
          try { sessionStorage.setItem("sg-undone", r.message); } catch (e) { /* private mode */ }
          location.reload();
        });
      });
      row.appendChild(b); sum.appendChild(row);
    }
  }

  /* ---- buttons */
  document.addEventListener("click", function (e) {
    var b = e.target.closest("[data-act]");
    if (!b || b.disabled) return;
    var act = b.dataset.act;
    if (act === "all") setAll(true);
    else if (act === "none") setAll(false);
    else if (act === "addsel") start(picked().map(function (r) { return r.dataset.key; }));
    else if (act === "addall") {
      var all = rows().map(function (r) { return r.dataset.key; }), n = all.length;
      var text = n > MAX ? "Test and add the first " + MAX + " of " + n + " suggested companies? Run it again for the rest."
                         : "Test and add all " + n + " suggested companies?";
      JA.confirm(text, "Test and add", "Cancel").then(function (ok) { if (ok) start(all); });
    }
  });

  /* ---- coming back to the page: a batch may still be running, or just have finished */
  var said = null;
  try { said = sessionStorage.getItem("sg-undone"); sessionStorage.removeItem("sg-undone"); } catch (e) { said = null; }
  if (said) { sum.hidden = false; sum.className = "aresult good"; sum.textContent = said; }
  refresh();
  JA.get("/api/suggestions/bulk-status").then(function (j) {
    if (j.http !== 200 || !j.id || running) return;
    jobId = j.id;
    if (j.state === "running") { running = true; refresh(); poll(0); return; }
    if (said) return;
    if (j.undo_left > 0 || j.unreadable > 0) { mark(j); renderSummary(j); emptyIfNone(); refresh(); }
  });
})();
