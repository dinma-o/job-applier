/* History page: search, stage chips with counts, and the per-row stage control. Rows are rendered by the server;
   this only hides and shows them, and posts {"stage": ...} to /api/applied/<ref>/stage when a stage is changed. */
(function () {
  "use strict";
  var wrap = document.getElementById("applied");
  if (!wrap || !window.JA) return;
  var JA = window.JA, stage = wrap.dataset.stage || "";
  var box = document.getElementById("hsearch"), none = document.getElementById("hnone");
  var KEYS = {"Applied": "applied", "Online assessment": "assessment", "Interview": "interview", "Offer": "offer", "Rejected": "rejected", "Withdrawn": "withdrawn"};
  function rows() { return Array.prototype.slice.call(wrap.querySelectorAll(".hrow")); }
  function counts() {
    var by = {all: 0};
    rows().forEach(function (r) { by.all++; by[r.dataset.stage] = (by[r.dataset.stage] || 0) + 1; });
    Array.prototype.forEach.call(document.querySelectorAll("[data-hn]"), function (n) {
      var k = n.dataset.hn; n.textContent = by[k] || 0;
    });
    var iv = document.querySelector('[data-hn="interview"]');
    if (iv && iv.parentNode.lastChild) iv.nextSibling.textContent = (by.interview || 0) === 1 ? "interview" : "interviews";
    var of = document.querySelector('[data-hn="offer"]');
    if (of && of.nextSibling) of.nextSibling.textContent = (by.offer || 0) === 1 ? "offer" : "offers";
  }
  function apply() {
    var q = (box.value || "").toLowerCase().trim(), shown = 0;
    rows().forEach(function (r) {
      var ok = (!stage || r.dataset.stage === stage) && (!q || r.dataset.text.indexOf(q) >= 0);
      r.hidden = !ok; if (ok) shown++;
    });
    Array.prototype.forEach.call(wrap.querySelectorAll(".hmonth"), function (m) {
      var n = m.querySelectorAll(".hrow:not([hidden])").length;
      m.hidden = n === 0;
      var c = m.querySelector("[data-mn]"); if (c) c.textContent = n;
    });
    none.hidden = shown !== 0;
    Array.prototype.forEach.call(document.querySelectorAll("[data-hstage]"), function (c) {
      var on = c.dataset.hstage === stage; c.classList.toggle("on", on); c.setAttribute("aria-pressed", on ? "true" : "false");
    });
    var qs = (stage ? "stage=" + encodeURIComponent(stage) : "") + (q ? (stage ? "&" : "") + "q=" + encodeURIComponent(q) : "");
    if (location.pathname === "/applications") qs = "tab=sent" + (qs ? "&" + qs : "");  // the Sent tab keeps its tab on reload
    try { history.replaceState(null, "", location.pathname + (qs ? "?" + qs : "")); } catch (e) { /* ignore */ }
  }
  Array.prototype.forEach.call(document.querySelectorAll("[data-hstage]"), function (c) {
    c.addEventListener("click", function () { stage = c.dataset.hstage; apply(); });
  });
  box.addEventListener("input", apply);
  Array.prototype.forEach.call(wrap.querySelectorAll(".stagesel"), function (sel) {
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
        card.dataset.stage = key;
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
