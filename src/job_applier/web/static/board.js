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
  var LABEL = {needs_you: "needs you", needs_human: "needs you", interrupted: "stopped", ready_to_review: "ready to review", cancelled: "new"};
  function pillInto(cell, key, msg) {
    cell.textContent = "";
    var s = el("span", "st st-" + key, LABEL[key] || key.replace(/_/g, " ")); cell.appendChild(s);
    if (msg && key !== "new") cell.appendChild(el("small", "msg", msg));
    var li = cell.closest ? cell.closest("li.job") : null;
    if (key === "interrupted" && li) { var b = el("button", "primary js-again", "Start again"); b.type = "button"; b.dataset.ref = li.dataset.ref; cell.appendChild(b); }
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
    var gaveOpen = false;
    function isHidden(r) { return r.dataset.hidden === "1"; }
    function passes(r) {
      if (chip === "hidden" ? !isHidden(r) : isHidden(r)) return false;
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
      if (chip === "unselected" && (st !== "new" || (c && c.checked))) return false;
      if (chip === "selected" && !(c && c.checked) && st !== "selected") return false;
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
    function render() {
      Array.prototype.forEach.call(list.querySelectorAll("li.group"), function (g) { g.remove(); });
      var all = rows().sort(function (a, b) {
        if ($("group").checked && a.dataset.company !== b.dataset.company) return a.dataset.company < b.dataset.company ? -1 : 1;
        return cmp(a, b);
      });
      var ok = all.filter(passes), n = 0, last = null, counts = {};
      // "of N in total" counts only the roles in the same pool as the chip (Maybe, Hidden or the live roles), never a mix
      var base = all.filter(function (r) {
        var h = isHidden(r), mb = r.dataset.maybe === "1";
        return chip === "hidden" ? h : chip === "maybe" ? (mb && !h && (gaveOpen || r.dataset.gaveup !== "1")) : (!h && !mb);
      }).length;
      chipCounts(all);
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
      $("total").textContent = "Showing " + n + " of " + ok.length + (ok.length !== base ? " matching (" + base + " in this list)" : "");
      var gw = $("gavewrap");
      if (gw) { var gn = all.filter(function (r) { return r.dataset.gaveup === "1" && !isHidden(r); }).length; gw.hidden = chip !== "maybe" || gn === 0; $("gaven").textContent = gn; }
      show($("showmore"), ok.length > n); show($("empty"), ok.length === 0);
      var p = picked().length;
      show(bar, p > 0);
      var empty = $("empty"); if (empty && empty.dataset.none !== "1") empty.textContent = "No roles match."; $("selcount").textContent = p + " selected"; go.textContent = "Tailor & apply " + p;
      if (go2) { go2.textContent = "Tailor & apply " + p + " selected"; go2.disabled = p === 0; }
      syncDetail(ok);
    }
    function setN(k, n) { var e = document.querySelector('[data-n="' + k + '"]'); if (e) e.textContent = n; }
    function chipCounts(all) {
      var live = all.filter(function (r) { return !isHidden(r) && r.dataset.maybe !== "1"; });
      setN("all", live.length); setN("new", live.filter(function (r) { return r.dataset.new === "1"; }).length);
      setN("intern", live.filter(function (r) { return r.dataset.intern === "1"; }).length);
      setN("selected", all.filter(function (r) { var c = r.querySelector(".pick"); return c && c.checked; }).length);
      setN("maybe", all.filter(function (r) { return r.dataset.maybe === "1" && r.dataset.gaveup !== "1" && !isHidden(r); }).length);
      var hn = all.filter(isHidden).length; setN("hidden", hn);
      var hc = document.querySelector('.chip[data-chip="hidden"]'); if (hc) { hc.hidden = hn === 0; if (hn === 0 && chip === "hidden") { chip = "all"; setChip("all"); } }
      $("rolecount").textContent = live.length;
    }
    function fill(id, t) { $(id).textContent = t; }
    function showDetail(r) {
      current = r;
      rows().forEach(function (x) { x.classList.toggle("cur", x === r && desk.matches); });
      if (!r) { fill("d-title", "Nothing to show"); fill("d-co", ""); $("d-tags").textContent = ""; ["d-posted", "d-exp", "d-why", "d-rank", "d-apply", "d-status"].forEach(function (i) { fill(i, ""); });
        $("d-open").hidden = true; $("d-select").hidden = true; $("d-hide").hidden = true; return; }
      fill("d-title", r.dataset.title); fill("d-co", r.dataset.cname);
      var t = $("d-tags"); t.textContent = "";
      if (r.dataset.intern === "1") t.appendChild(el("span", "tag", "Internship"));  // flaglist never repeats it
      if (r.dataset.years) t.appendChild(el("span", "tag", r.dataset.years));
      if (r.dataset.flaglist) r.dataset.flaglist.split(" · ").forEach(function (f) { t.appendChild(el("span", "tag", f)); });
      t.appendChild(el("span", "tag o", r.dataset.place));
      fill("d-posted", r.dataset.posted || "Not stated"); fill("d-exp", r.dataset.years || "Not stated");
      fill("d-why", r.dataset.why);
      var rk = r.dataset.whyfull || r.dataset.whyrank;
      fill("d-rank", rk ? (r.dataset.band ? r.dataset.band + ": " : "") + (r.dataset.whyrank && r.dataset.whyrank !== rk ? r.dataset.whyrank + ". " : "") + rk : "");
      $("d-rank-t").hidden = $("d-rank").hidden = !rk;
      var hb = $("d-hide"), hid = isHidden(r); hb.hidden = !hid && r.dataset.pickable !== "1";
      hb.textContent = hid ? "Unhide" : "Hide"; hb.dataset.busy = hid ? "Unhiding..." : "Hiding..."; fill("d-apply", r.dataset.apply || "Not stated");
      fill("d-status", r.dataset.status !== "new" ? "Status: " + (LABEL[r.dataset.status] || r.dataset.status) : "");
      var a = $("d-open"); a.hidden = !r.dataset.url; if (r.dataset.url) a.href = r.dataset.url;
      var c = r.querySelector(".pick"), sb = $("d-select"); sb.hidden = !c || c.disabled || hid;
      var on = !!(c && c.checked); sb.textContent = on ? "\u2713 Selected" : "Select"; sb.setAttribute("aria-pressed", on ? "true" : "false");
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
    function reset() { shown = PAGE; render(); }
    filter.addEventListener("input", reset);
    function setChip(k) {
      chip = k;
      Array.prototype.forEach.call(document.querySelectorAll(".chip[data-chip]"), function (o) {
        o.classList.toggle("on", o.dataset.chip === k); o.setAttribute("aria-pressed", o.dataset.chip === k ? "true" : "false"); });
      reset();
    }
    Array.prototype.forEach.call(document.querySelectorAll(".chip[data-chip]"), function (c) {
      c.addEventListener("click", function () { setChip(c.dataset.chip); });
    });
    Array.prototype.forEach.call(document.querySelectorAll("[data-chip-link]"), function (a) {
      a.addEventListener("click", function () { setChip(a.dataset.chipLink); });
    });
    Array.prototype.forEach.call(document.querySelectorAll(".chip[data-scope]"), function (c) {
      c.addEventListener("click", function () {
        scope = c.dataset.scope;
        Array.prototype.forEach.call(document.querySelectorAll(".chip[data-scope]"), function (o) {
          o.classList.toggle("on", o === c); o.setAttribute("aria-pressed", o === c ? "true" : "false"); });
        reset();
      });
    });
    var SORTS = [["rank", "Best match"], ["newest", "Newest first"], ["company", "Company A\u2013Z"]];
    function setSort(k) {
      sortKey = k; sortDir = 1; $("f-sort").value = k;
      var n = SORTS.filter(function (x) { return x[0] === k; })[0];
      $("sortpill").firstChild.textContent = (n ? n[1] : "Sorted") + " "; reset();
    }
    $("sortpill").addEventListener("click", function () {
      var i = SORTS.map(function (x) { return x[0]; }).indexOf(sortKey); setSort(SORTS[(i + 1) % SORTS.length][0]);
    });
    ["f-company", "f-loc", "f-posted", "f-flags", "group"].forEach(function (id) { $(id).addEventListener("change", reset); });
    $("f-loc").addEventListener("input", reset);
    $("f-sort").addEventListener("change", function () { setSort($("f-sort").value); });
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
    $("showmore").addEventListener("click", function () { shown += PAGE; render(); });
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
      $("c-head").textContent = "Tailor & apply " + picked().length;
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
          if (c) { var ok = ["new", "failed", "skipped", "needs_you", "interrupted", "cancelled"].indexOf(key) >= 0; c.disabled = !ok; if (!ok) c.checked = false; }
          pillInto(li.querySelector(".stcell"), key, s ? s[1] : "");
        });
      }).catch(function () {});
    }
    var q = $("queue");
    if (q) {
      fetch("/api/queue", {credentials: "same-origin"}).then(function (r) { return r.ok ? r.json() : null; }).then(function (j) {
        if (!j) return;
        var AT = {selected: 0, tailoring: 1, filling: 2, needs_you: 3, needs_human: 3, interrupted: 3, ready_to_review: 3, submitted: 4};
        q.textContent = "";
        show($("qempty"), j.rows.length === 0);
        var rank = {needs_you: 0, needs_human: 0, interrupted: 0, ready_to_review: 0, submitted: 2};
        j.rows.sort(function (a, b) { return (rank[a.status] === undefined ? 1 : rank[a.status]) - (rank[b.status] === undefined ? 1 : rank[b.status]); });
        j.rows.forEach(function (r) {
          var li = el("li", "card qrow"); li.dataset.ref = r.ref;
          li.appendChild(avatar(r.company));
          var qb = el("div", "qb"), top = el("div", "l1"); top.appendChild(el("span", "co", r.company + " ")); pillInto(top.appendChild(el("span")), r.status, "");
          qb.appendChild(top); qb.appendChild(el("b", "", r.title));
          var ol = el("ol", "steps"), at = AT[r.status] === undefined ? -1 : AT[r.status];
          var wait = r.status === "needs_you" || r.status === "needs_human" || r.status === "interrupted", fin = r.status === "ready_to_review" || r.status === "submitted";
          var names = ["Selected", "Tailoring", "Filling", r.status === "interrupted" ? "Stopped" : wait ? "Waiting for you" : r.status === "ready_to_review" ? "Ready to review" : "Review", "Sent"];
          names.forEach(function (n, i) {
            var l = el("li", i < at ? "done" : i === at ? "now" + (wait ? " wait" : fin ? " ok" : "") : "", n);
            if (i === at) l.setAttribute("aria-current", "step");
            ol.appendChild(l);
          });
          var lost = r.needs_reopen && r.status !== "ready_to_review";  // a hand-off with no page: one line, Start again (A110)
          var line = lost ? (r.status === "interrupted" && r.message ? r.message : "The form isn't open anymore. Start it again to pick up where it left off.") : (r.message || "");
          qb.appendChild(ol); qb.appendChild(el("span", "mut small", line));
          var d = el("div", "btnrow");
          if (lost) {
            var sa = el("button", "primary js-again", "Start again"); sa.type = "button"; sa.dataset.ref = r.ref; d.appendChild(sa);
            var sk = el("button", "ghost js-skipjob", "Skip"); sk.type = "button"; sk.dataset.ref = r.ref; d.appendChild(sk);
          } else if (r.status === "needs_you") { var a = el("a", "btn primary", "Open"); a.href = "/live/" + r.ref; d.appendChild(a); }
          if (!lost && r.status === "ready_to_review") { var rv = el("a", "btn primary", r.needs_reopen ? "Re-open" : "Review"); rv.href = "/review/" + r.ref; d.appendChild(rv); }
          if (r.status === "selected") { var b = el("button", "ghost js-cancel", "Cancel"); b.type = "button"; b.dataset.ref = r.ref; d.appendChild(b); }
          qb.appendChild(d); li.appendChild(qb); q.appendChild(li);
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
    mm.addEventListener("click", function (e) { if (e.target === mm || e.target.closest(".js-closemore")) { mm.hidden = true; mt.focus(); } });
    document.addEventListener("keydown", function (e) { if (e.key === "Escape" && !mm.hidden) { mm.hidden = true; mt.focus(); } });
  }
  window.addEventListener("pageshow", function () { navBusy(false); });
})();
