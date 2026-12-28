/* Sent list (List view of Applications): search, filter chips with counts, the per-row stage control, and the
   Add an application form. Rows are rendered by the server; this only hides and shows them, and posts
   {"stage": ...} to /api/applied/<ref>/stage. */
(function () {
  "use strict";
  if (!window.JA) return;
  var JA = window.JA;
  function addForm() {
    var panel = document.getElementById("addpanel");
    if (!panel) return;
    var msg = document.getElementById("addmsg"), main = document.getElementById("addopen");
    function toggle(show) {
      panel.hidden = !show;
      if (main) main.setAttribute("aria-expanded", show ? "true" : "false");
      if (show) { document.getElementById("addco").focus(); panel.scrollIntoView({block: "nearest"}); }
    }
    document.addEventListener("click", function (e) {  // delegated: the Board is swapped by the poll, the buttons come and go
      if (e.target instanceof Element && e.target.closest(".js-addopen, #addopen")) toggle(panel.hidden);
    });
    document.getElementById("addcancel").addEventListener("click", function () { toggle(false); });
    panel.addEventListener("keydown", function (e) { if (e.key === "Escape") { toggle(false); } });
    panel.addEventListener("submit", function (e) {
      e.preventDefault();
      var co = document.getElementById("addco").value.trim(), ti = document.getElementById("addtitle").value.trim();
      if (!co || !ti) { msg.textContent = "Add the company and the role title."; return; }
      var go = document.getElementById("addgo"); go.disabled = true; msg.textContent = "Adding...";
      JA.post("/api/applications/add", {company: co, title: ti, url: document.getElementById("addurl").value.trim(),
                                        date: document.getElementById("adddate").value}).then(function (j) {
        go.disabled = false;
        if (!j.ok) { msg.textContent = JA.words(j, "Could not add that application."); return; }
        msg.textContent = j.message || "Added.";
        location.reload();
      });
    });
  }
  addForm();
  var wrap = document.getElementById("applied");
  if (!wrap) return;
  var stage = wrap.dataset.stage || "", flt = "";
  var box = document.getElementById("hsearch"), none = document.getElementById("hnone");
  var KEYS = {"Applied": "applied", "Online assessment": "assessment", "Interview": "interview", "Offer": "offer", "Rejected": "rejected", "Withdrawn": "withdrawn"};
  function $all(sel, from) { return Array.prototype.slice.call((from || document).querySelectorAll(sel)); }
  function rows() { return $all(".hrow", wrap); }
  function counts() {
    var by = {all: 0, due: 0, email: 0};
    rows().forEach(function (r) {
      by.all++; by[r.dataset.stage] = (by[r.dataset.stage] || 0) + 1;
      if (r.dataset.due === "1") by.due++;
      if (r.dataset.email === "1") by.email++;
    });
    $all("[data-hn]").forEach(function (n) { n.textContent = by[n.dataset.hn] || 0; });
    var iv = document.querySelector('[data-hn="interview"]');
    if (iv && iv.nextSibling) iv.nextSibling.textContent = (by.interview || 0) === 1 ? "interview" : "interviews";
    var of = document.querySelector('[data-hn="offer"]');
    if (of && of.nextSibling) of.nextSibling.textContent = (by.offer || 0) === 1 ? "offer" : "offers";
  }
  function match(el, q) {
    return (!stage || el.dataset.stage === stage) && (!q || el.dataset.text.indexOf(q) >= 0) &&
      (!flt || (flt === "due" ? el.dataset.due === "1" : el.dataset.email === "1"));
  }
  function apply() {
    var q = (box.value || "").toLowerCase().trim(), shown = 0;
    rows().forEach(function (r) {
      var ok = match(r, q); r.hidden = !ok; if (ok) shown++;
    });
    $all(".hmonth", wrap).forEach(function (m) {
      var n = m.querySelectorAll(".hrow:not([hidden])").length;
      m.hidden = n === 0;
      var c = m.querySelector("[data-mn]"); if (c) c.textContent = n;
    });
    none.hidden = shown !== 0;
    $all("[data-hstage]").forEach(function (c) {
      var on = c.dataset.hstage === stage && (c.dataset.hstage !== "" || !flt); c.classList.toggle("on", on); c.setAttribute("aria-pressed", on ? "true" : "false");
    });
    $all("[data-hflt]").forEach(function (c) {
      var on = c.dataset.hflt === flt; c.classList.toggle("on", on); c.setAttribute("aria-pressed", on ? "true" : "false");
    });
    var qs = (stage ? "stage=" + encodeURIComponent(stage) : "") + (q ? (stage ? "&" : "") + "q=" + encodeURIComponent(q) : "");
    if (location.pathname === "/applications") qs = "tab=sent" + (qs ? "&" + qs : "");  // the Sent tab keeps its tab on reload
    try { history.replaceState(null, "", location.pathname + (qs ? "?" + qs : "")); } catch (e) { /* ignore */ }
  }
  $all("[data-hstage]").forEach(function (c) {
    c.addEventListener("click", function () { stage = c.dataset.hstage; if (stage === "") flt = ""; apply(); });
  });
  $all("[data-hflt]").forEach(function (c) {
    c.addEventListener("click", function () { flt = flt === c.dataset.hflt ? "" : c.dataset.hflt; apply(); });
  });
  box.addEventListener("input", apply);
  $all(".stagesel", wrap).forEach(function (sel) {
    var was = sel.value;
    sel.addEventListener("change", function () {
      var card = sel.closest(".hrow"), msg = card.querySelector(".stagemsg"), fu = card.querySelector("[data-fu]");
      sel.disabled = true;
      msg.textContent = "Saving...";
      JA.post("/api/applied/" + sel.dataset.ref + "/stage", {stage: sel.value}).then(function (j) {
        sel.disabled = false;
        if (!j.ok) { sel.value = was; msg.textContent = JA.words(j, "Could not save that stage. It was not changed."); return; }
        was = sel.value;
        var key = KEYS[sel.value] || "applied";
        card.dataset.stage = key; card.dataset.due = j.due ? "1" : "0";
        sel.className = "stagesel st-" + key;
        msg.textContent = "Saved";
        if (fu) { fu.textContent = j.followup || ""; fu.className = "fu small " + (j.due ? "warn" : "mut"); }
        counts(); apply();
        setTimeout(function () { if (msg.textContent === "Saved") msg.textContent = ""; }, 3000);
      });
    });
  });

  counts(); apply();
})();
