/* Discover: filter, sort, group by band, pick and the details pane over the rows the server rendered. No inline
   scripts (CSP); everything shown is set with textContent. The shell (nav, toast, More sheet) lives in board.js. */
(function () {
  "use strict";
  var list = document.getElementById("dul");
  if (!list) return;
  var PAGE = 50, CLOSING = 14;
  var JA = window.JA;
  function $(id) { return document.getElementById(id); }
  function el(tag, cls, text) { var e = document.createElement(tag); if (cls) e.className = cls; if (text !== undefined) e.textContent = text; return e; }
  function show(e, on) { e.hidden = !on; }
  function toast(t, undo) { if (window.jaToast) window.jaToast(t, undo); }
  function say(t) { $("msg").textContent = t; }
  var LABEL = {};  // status -> words, from board.label on the server (the same words as Applications and Needs you)
  try { LABEL = JSON.parse($("dc").dataset.labels || "{}"); } catch (e) { LABEL = {}; }
  var AVAIL = ["new", "failed", "cancelled", "skipped"];  // a role in any other state is already in Applications
  var reqs = {};
  try { reqs = JSON.parse($("d-reqs").textContent || "{}"); } catch (e) { reqs = {}; }

  var view = $("dc").dataset.view || "all", scope = "all", shown = PAGE, current = null, gaveOpen = false;
  var tog = {strong: false, ok: false, closing: false, remote: false, week: false};
  // ?day=YYYY-MM-DD (the Home "This week" grid): only the roles first seen that day
  var dayKey = (/^\d{4}-\d{2}-\d{2}$/.test(new URLSearchParams(location.search).get("day") || "")) ? new URLSearchParams(location.search).get("day") : "";
  if (dayKey && $("dayline")) {
    var dd = new Date(dayKey + "T12:00:00");
    $("daytext").textContent = "Roles first seen " + (isNaN(dd) ? dayKey : dd.toLocaleDateString(undefined, {weekday: "long", month: "short", day: "numeric"})) + ".";
    $("dayline").hidden = false;
  }
  var picks = {};  // ref -> true
  var desk = window.matchMedia("(min-width:1100px)");
  var sortKey = "rank";
  var GROUPS = [["Strong", "Best matches", "strong"], ["OK", "Worth a look", "ok"], ["", "More roles", "none"], ["late", "Tried before", "none"]];

  function rows() { return Array.prototype.slice.call(list.querySelectorAll("li.job")); }
  function isHidden(r) { return r.dataset.hidden === "1"; }
  function late(r) { return r.dataset.status === "skipped" || r.dataset.status === "failed"; }  // tried before: listed last
  function avail(r) { return AVAIL.indexOf(r.dataset.status) >= 0; }
  function isPicked(r) { return !!picks[r.dataset.ref]; }
  function pickedRows() { return rows().filter(isPicked); }
  rows().forEach(function (r, i) { r.dataset.ord = i; });  // the server's order (best match first) breaks every tie

  function passes(r) {
    var d = r.dataset;
    if (view === "hidden" ? !isHidden(r) : isHidden(r)) return false;
    if (view !== "selected" && view !== "hidden" && !avail(r)) return false;
    if (view === "maybe" && d.gaveup === "1" && !gaveOpen) return false;
    var mb = d.maybe === "1";  // Maybe roles show under their own view (or when picked), never in All
    if (view === "maybe" ? !mb : (mb && view !== "selected")) return false;
    if (dayKey && d.seen !== dayKey) return false;
    if (view === "new" && d.new !== "1") return false;
    if (view === "intern" && d.intern !== "1") return false;
    if (view === "stretch" && d.flags === "0") return false;
    if (view === "selected" && !isPicked(r) && avail(r)) return false;
    var q = ($("filter").value || "").toLowerCase().trim();
    var hay = scope === "roles" ? d.title.toLowerCase() : scope === "companies" ? d.company : scope === "cities" ? d.loc : d.text;
    if (q && hay.indexOf(q) < 0) return false;
    if ((tog.strong || tog.ok) && !((tog.strong && d.band === "Strong") || (tog.ok && d.band === "OK"))) return false;
    var ci = parseInt(d.closein, 10);
    if (tog.closing && !(ci >= 0 && ci <= CLOSING)) return false;
    if (tog.remote && d.remote !== "1") return false;
    if (tog.week && !within(d.iso, 7)) return false;
    var city = $("f-city").value; if (city && d.city !== city) return false;
    var co = $("f-company").value; if (co && d.company !== co) return false;
    var sr = $("f-src"); if (sr && sr.value && d.src !== sr.value) return false;
    var loc = $("f-loc").value.toLowerCase().trim(); if (loc && d.loc.indexOf(loc) < 0) return false;
    var days = parseInt($("f-posted").value, 10); if (days && !within(d.iso, days)) return false;
    if ($("f-flags").checked && d.flags === "0") return false;
    return true;
  }
  function within(iso, days) { var t = Date.parse(iso); return !isNaN(t) && Date.now() - t <= days * 864e5; }

  function byOrd(a, b) { return a.dataset.ord - b.dataset.ord; }
  function cmp(a, b) {
    var x, y, l = late(a) - late(b);
    if (l) return l;
    if (sortKey === "rank") return (parseFloat(b.dataset.rank) - parseFloat(a.dataset.rank)) || byOrd(a, b);
    if (sortKey === "newest") { x = b.dataset.iso || ""; y = a.dataset.iso || ""; return x < y ? -1 : x > y ? 1 : byOrd(a, b); }
    if (sortKey === "closes") {
      x = a.dataset.closes || "9999"; y = b.dataset.closes || "9999";
      return x < y ? -1 : x > y ? 1 : byOrd(a, b);
    }
    x = a.dataset.company; y = b.dataset.company;
    return x < y ? -1 : x > y ? 1 : byOrd(a, b);
  }

  function header(cls, label, note) {
    var h = el("li", "dgrp"); h.setAttribute("role", "presentation");
    if (cls) h.appendChild(el("i", "dd " + cls));
    h.appendChild(document.createTextNode(label + " "));
    h.appendChild(el("small", "", note));
    return h;
  }

  function render() {
    Array.prototype.forEach.call(list.querySelectorAll("li.dgrp"), function (g) { g.remove(); });
    var byCo = $("group").checked;
    var all = rows().sort(function (a, b) {
      if (byCo && a.dataset.company !== b.dataset.company) return a.dataset.company < b.dataset.company ? -1 : 1;
      return cmp(a, b);
    });
    var ok = all.filter(passes), n = 0, hiddenByLimit = 0;
    all.forEach(function (r) {
      list.appendChild(r); r.hidden = true;
      var p = isPicked(r), btn = r.querySelector(".dpick");
      r.classList.toggle("picked", p);
      btn.textContent = p ? "✓ Picked" : "Pick"; btn.setAttribute("aria-pressed", p ? "true" : "false");
      var can = avail(r) && !isHidden(r);  // a role already in Applications shows its status, not a Pick button
      btn.hidden = !can; r.classList.toggle("busy", !avail(r));
    });
    var grouped = sortKey === "rank" && !byCo && (view === "all" || view === "new" || view === "intern" || view === "stretch");
    if (grouped) {
      GROUPS.forEach(function (g) {
        var mine = ok.filter(function (r) {
          var b = r.dataset.band;
          if (g[0] === "late") return late(r);
          return !late(r) && (g[0] ? b === g[0] : (b !== "Strong" && b !== "OK"));
        });
        if (!mine.length) return;
        var k = 0;
        mine.forEach(function (r) { if (n < shown) { r.hidden = false; n++; k++; } else hiddenByLimit++; });
        if (k) list.insertBefore(header(g[2], g[1], k + " of " + mine.length), mine[0]);
      });
    } else {
      var last = null, per = {};
      ok.forEach(function (r) { per[r.dataset.company] = (per[r.dataset.company] || 0) + 1; });
      ok.forEach(function (r) {
        if (n >= shown) { hiddenByLimit++; return; }
        if (byCo && r.dataset.company !== last) { last = r.dataset.company; list.insertBefore(header("", r.dataset.cname, String(per[last])), r); }
        r.hidden = false; n++;
      });
    }
    counts(all);
    $("total").textContent = ok.length ? "Showing " + n + " of " + ok.length : "";
    var gw = $("gavewrap");
    if (gw) { var gn = all.filter(function (r) { return r.dataset.gaveup === "1" && !isHidden(r); }).length; gw.hidden = view !== "maybe" || gn === 0; $("gaven").textContent = gn; }
    var sm = $("showmore"); show(sm, hiddenByLimit > 0); sm.textContent = "Show " + Math.min(PAGE, hiddenByLimit) + " more";
    var empty = $("empty"); show(empty, ok.length === 0);
    if (empty.dataset.none !== "1") empty.textContent = "No roles match.";
    var ps = pickedRows();
    show($("bar"), ps.length > 0);
    $("selcount").textContent = ps.length + " picked";
    var names = []; ps.forEach(function (r) { if (names.indexOf(r.dataset.cname) < 0) names.push(r.dataset.cname); });
    $("selnames").textContent = names.slice(0, 3).join(", ") + (names.length > 3 ? " +" + (names.length - 3) : "");
    $("go").textContent = "Tailor & apply " + ps.length;
    syncDetail(ok);
  }
  function setN(k, n) { var e = document.querySelector('[data-n="' + k + '"]'); if (e) e.textContent = n; }
  function counts(all) {
    var live = all.filter(function (r) { return !isHidden(r) && r.dataset.maybe !== "1" && avail(r); });
    setN("all", live.length); setN("new", live.filter(function (r) { return r.dataset.new === "1"; }).length);
    setN("intern", live.filter(function (r) { return r.dataset.intern === "1"; }).length);
    setN("stretch", live.filter(function (r) { return r.dataset.flags !== "0"; }).length);
    setN("selected", all.filter(function (r) { return !isHidden(r) && (isPicked(r) || !avail(r)); }).length);
    setN("maybe", all.filter(function (r) { return r.dataset.maybe === "1" && r.dataset.gaveup !== "1" && !isHidden(r); }).length);
    var hn = all.filter(isHidden).length; setN("hidden", hn);
    var hc = document.querySelector('.dchip[data-chip="hidden"]');
    if (hc) { hc.hidden = hn === 0; if (hn === 0 && view === "hidden") setView("all"); }
    var s = $("dsub"); if (s && live.length) s.textContent = live.length + (live.length === 1 ? " role" : " roles") + " passed your filters, ranked by fit. Pick the ones you want to apply to.";
  }

  /* ----------------------------- details ----------------------------- */
  function fill(id, t) { $(id).textContent = t; }
  function ring(score) {  // numbers only go into the markup (the ring is parsed as inline SVG)
    var n = Math.max(0, Math.min(Math.round(Number(score)) || 0, 100)), c = 2 * Math.PI * 26, f = (n / 100 * c).toFixed(1);
    var h = el("span"); h.className = "dringbox";
    h.innerHTML = '<svg viewBox="0 0 62 62" class="dring" role="img" aria-label="Score ' + score + '"><circle cx="31" cy="31" r="26" fill="none" class="rbg" stroke-width="8"/>'
      + '<circle cx="31" cy="31" r="26" fill="none" class="rfg" stroke-width="8" stroke-linecap="round" stroke-dasharray="' + f + ' ' + c.toFixed(1) + '" transform="rotate(-90 31 31)"/>'
      + '<text x="31" y="36" text-anchor="middle" class="rtx">' + n + '</text></svg>';
    return h;
  }
  function tag(t, cls) { return el("span", "dtag" + (cls ? " " + cls : ""), t); }
  function showDetail(r) {
    current = r;
    rows().forEach(function (x) { x.classList.toggle("cur", x === r); });
    var none = !r;
    ["d-select", "d-hide", "d-applied"].forEach(function (i) { $(i).hidden = none; });
    $("d-open").hidden = none;
    if (none) { fill("d-title", "Nothing to show"); fill("d-co", ""); fill("d-meta", ""); ["d-why", "d-rank", "d-score", "d-apply", "d-status"].forEach(function (i) { fill(i, ""); });
      $("d-tags").textContent = ""; $("d-ring").textContent = ""; $("d-av").textContent = ""; show($("d-reqs-sec"), false); show($("d-rank-sec"), false); return; }
    var d = r.dataset, sc = parseInt(d.rank, 10), band = d.band;
    var av = r.querySelector(".av"); $("d-av").textContent = ""; if (av) $("d-av").appendChild(av.cloneNode(true));
    fill("d-co", d.cname);
    var ago = d.posted ? "posted " + d.posted : "", cl = d.closes ? "closes " + new Date(d.closes + "T12:00:00").toLocaleDateString("en-CA", {month: "short", day: "numeric"}) : "";
    fill("d-meta", [d.place, ago, cl].filter(Boolean).join(" · "));
    fill("d-title", d.title);
    var rg = $("d-ring"); rg.textContent = ""; if (band && sc >= 0) rg.appendChild(ring(sc));
    var t = $("d-tags"); t.textContent = "";
    if (band && sc >= 0) t.appendChild(tag(band === "Strong" ? "Strong match" : "Worth a look", band === "Strong" ? "g" : "b"));
    if (d.remote === "1") t.appendChild(tag("Remote"));
    var ci = parseInt(d.closein, 10);
    if (ci >= 0) t.appendChild(tag(ci === 0 ? "Closes today" : "Closes in " + ci + (ci === 1 ? " day" : " days"), ci <= CLOSING ? "y" : ""));
    if (d.years) t.appendChild(tag(d.years));
    if (d.marked === "1") t.appendChild(tag("Marked company"));
    if (d.intern === "1") t.appendChild(tag("Internship"));
    if (d.flaglist) d.flaglist.split(" · ").forEach(function (f) { t.appendChild(tag(f)); });
    if (d.src === "link") t.appendChild(tag("Added by link", "b"));
    if (d.linkwarn) d.linkwarn.split(" · ").forEach(function (f) { t.appendChild(tag(f, "y")); });
    requirements(d.ref);
    var rk = d.whyfull || d.whyrank;
    fill("d-rank", rk ? (d.whyrank && d.whyrank !== rk ? d.whyrank + ". " : "") + rk : "");
    fill("d-score", band && sc >= 0 ? "Score " + sc + ". Strong is 50 and up. OK is 34 to 49." : "");
    show($("d-rank-sec"), !!rk);
    fill("d-why", d.why); fill("d-apply", d.apply || "Not stated");
    fill("d-status", !avail(r) ? "In Applications: " + (d.statuslabel || LABEL[d.status] || d.status) : "");
    var hid = isHidden(r), hb = $("d-hide");
    hb.hidden = !hid && d.pickable !== "1"; hb.textContent = hid ? "Unhide" : "Hide"; hb.dataset.busy = hid ? "Unhiding..." : "Hiding...";
    var a = $("d-open"); a.hidden = !d.url; if (d.url) a.href = d.url;
    var sb = $("d-select"), on = isPicked(r); sb.hidden = !avail(r) || hid;
    sb.textContent = on ? "✓ Picked" : "Pick this role"; sb.setAttribute("aria-pressed", on ? "true" : "false");
    $("d-applied").hidden = !avail(r) || hid;
  }
  function requirements(ref) {
    var rs = reqs[ref] || [], box = $("d-req"); box.textContent = "";
    show($("d-reqs-sec"), rs.length > 0);
    if (!rs.length) return;
    var n = {met: 0, partial: 0, gap: 0};
    rs.forEach(function (x) {
      var st = n.hasOwnProperty(x[1]) ? x[1] : "gap"; n[st]++;
      var row = el("div", "dr"); row.appendChild(el("span", "", x[0]));
      if (x[2]) row.appendChild(el("em", "dd-flag", "Dealbreaker"));
      row.appendChild(el("span", "rchip " + st, st === "met" ? "Met" : st === "partial" ? "Partial" : "Gap"));
      box.appendChild(row);
    });
    fill("d-reqn", "· " + n.met + " met, " + n.partial + " partial, " + n.gap + " gap");
  }
  function syncDetail(ok) {
    var vis = ok.filter(function (r) { return !r.hidden; });
    if (!desk.matches) { if (current) showDetail(current); return; }
    if (!current || current.hidden) showDetail(vis[0] || null); else showDetail(current);
  }
  function openSheet(on) { $("dsheet").classList.toggle("open", on); if (on) $("dpane").focus(); }
  function closeSheets() {
    openSheet(false);
    Array.prototype.forEach.call(document.querySelectorAll(".sheet"), function (s) { show(s, false); });
  }
  desk.addEventListener("change", function () { closeSheets(); render(); });
  document.addEventListener("keydown", function (e) { if (e.key === "Escape") closeSheets(); });
  $("dsheet").addEventListener("click", function (e) { if (e.target === $("dsheet")) openSheet(false); });

  /* ----------------------------- controls ----------------------------- */
  function reset() { shown = PAGE; render(); }
  $("filter").addEventListener("input", reset);
  $("f-scope").addEventListener("change", function () { scope = $("f-scope").value; reset(); });
  ["f-city", "f-company", "f-src", "f-posted", "f-flags", "group"].forEach(function (id) { var el = $(id); if (el) el.addEventListener("change", reset); });
  $("f-loc").addEventListener("input", reset);
  $("f-sort").addEventListener("change", function () { sortKey = $("f-sort").value; reset(); });
  Array.prototype.forEach.call(document.querySelectorAll("[data-toggle]"), function (b) {
    b.addEventListener("click", function () {
      var k = b.dataset.toggle; tog[k] = !tog[k]; b.classList.toggle("on", tog[k]); b.setAttribute("aria-pressed", tog[k] ? "true" : "false"); reset();
    });
  });
  function setView(k) {
    view = k;
    Array.prototype.forEach.call(document.querySelectorAll(".dchip[data-chip]"), function (o) {
      o.classList.toggle("on", o.dataset.chip === k); o.setAttribute("aria-pressed", o.dataset.chip === k ? "true" : "false"); });
    reset();
  }
  Array.prototype.forEach.call(document.querySelectorAll(".dchip[data-chip]"), function (c) {
    c.addEventListener("click", function () { setView(c.dataset.chip); show($("moresheet"), false); });
  });
  $("openmore").addEventListener("click", function () { show($("moresheet"), true); });
  Array.prototype.forEach.call(document.querySelectorAll(".js-close"), function (b) { b.addEventListener("click", closeSheets); });
  $("showmore").addEventListener("click", function () { shown += PAGE; render(); });
  var gb = $("gavebtn");
  if (gb) gb.addEventListener("click", function () { gaveOpen = !gaveOpen; gb.setAttribute("aria-expanded", gaveOpen ? "true" : "false"); render(); });

  /* ----------------------------- pick ----------------------------- */
  function togglePick(r) {
    if (!r || !avail(r) || isHidden(r)) return;
    if (isPicked(r)) { delete picks[r.dataset.ref]; render(); return; }
    if (r.dataset.maybe === "1") {
      JA.confirm("The rules couldn't confirm this yet (" + (r.dataset.maybewhy || "not confirmed yet").toLowerCase() + "). Tailor and apply anyway?",
        "Tailor anyway", "Not now").then(function (yes) { if (yes) { picks[r.dataset.ref] = true; render(); } });
      return;
    }
    picks[r.dataset.ref] = true; render();
  }
  list.addEventListener("click", function (e) {
    var pk = e.target.closest(".dpick");
    if (pk) { togglePick(pk.closest("li.job")); return; }
    var uh = e.target.closest(".unhide");
    if (uh) { hideRole(uh.closest("li.job"), false); return; }
    if (e.target.closest("a") || e.target.closest(".dact")) return;
    var r = e.target.closest("li.job"); if (!r) return;
    showDetail(r);
    if (!desk.matches) openSheet(true);
  });
  $("d-select").addEventListener("click", function () { togglePick(current); if (!desk.matches) openSheet(false); });
  $("selnone").addEventListener("click", function () { picks = {}; render(); });

  /* ----------------------------- hide, mark as applied ----------------------------- */
  function setHidden(r, on) { r.dataset.hidden = on ? "1" : "0"; if (on) delete picks[r.dataset.ref]; }
  function hideRole(r, on) {
    JA.post(on ? "/api/hide" : "/api/unhide", {refs: [r.dataset.ref]}).then(function (j) {
      if (j.http !== 200 || (j.refused || []).length) { toast((j.refused && j.refused[0] && j.refused[0].message) || "That didn't work. Nothing changed."); return; }
      setHidden(r, on); if (current === r && on) current = null; render();
      toast(on ? "Hidden. It stays hidden after each check." : "Back on the board.", function () {
        JA.post(on ? "/api/unhide" : "/api/hide", {refs: [r.dataset.ref]}).then(function (k) { if (k.http === 200) { setHidden(r, !on); render(); } });
      });
    });
  }
  $("d-hide").addEventListener("click", function () {
    if (!current) return;
    var r = current; if (!desk.matches) openSheet(false);
    hideRole(r, !isHidden(r));
  });
  $("d-applied").addEventListener("click", function () {
    if (!current) return;
    var r = current;
    JA.post("/api/roles/" + r.dataset.ref + "/applied", {}).then(function (j) {
      toast(JA.words(j, "That didn't work. Nothing was changed."));
      if (j.ok) { r.dataset.status = "submitted"; delete picks[r.dataset.ref]; r.querySelector(".stcell").textContent = (LABEL.submitted || "sent"); r.dataset.statuslabel = ""; render(); }
    });
  });

  /* ----------------------------- confirm and start ----------------------------- */
  $("go").addEventListener("click", function () {
    var ul = $("c-list"); ul.textContent = "";
    var ps = pickedRows();
    ps.forEach(function (r) { ul.appendChild(el("li", "", r.dataset.cname + ": " + r.dataset.title)); });
    $("c-head").textContent = "Tailor & apply " + ps.length + " picked";
    say(""); show($("confirmsheet"), true);
  });
  $("c-start").addEventListener("click", function () {
    var rs = pickedRows(), refs = rs.map(function (r) { return r.dataset.ref; });
    $("c-start").disabled = true;
    var force = rs.filter(function (r) { return r.dataset.maybe === "1"; }).map(function (r) { return r.dataset.ref; });  // each was confirmed when picked
    JA.post("/api/start", {refs: refs, force: force}).then(function (j) {
      $("c-start").disabled = false;
      var bad = {}; (j.refused || []).forEach(function (x) { bad[x.ref] = x.message; });
      rs.forEach(function (r) { if (!bad[r.dataset.ref]) delete picks[r.dataset.ref]; });
      if (j.http !== 200) { say("That didn't work. Nothing was started. Try again."); return; }
      var t = (j.accepted || []).length + " started";
      if ((j.refused || []).length) t += "; " + j.refused.length + " refused: " + j.refused[0].message;
      if (j.note) t += ". " + j.note;
      say(t); poll(); render();
      if (!(j.refused || []).length) setTimeout(function () { show($("confirmsheet"), false); }, 1200);
    });
  });

  /* ----------------------------- status polling ----------------------------- */
  function pillInto(cell, key, msg) {
    cell.textContent = "";
    cell.appendChild(el("span", "st st-" + key, LABEL[key] || key.replace(/_/g, " ")));
    if (msg && key !== "new") cell.appendChild(el("small", "msg", msg));
    var li = cell.closest("li.job");
    if (key === "interrupted" && li) { var b = el("button", "primary js-again", "Resume"); b.type = "button"; b.dataset.ref = li.dataset.ref; cell.appendChild(b); }
  }
  function poll() {
    fetch("/api/status", {credentials: "same-origin"}).then(function (r) { return r.ok ? r.json() : null; }).then(function (j) {
      if (!j) return;
      var changed = false;
      rows().forEach(function (li) {
        var s = j.status[li.dataset.ref], key = s ? s[0] : "new";
        if (li.dataset.status === key) return;  // the server already drew this one with the shared words
        changed = true;
        li.dataset.status = key; li.dataset.statuslabel = "";
        if (AVAIL.indexOf(key) < 0) delete picks[li.dataset.ref];
        pillInto(li.querySelector(".stcell"), key, "");
      });
      if (changed) render();
    }).catch(function () {});
  }
  setInterval(poll, 5000);
  document.addEventListener("ja:refresh", poll);

  setView(view);
  // ?ref=<job>: from the Add jobs by link results, open that role
  var refQ = new URLSearchParams(location.search).get("ref");
  if (refQ) {
    var target = rows().filter(function (r) { return r.dataset.ref === refQ; })[0];
    if (target) { $("filter").value = target.dataset.title; $("filter").dispatchEvent(new Event("input")); var bt = target.querySelector(".js-details"); if (bt) bt.click(); }
  }
})();
