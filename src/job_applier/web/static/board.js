(function () {
  "use strict";
  var meta = document.querySelector('meta[name="csrf-token"]');
  var csrf = meta ? meta.content : "";
  var PAGE = 50;

  function post(path, body) {
    return fetch(path, {method: "POST", credentials: "same-origin",
      headers: {"Content-Type": "application/json", "X-CSRF-Token": csrf}, body: JSON.stringify(body || {})})
      .then(function (r) { return r.json().catch(function () { return {}; }).then(function (j) { j.http = r.status; return j; }); });
  }
  function $(id) { return document.getElementById(id); }
  function say(t) { var m = $("msg"); if (m) m.textContent = t; }
  function show(el, on) { el.hidden = !on; }
  function el(tag, cls, text) { var e = document.createElement(tag); if (cls) e.className = cls; if (text !== undefined) e.textContent = text; return e; }
  var LABEL = {needs_you: "needs you", needs_human: "needs you", ready_to_review: "ready to review", cancelled: "new"};
  function pillInto(cell, key, msg) {
    cell.textContent = "";
    var s = el("span", "st st-" + key, LABEL[key] || key.replace(/_/g, " ")); cell.appendChild(s);
    if (msg && key !== "new") cell.appendChild(el("small", "msg", msg));
  }

  /* ------------------------------ board ------------------------------ */
  var list = $("board");
  if (list) {
    var chip = "all", shown = PAGE, current = null;
    var filter = $("filter"), go = $("go"), bar = $("bar");
    function rows() { return Array.prototype.slice.call(list.querySelectorAll("li.job")); }
    function picked() { return rows().filter(function (r) { var c = r.querySelector(".pick"); return c && c.checked; }); }
    function passes(r) {
      var q = (filter.value || "").toLowerCase().trim();
      if (q && r.dataset.text.indexOf(q) < 0) return false;
      var st = r.dataset.status, c = r.querySelector(".pick");
      if (chip === "new" && r.dataset.new !== "1") return false;
      if (chip === "unselected" && (st !== "new" || (c && c.checked))) return false;
      if (chip === "selected" && !(c && c.checked) && st !== "selected") return false;
      var co = $("f-company").value; if (co && r.dataset.company !== co) return false;
      var loc = $("f-loc").value.toLowerCase().trim(); if (loc && r.dataset.loc.indexOf(loc) < 0) return false;
      var days = parseInt($("f-posted").value, 10);
      if (days) { var t = Date.parse(r.dataset.iso); if (isNaN(t) || Date.now() - t > days * 864e5) return false; }
      if ($("f-flags").checked && r.dataset.flags === "0") return false;
      return true;
    }
    var sortKey = "newest", sortDir = 1;
    function cmp(a, b) {
      var k = sortKey, x, y;
      if (k === "newest") { x = b.dataset.iso || ""; y = a.dataset.iso || ""; return x < y ? -1 : x > y ? 1 : 0; }
      if (k === "pct") return (parseFloat(b.dataset.pct) - parseFloat(a.dataset.pct)) * sortDir;
      var f = k === "company" ? "company" : k === "title" ? "title" : k === "loc" ? "loc" : "iso";
      x = (a.dataset[f] || "").toLowerCase(); y = (b.dataset[f] || "").toLowerCase();
      return (x < y ? -1 : x > y ? 1 : 0) * sortDir;
    }
    function render() {
      Array.prototype.forEach.call(list.querySelectorAll("li.group"), function (g) { g.remove(); });
      var all = rows().sort(function (a, b) {
        if ($("group").checked && a.dataset.company !== b.dataset.company) return a.dataset.company < b.dataset.company ? -1 : 1;
        return cmp(a, b);
      });
      var ok = all.filter(passes), n = 0, last = null, counts = {};
      ok.forEach(function (r) { counts[r.dataset.company] = (counts[r.dataset.company] || 0) + 1; });
      all.forEach(function (r) { list.appendChild(r); r.hidden = true; r.classList.toggle("picked", !!(r.querySelector(".pick") || {}).checked); });
      ok.forEach(function (r) {
        if (n >= shown) return;
        if ($("group").checked && r.dataset.company !== last) {
          last = r.dataset.company;
          var g = el("li", "group", r.dataset.cname + " (" + counts[last] + ")");
          g.dataset.company = last; list.insertBefore(g, r);
        }
        r.hidden = false; n++;
      });
      $("total").textContent = "Showing " + n + " of " + ok.length + " matching (" + all.length + " roles in total)";
      show($("showmore"), ok.length > n); show($("empty"), ok.length === 0);
      var p = picked().length;
      show(bar, p > 0); $("selcount").textContent = p + " selected"; go.textContent = "Tailor & apply " + p;
    }
    function reset() { shown = PAGE; render(); }
    filter.addEventListener("input", reset);
    Array.prototype.forEach.call(document.querySelectorAll(".chip[data-chip]"), function (c) {
      c.addEventListener("click", function () {
        chip = c.dataset.chip;
        Array.prototype.forEach.call(document.querySelectorAll(".chip[data-chip]"), function (o) { o.classList.toggle("on", o === c); });
        reset();
      });
    });
    ["f-company", "f-loc", "f-posted", "f-flags", "group"].forEach(function (id) { $(id).addEventListener("change", reset); });
    $("f-loc").addEventListener("input", reset);
    $("f-sort").addEventListener("change", function () { sortKey = $("f-sort").value; sortDir = 1; reset(); });
    $("sortrow").addEventListener("click", function (e) {
      var k = e.target.dataset && e.target.dataset.sort; if (!k) return;
      sortDir = (sortKey === k) ? -sortDir : 1; sortKey = k; reset();
    });
    $("showmore").addEventListener("click", function () { shown += PAGE; render(); });
    $("openmore").addEventListener("click", function () { show($("moresheet"), true); });
    list.addEventListener("change", function (e) { if (e.target.classList.contains("pick")) render(); });
    $("selnone").addEventListener("click", function () { rows().forEach(function (r) { var c = r.querySelector(".pick"); if (c) c.checked = false; }); render(); });
    Array.prototype.forEach.call(document.querySelectorAll(".js-close"), function (b) {
      b.addEventListener("click", function () { Array.prototype.forEach.call(document.querySelectorAll(".sheet"), function (s) { show(s, false); }); });
    });
    // details sheet
    list.addEventListener("click", function (e) {
      if (!e.target.classList.contains("js-details")) return;
      var r = e.target.closest("li.job"); current = r;
      $("d-title").textContent = r.dataset.title; $("d-co").textContent = r.dataset.cname;
      $("d-meta").textContent = r.dataset.meta; $("d-status").textContent = "Status: " + (LABEL[r.dataset.status] || r.dataset.status);
      var a = $("d-open"); a.hidden = !r.dataset.url; if (r.dataset.url) a.href = r.dataset.url;
      var c = r.querySelector(".pick"); $("d-select").hidden = !c || c.disabled;
      $("d-select").textContent = c && c.checked ? "Unselect" : "Select";
      show($("detailsheet"), true);
    });
    $("d-select").addEventListener("click", function () {
      var c = current && current.querySelector(".pick"); if (c) { c.checked = !c.checked; render(); }
      show($("detailsheet"), false);
    });
    // confirm and start
    go.addEventListener("click", function () {
      var ul = $("c-list"); ul.textContent = "";
      picked().forEach(function (r) { ul.appendChild(el("li", "", r.dataset.cname + ": " + r.dataset.title)); });
      $("c-head").textContent = "Tailor & apply " + picked().length;
      say(""); show($("confirmsheet"), true);
    });
    $("c-start").addEventListener("click", function () {
      var rs = picked(), refs = rs.map(function (r) { return r.dataset.ref; });
      $("c-start").disabled = true;
      post("/api/start", {refs: refs}).then(function (j) {
        $("c-start").disabled = false;
        var bad = {}; (j.refused || []).forEach(function (x) { bad[x.ref] = x.message; });
        rs.forEach(function (r) { var c = r.querySelector(".pick"); if (!bad[r.dataset.ref] && c) c.checked = false; });
        if (j.http !== 200) { say("Failed (" + j.http + ")"); return; }
        var t = (j.accepted || []).length + " started";
        if ((j.refused || []).length) t += "; " + j.refused.length + " refused: " + j.refused[0].message;
        if (j.note) t += ". " + j.note;
        say(t); poll(); render();
        if (!(j.refused || []).length) setTimeout(function () { show($("confirmsheet"), false); }, 1200);
      });
    });
    render();
  }

  /* ------------------------------ polling ------------------------------ */
  function poll() {
    if (list) {
      fetch("/api/status", {credentials: "same-origin"}).then(function (r) { return r.ok ? r.json() : null; }).then(function (j) {
        if (!j) return;
        Array.prototype.forEach.call(list.querySelectorAll("li.job"), function (li) {
          var s = j.status[li.dataset.ref], key = s ? s[0] : "new";
          li.dataset.status = key;
          var c = li.querySelector(".pick");
          if (c) { var ok = ["new", "failed", "skipped", "needs_you", "cancelled"].indexOf(key) >= 0; c.disabled = !ok; if (!ok) c.checked = false; }
          pillInto(li.querySelector(".stcell"), key, s ? s[1] : "");
        });
      }).catch(function () {});
    }
    var q = $("queue");
    if (q) {
      fetch("/api/queue", {credentials: "same-origin"}).then(function (r) { return r.ok ? r.json() : null; }).then(function (j) {
        if (!j) return;
        var STEPS = ["selected", "tailoring", "filling", "needs_you", "ready_to_review", "submitted"];
        var NAMES = ["Selected", "Tailoring", "Filling", "Waiting for you", "Ready to review", "Submitted"];
        q.textContent = "";
        show($("qempty"), j.rows.length === 0);
        j.rows.forEach(function (r) {
          var li = el("li", "card"); li.dataset.ref = r.ref;
          var top = el("div"); top.appendChild(el("span", "co", r.company + " ")); pillInto(top.appendChild(el("span")), r.status, "");
          li.appendChild(top); li.appendChild(el("b", "", r.title));
          var ol = el("ol", "steps"), at = STEPS.indexOf(r.status);
          NAMES.forEach(function (n, i) { ol.appendChild(el("li", i < at ? "done" : i === at ? "now" : "", n)); });
          li.appendChild(ol); li.appendChild(el("span", "mut small", r.message || ""));
          var d = el("div");
          if (r.status === "needs_you") { var a = el("a", "btn", "Open"); a.href = "/live/" + r.ref; d.appendChild(a); }
          if (r.status === "selected") { var b = el("button", "js-cancel", "Cancel"); b.type = "button"; b.dataset.ref = r.ref; d.appendChild(b); }
          li.appendChild(d); q.appendChild(li);
        });
      }).catch(function () {});
    }
  }
  if (list || $("queue")) setInterval(poll, 5000);

  /* ------------------------------ queue cancel, needs-you signals ------------------------------ */
  document.addEventListener("click", function (e) {
    var t = e.target;
    if (!(t instanceof HTMLElement)) return;
    if (t.classList.contains("js-cancel")) {
      post("/api/unselect", {refs: [t.dataset.ref]}).then(poll);
    } else if (t.classList.contains("js-signal")) {
      post("/api/" + t.dataset.act, {ref: t.dataset.ref}).then(function (j) { say(j.message || (j.ok ? "Sent." : "Failed.")); });
    }
  });
})();
