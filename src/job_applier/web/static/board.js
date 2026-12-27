(function () {
  "use strict";
  var meta = document.querySelector('meta[name="csrf-token"]');
  var csrf = meta ? meta.content : "";
  var PAGE = 50;

  /* Busy state for every button that sends a POST: the button that was just tapped shows aria-busy (dimmed, with its
     data-busy words if it has them) until the request ends. Works for every page without touching their scripts. */
  var lastBtn = null;
  document.addEventListener("click", function (e) {
    lastBtn = e.target instanceof Element ? e.target.closest("button") : null;
    setTimeout(function () { lastBtn = null; }, 0);
  }, true);
  var realFetch = window.fetch;
  window.fetch = function (url, opts) {
    var btn = lastBtn, p = realFetch.apply(this, arguments);
    if (btn && opts && opts.method === "POST") {
      var was = btn.textContent, word = btn.dataset.busy;
      btn.setAttribute("aria-busy", "true");
      if (word) btn.textContent = word;
      var done = function () {
        btn.removeAttribute("aria-busy");
        if (word && btn.textContent === word) btn.textContent = was;
      };
      p.then(done, done);
    }
    return p;
  };

  /* An 8-second toast, optionally with Undo. One at a time. */
  var toastTimer = null;
  function toast(text, undo) {
    var t = $("toast"); if (!t) return;
    $("toasttx").textContent = text;
    var u = $("toastundo"); u.hidden = !undo; u.onclick = function () { clearTimeout(toastTimer); t.hidden = true; if (undo) undo(); };
    t.hidden = false; clearTimeout(toastTimer);
    toastTimer = setTimeout(function () { t.hidden = true; }, 8000);
  }
  window.jaToast = toast;

  function post(path, body) {
    return fetch(path, {method: "POST", credentials: "same-origin",
      headers: {"Content-Type": "application/json", "X-CSRF-Token": csrf}, body: JSON.stringify(body || {})})
      .then(function (r) { return r.json().catch(function () { return {}; }).then(function (j) { j.http = r.status; return j; }); });
  }
  function $(id) { return document.getElementById(id); }
  function say(t) { var m = $("msg"); if (m) m.textContent = t; }
  function show(el, on) { el.hidden = !on; }
  function el(tag, cls, text) { var e = document.createElement(tag); if (cls) e.className = cls; if (text !== undefined) e.textContent = text; return e; }
  var LABEL = {selected: "picked", filling: "filling the form", needs_you: "needs you", needs_human: "needs you", interrupted: "stopped", ready_to_review: "ready to check", submitted: "sent", cancelled: "new"};
  function pillInto(cell, key, msg) {
    cell.textContent = "";
    var s = el("span", "st st-" + key, LABEL[key] || key.replace(/_/g, " ")); cell.appendChild(s);
    if (msg && key !== "new") cell.appendChild(el("small", "msg", msg));
    var li = cell.closest ? cell.closest("li.job") : null;
    if (key === "interrupted" && li) { var b = el("button", "primary js-again", "Resume"); b.type = "button"; b.dataset.ref = li.dataset.ref; cell.appendChild(b); }
  }

  function avatar(company) {
    var w = company.replace(/[^A-Za-z0-9]+/g, " ").trim().split(" ").filter(Boolean), sum = 0, i;
    for (i = 0; i < company.length; i++) sum += company.charCodeAt(i);
    var ini = w.length > 1 ? w[0][0] + w[1][0] : (w[0] || "?").slice(0, 2);
    var a = el("span", "av c" + (sum % 4), ini.toUpperCase()); a.setAttribute("aria-hidden", "true"); return a;
  }

  /* ------------------------------ board ------------------------------ */
  var list = $("board");
  if (list) {
    var chip = "all", scope = "all", shown = PAGE, current = null;
    var filter = $("filter"), go = $("go"), go2 = $("go2"), bar = $("bar"), ds = $("detailsheet");
    var desk = window.matchMedia("(min-width:900px)");
    function rows() { return Array.prototype.slice.call(list.querySelectorAll("li.job")); }
    function picked() { return rows().filter(function (r) { var c = r.querySelector(".pick"); return c && c.checked; }); }
    var gaveOpen = false, dayKey = "";
    var AVAIL = ["new", "failed", "cancelled", "skipped"];  // a role in any other state is already in Applications
    function isHidden(r) { return r.dataset.hidden === "1"; }
    function avail(r) { return AVAIL.indexOf(r.dataset.status) >= 0; }
    function passes(r) {
      if (chip === "hidden" ? !isHidden(r) : isHidden(r)) return false;
      if (chip !== "selected" && chip !== "hidden" && !avail(r)) return false;
      if (dayKey && r.dataset.seen !== dayKey) return false;
      if (chip === "maybe" && r.dataset.gaveup === "1" && !gaveOpen) return false;
      var q = (filter.value || "").toLowerCase().trim();
      var hay = scope === "roles" ? r.dataset.title.toLowerCase() : scope === "companies" ? r.dataset.company
        : scope === "cities" ? r.dataset.loc : r.dataset.text;
      if (q && hay.indexOf(q) < 0) return false;
      var st = r.dataset.status, c = r.querySelector(".pick");
      var mb = r.dataset.maybe === "1";  // Maybe roles show under their own chip (or when picked), never in All
      if (chip === "maybe" ? !mb : (mb && chip !== "selected")) return false;
      if (chip === "new" && r.dataset.new !== "1") return false;
      if (chip === "intern" && r.dataset.intern !== "1") return false;
      if (chip === "stretch" && r.dataset.flags === "0") return false;
      if (chip === "selected" && !(c && c.checked) && avail(r)) return false;
      var co = $("f-company").value; if (co && r.dataset.company !== co) return false;
      var loc = $("f-loc").value.toLowerCase().trim(); if (loc && r.dataset.loc.indexOf(loc) < 0) return false;
      var days = parseInt($("f-posted").value, 10);
      if (days) { var t = Date.parse(r.dataset.iso); if (isNaN(t) || Date.now() - t > days * 864e5) return false; }
      if ($("f-flags").checked && r.dataset.flags === "0") return false;
      return true;
    }
    rows().forEach(function (r, i) { r.dataset.ord = i; });  // the server's order (best match first) breaks every tie
    var sortKey = "rank", sortDir = 1;
    function byOrd(a, b) { return a.dataset.ord - b.dataset.ord; }
    function cmp(a, b) {
      var k = sortKey, x, y;
      if (k === "rank") { var d = parseFloat(b.dataset.rank) - parseFloat(a.dataset.rank) || byOrd(a, b); return sortDir === 1 ? d : -d; }
      if (k === "newest") { x = b.dataset.iso || ""; y = a.dataset.iso || ""; return x < y ? -1 : x > y ? 1 : byOrd(a, b); }
      var f = k === "company" ? "company" : k === "title" ? "title" : k === "loc" ? "loc" : "iso";
      x = (a.dataset[f] || "").toLowerCase(); y = (b.dataset[f] || "").toLowerCase();
      return (x < y ? -1 : x > y ? 1 : byOrd(a, b)) * sortDir;
    }
    var GROUPS = [["Strong", "Best matches", "Strong, score 50 and up"], ["OK", "Worth a look", "OK, score 34 to 49"], ["", "More roles", "Lower score"]];
    var GROUP_N = 3, groupMax = {};
    function render() {
      Array.prototype.forEach.call(list.querySelectorAll("li.group, li.ghead"), function (g) { g.remove(); });
      var all = rows().sort(function (a, b) {
        if ($("group").checked && a.dataset.company !== b.dataset.company) return a.dataset.company < b.dataset.company ? -1 : 1;
        return cmp(a, b);
      });
      var ok = all.filter(passes), n = 0, last = null, counts = {};
      var base = all.filter(function (r) {
        var h = isHidden(r), mb = r.dataset.maybe === "1";
        return chip === "hidden" ? h : chip === "maybe" ? (mb && !h && (gaveOpen || r.dataset.gaveup !== "1")) : chip === "selected" ? !h : (!h && !mb && avail(r));
      }).length;
      chipCounts(all);
      ok.forEach(function (r) { counts[r.dataset.company] = (counts[r.dataset.company] || 0) + 1; });
      all.forEach(function (r) { list.appendChild(r); r.hidden = true; r.classList.toggle("picked", !!(r.querySelector(".pick") || {}).checked); });
      var grouped = sortKey === "rank" && !$("group").checked && chip !== "hidden" && chip !== "maybe" && chip !== "selected";
      var hiddenByLimit = 0;
      if (grouped) {
        GROUPS.forEach(function (g, gi) {
          var mine = ok.filter(function (r) { return (r.dataset.band || "") === g[0] || (g[0] === "" && r.dataset.band !== "Strong" && r.dataset.band !== "OK"); });
          if (!mine.length) return;
          var lim = groupMax[gi] === undefined ? GROUP_N : groupMax[gi];
          var h = el("li", "ghead"); var t = el("b", "", g[1]); h.appendChild(t); h.appendChild(el("span", "gnote", g[2]));
          if (mine.length > lim) { var b = el("button", "textbtn gall", "Show all " + mine.length); b.type = "button"; b.dataset.g = gi; h.appendChild(b); }
          list.insertBefore(h, mine[0]);
          mine.forEach(function (r, i) { if (i < lim) { r.hidden = false; n++; } else hiddenByLimit++; });
        });
      } else {
        ok.forEach(function (r) {
          if (n >= shown) { hiddenByLimit++; return; }
          if ($("group").checked && r.dataset.company !== last) {
            last = r.dataset.company;
            var g = el("li", "group", r.dataset.cname + " (" + counts[last] + ")");
            g.dataset.company = last; list.insertBefore(g, r);
          }
          r.hidden = false; n++;
        });
      }
      $("total").textContent = ok.length ? "Showing " + n + " of " + ok.length + (ok.length !== base ? " matching (" + base + " in this list)" : "") : "";
      var gw = $("gavewrap");
      if (gw) { var gn = all.filter(function (r) { return r.dataset.gaveup === "1" && !isHidden(r); }).length; gw.hidden = chip !== "maybe" || gn === 0; $("gaven").textContent = gn; }
      var sm = $("showmore"); show(sm, hiddenByLimit > 0); sm.textContent = "Show " + hiddenByLimit + " more";
      show($("empty"), ok.length === 0);
      var p = picked().length;
      show(bar, p > 0);
      var empty = $("empty"); if (empty && empty.dataset.none !== "1") empty.textContent = dayKey ? "No roles were first seen that day." : "No roles match."; $("selcount").textContent = p + " picked"; go.textContent = "Tailor & apply " + p + " picked";
      syncDetail(ok);
    }
    function setN(k, n) { var e = document.querySelector('[data-n="' + k + '"]'); if (e) e.textContent = n; }
    function chipCounts(all) {
      var live = all.filter(function (r) { return !isHidden(r) && r.dataset.maybe !== "1" && avail(r); });
      setN("all", live.length); setN("new", live.filter(function (r) { return r.dataset.new === "1"; }).length);
      setN("intern", live.filter(function (r) { return r.dataset.intern === "1"; }).length);
      setN("selected", all.filter(function (r) { return !isHidden(r) && !avail(r); }).length);
      setN("maybe", all.filter(function (r) { return r.dataset.maybe === "1" && r.dataset.gaveup !== "1" && !isHidden(r); }).length);
      var hn = all.filter(isHidden).length; setN("hidden", hn);
      var hc = document.querySelector('.chip[data-chip="hidden"]'); if (hc) { hc.hidden = hn === 0; if (hn === 0 && chip === "hidden") { chip = "all"; setChip("all"); } }
      var rc = $("rolecount"); if (rc) rc.textContent = live.length;
    }
    function fill(id, t) { $(id).textContent = t; }
    function showDetail(r) {
      current = r;
      rows().forEach(function (x) { x.classList.toggle("cur", x === r && desk.matches); });
      if (!r) { fill("d-title", "Nothing to show"); fill("d-co", ""); $("d-tags").textContent = ""; ["d-why", "d-rank", "d-score", "d-apply", "d-status"].forEach(function (i) { fill(i, ""); });
        $("d-open").hidden = true; $("d-select").hidden = true; $("d-hide").hidden = true; return; }
      fill("d-title", r.dataset.title); fill("d-co", r.dataset.cname + " \u00b7 " + (r.dataset.place || ""));
      var t = $("d-tags"); t.textContent = "";
      var sc = parseInt(r.dataset.rank, 10);
      if (r.dataset.band && sc >= 0) { var bt = el("span", "bandtag b-" + r.dataset.band.toLowerCase()); bt.appendChild(el("i")); bt.appendChild(document.createTextNode(r.dataset.band + " \u00b7 " + sc)); t.appendChild(bt); }
      if (r.dataset.years) t.appendChild(el("span", "tag", r.dataset.years));
      if (r.dataset.posted) t.appendChild(el("span", "tag", "Posted " + r.dataset.posted));
      if (r.dataset.marked === "1") t.appendChild(el("span", "tag", "Marked company"));
      if (r.dataset.intern === "1") t.appendChild(el("span", "tag", "Internship"));
      if (r.dataset.flaglist) r.dataset.flaglist.split(" \u00b7 ").forEach(function (f) { t.appendChild(el("span", "tag", f)); });
      fill("d-why", r.dataset.why);
      var rk = r.dataset.whyfull || r.dataset.whyrank;
      fill("d-rank", rk ? (r.dataset.whyrank && r.dataset.whyrank !== rk ? r.dataset.whyrank + ". " : "") + rk : "");
      fill("d-score", r.dataset.band && sc >= 0 ? "Score " + sc + " out of 100. Strong is 50 and up. OK is 34 to 49." : "");
      $("d-rank-t").hidden = $("d-rank").hidden = !rk;
      var hb = $("d-hide"), hid = isHidden(r); hb.hidden = !hid && r.dataset.pickable !== "1";
      hb.textContent = hid ? "Unhide" : "Hide"; hb.dataset.busy = hid ? "Unhiding..." : "Hiding..."; fill("d-apply", r.dataset.apply || "Not stated");
      fill("d-status", !avail(r) ? "Already in Applications: " + (LABEL[r.dataset.status] || r.dataset.status) : "");
      var a = $("d-open"); a.hidden = !r.dataset.url; if (r.dataset.url) a.href = r.dataset.url;
      var c = r.querySelector(".pick"), sb = $("d-select"); sb.hidden = !c || c.disabled || hid;
      var on = !!(c && c.checked); sb.textContent = on ? "\u2713 Picked" : "Pick this role"; sb.setAttribute("aria-pressed", on ? "true" : "false");
    }
    function syncDetail(ok) {
      if (!desk.matches) { if (current) showDetail(current); return; }
      if (!current || current.hidden) showDetail(ok.filter(function (r) { return !r.hidden; })[0] || null);
      else showDetail(current);
    }
    function closeSheets() {
      Array.prototype.forEach.call(document.querySelectorAll(".sheet"), function (s) { if (s === ds) s.classList.remove("open"); else show(s, false); });
    }
    desk.addEventListener("change", function () { closeSheets(); render(); });
    function reset() { shown = PAGE; groupMax = {}; render(); }
    filter.addEventListener("input", reset);
    function setChip(k) {
      chip = k;
      Array.prototype.forEach.call(document.querySelectorAll(".chip[data-chip]"), function (o) {
        o.classList.toggle("on", o.dataset.chip === k); o.setAttribute("aria-pressed", o.dataset.chip === k ? "true" : "false"); });
      reset();
    }
    Array.prototype.forEach.call(document.querySelectorAll(".chip[data-chip]"), function (c) {
      c.addEventListener("click", function () { setChip(c.dataset.chip); if (c.closest("#moresheet")) show($("moresheet"), false); });
    });
    Array.prototype.forEach.call(document.querySelectorAll("[data-chip-link]"), function (a) {
      a.addEventListener("click", function (e) { e.preventDefault(); setChip(a.dataset.chipLink); var sec = $("roles"); if (sec && sec.scrollIntoView) sec.scrollIntoView({behavior: "smooth", block: "start"}); });
    });
    Array.prototype.forEach.call(document.querySelectorAll(".chip[data-scope]"), function (c) {
      c.addEventListener("click", function () {
        scope = c.dataset.scope;
        Array.prototype.forEach.call(document.querySelectorAll(".chip[data-scope]"), function (o) {
          o.classList.toggle("on", o === c); o.setAttribute("aria-pressed", o === c ? "true" : "false"); });
        reset();
      });
    });
    function setSort(k) { sortKey = k; sortDir = 1; groupMax = {}; $("f-sort").value = k; reset(); }
    ["f-company", "f-loc", "f-posted", "f-flags", "group"].forEach(function (id) { $(id).addEventListener("change", reset); });
    $("f-loc").addEventListener("input", reset);
    $("f-sort").addEventListener("change", function () { setSort($("f-sort").value); });
    list.addEventListener("click", function (e) {
      var b = e.target.closest(".gall"); if (!b) return;
      groupMax[b.dataset.g] = Infinity; render();
    });
    // the day filter: a bar or a calendar cell lists the roles first seen that day
    var dayline = $("dayline");
    function setDay(k) {
      dayKey = k || ""; shown = PAGE; groupMax = {};
      Array.prototype.forEach.call(document.querySelectorAll("[data-day]"), function (b) { b.classList.toggle("sel", !!k && b.dataset.day === k); b.setAttribute("aria-pressed", !!k && b.dataset.day === k ? "true" : "false"); });
      render();
      if (!dayline) return;
      dayline.hidden = !k;
      if (k) {
        var d = new Date(k + "T12:00:00"), n = rows().filter(function (r) { return passes(r); }).length;
        $("daytext").textContent = "Showing " + d.toLocaleDateString("en-CA", {month: "short", day: "numeric"}) + " \u00b7 " + n + " new " + (n === 1 ? "role" : "roles");
        var sec = $("roles"); if (sec && sec.scrollIntoView) sec.scrollIntoView({behavior: "smooth", block: "start"});
      }
    }
    Array.prototype.forEach.call(document.querySelectorAll("[data-day]"), function (b) {
      b.addEventListener("click", function () { setDay(dayKey === b.dataset.day ? "" : b.dataset.day); });
    });
    if ($("dayclear")) $("dayclear").addEventListener("click", function () { setDay(""); });
    $("sortrow").addEventListener("click", function (e) {
      var k = e.target.dataset && e.target.dataset.sort; if (!k) return;
      sortDir = (sortKey === k) ? -sortDir : 1; sortKey = k; reset();
    });
    var gb = $("gavebtn");
    if (gb) gb.addEventListener("click", function () {
      gaveOpen = !gaveOpen; gb.setAttribute("aria-expanded", gaveOpen ? "true" : "false"); render();
    });
    // Hide / Unhide: lasting (kept on the server), with an Undo toast for 8 seconds
    function setHidden(r, on) {
      r.dataset.hidden = on ? "1" : "0";
      var c = r.querySelector(".pick");
      if (c) { c.checked = false; c.disabled = on || r.dataset.pickable !== "1"; }
    }
    function hideRole(r, on) {
      post(on ? "/api/hide" : "/api/unhide", {refs: [r.dataset.ref]}).then(function (j) {
        if (j.http !== 200 || (j.refused || []).length) { toast((j.refused && j.refused[0] && j.refused[0].message) || "That didn't work. Nothing changed."); return; }
        setHidden(r, on); if (current === r && on) current = null; render();
        toast(on ? "Hidden. It stays hidden after each check." : "Back on the board.", function () {
          post(on ? "/api/unhide" : "/api/hide", {refs: [r.dataset.ref]}).then(function (k) {
            if (k.http === 200) { setHidden(r, !on); render(); }
          });
        });
      });
    }
    $("d-hide").addEventListener("click", function () {
      if (!current) return;
      var r = current; if (!desk.matches) ds.classList.remove("open");
      hideRole(r, !isHidden(r));
    });
    list.addEventListener("click", function (e) {
      var b = e.target.closest(".unhide"); if (!b) return;
      e.stopPropagation(); hideRole(b.closest("li.job"), false);
    }, true);
    $("showmore").addEventListener("click", function () {
      shown += PAGE; [0, 1, 2].forEach(function (i) { groupMax[i] = (groupMax[i] === undefined ? GROUP_N : groupMax[i]) + PAGE; }); render();
    });
    $("openmore").addEventListener("click", function () { show($("moresheet"), true); });
    list.addEventListener("change", function (e) {
      if (!e.target.classList.contains("pick")) return;
      var r = e.target.closest("li.job");
      if (e.target.checked && r && r.dataset.maybe === "1") {
        var box = e.target;
        window.JA.confirm("The rules couldn't confirm this yet (" + (r.dataset.maybewhy || "not confirmed yet").toLowerCase() + "). Tailor and apply anyway?",
          "Tailor anyway", "Not now").then(function (yes) { if (!yes) box.checked = false; render(); });
      }
      render();
    });
    $("selnone").addEventListener("click", function () { rows().forEach(function (r) { var c = r.querySelector(".pick"); if (c) c.checked = false; }); render(); });
    Array.prototype.forEach.call(document.querySelectorAll(".js-close"), function (b) { b.addEventListener("click", closeSheets); });
    // details: a panel beside the list on a wide screen, a bottom sheet on a phone
    list.addEventListener("click", function (e) {
      if (e.target.closest(".pickarea") || e.target.closest("a") || e.target.closest(".unhide")) return;
      var r = e.target.closest("li.job"); if (!r) return;
      showDetail(r);
      if (!desk.matches) ds.classList.add("open");
    });
    $("d-select").addEventListener("click", function () {
      var c = current && current.querySelector(".pick");
      if (c) { c.checked = !c.checked; c.dispatchEvent(new Event("change", {bubbles: true})); }
      if (!desk.matches) ds.classList.remove("open");
    });
    // confirm and start
    function confirmStart() {
      var ul = $("c-list"); ul.textContent = "";
      picked().forEach(function (r) { ul.appendChild(el("li", "", r.dataset.cname + ": " + r.dataset.title)); });
      $("c-head").textContent = "Tailor & apply " + picked().length + " picked";
      say(""); show($("confirmsheet"), true);
    }
    go.addEventListener("click", confirmStart);
    if (go2) go2.addEventListener("click", confirmStart);
    $("c-start").addEventListener("click", function () {
      var rs = picked(), refs = rs.map(function (r) { return r.dataset.ref; });
      $("c-start").disabled = true;
      var force = rs.filter(function (r) { return r.dataset.maybe === "1"; }).map(function (r) { return r.dataset.ref; });  // each was confirmed when ticked
      post("/api/start", {refs: refs, force: force}).then(function (j) {
        $("c-start").disabled = false;
        var bad = {}; (j.refused || []).forEach(function (x) { bad[x.ref] = x.message; });
        rs.forEach(function (r) { var c = r.querySelector(".pick"); if (!bad[r.dataset.ref] && c) c.checked = false; });
        if (j.http !== 200) { say("That didn't work. Nothing was started. Try again."); return; }
        var t = (j.accepted || []).length + " started";
        if ((j.refused || []).length) t += "; " + j.refused.length + " refused: " + j.refused[0].message;
        if (j.note) t += ". " + j.note;
        say(t); poll(); render();
        if (!(j.refused || []).length) setTimeout(function () { show($("confirmsheet"), false); }, 1200);
      });
    });
    window.jaRender = render;
    render();
  }

  /* ------------------------------ polling ------------------------------ */
  function poll() {
    if (list) {
      fetch("/api/status", {credentials: "same-origin"}).then(function (r) { return r.ok ? r.json() : null; }).then(function (j) {
        if (!j) return;
        var changed = false;
        Array.prototype.forEach.call(list.querySelectorAll("li.job"), function (li) {
          var s = j.status[li.dataset.ref], key = s ? s[0] : "new";
          if (li.dataset.status !== key) changed = true;
          li.dataset.status = key;
          var c = li.querySelector(".pick");
          if (c) { var ok = ["new", "failed", "skipped", "needs_you", "interrupted", "cancelled"].indexOf(key) >= 0; c.disabled = !ok; if (!ok) c.checked = false; }
          pillInto(li.querySelector(".stcell"), key, s ? s[1] : "");
        });
        if (changed && window.jaRender) window.jaRender();
      }).catch(function () {});
    }
  }
  if (list) setInterval(poll, 5000);
  document.addEventListener("ja:refresh", poll);

  /* ------------------------------ queue cancel, needs-you signals ------------------------------ */
  document.addEventListener("click", function (e) {
    var t = e.target;
    if (!(t instanceof HTMLElement)) return;
    if (t.classList.contains("js-cancel")) {
      post("/api/unselect", {refs: [t.dataset.ref]}).then(function () { poll(); document.dispatchEvent(new Event("ja:apps")); });
    } else if (t.classList.contains("js-signal")) {
      post("/api/" + t.dataset.act, {ref: t.dataset.ref}).then(function (j) { say(j.message || (j.ok ? "Sent." : "Failed.")); if (j.go) location.href = j.go; });
    }
  });

  /* Navigation feedback: a click on a nav/tab link shows a top bar and dims <main> at once (a slow page gives no
     other sign in the standalone app). Cleared on pageshow so a bfcache back navigation never sticks. */
  function navBusy(on) {
    document.documentElement.classList.toggle("navbusy", on);
  }
  document.addEventListener("click", function (e) {
    if (e.defaultPrevented || e.button || e.metaKey || e.ctrlKey || e.shiftKey || e.altKey) return;
    var t = e.target instanceof Element ? e.target.closest("a[href]") : null;
    if (!t || t.target === "_blank" || t.getAttribute("aria-current") === "page" || t.hasAttribute("download")) return;
    var h = t.getAttribute("href") || "";
    if (h.charAt(0) !== "/" || h.slice(0, 2) === "//" || h.indexOf("#") === 0) return;  // same-origin paths only
    if (h.indexOf("#") > 0 && h.split("#")[0] === location.pathname) return;  // an anchor on this page
    navBusy(true);
    setTimeout(function () { navBusy(false); }, 15000);  // never stick if the navigation was cancelled
  });
  var mt = $("moretab"), mm = $("moremenu");
  if (mt && mm) {
    mt.addEventListener("click", function () { mm.hidden = false; var a = mm.querySelector("a"); if (a) a.focus(); });
    mm.addEventListener("click", function (e) { if (e.target === mm || e.target.closest(".js-closemore")) { mm.hidden = true; mt.focus(); }
      else if (e.target.closest("[data-open-checks]")) { mm.hidden = true; } });
    document.addEventListener("keydown", function (e) { if (e.key === "Escape" && !mm.hidden) { mm.hidden = true; mt.focus(); } });
  }
  window.addEventListener("pageshow", function () { navBusy(false); });
})();
