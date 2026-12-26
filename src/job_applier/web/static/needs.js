/* Needs you: Snooze / Stop tracking / Manual-only confirm in the page, and Snooze and Stop tracking can be undone.
   Runs in the capture phase so it replaces the older handler in checks.js (which used a native confirm). */
(function () {
  "use strict";
  if (!window.JA) return;
  var JA = window.JA, UNDO = {snooze: "unsnooze", stop: "restart"};
  document.addEventListener("click", function (e) {
    var b = e.target.closest("[data-exit]");
    if (!b) return;
    e.stopImmediatePropagation();
    e.preventDefault();
    var row = b.closest(".fx"), act = b.dataset.exit, id = row.dataset.id;
    var ask = b.dataset.sure ? JA.confirm(b.dataset.sure, "Yes, do it") : Promise.resolve(true);
    ask.then(function (yes) {
      if (!yes) return;
      b.disabled = true;
      JA.post("/api/checks/exit", {company_id: id, action: act}).then(function (j) {
        if (!j.ok) {
          b.disabled = false;
          var m = document.getElementById("msg");
          if (m) m.textContent = JA.words(j, "Could not do that. Nothing was changed.");
          return;
        }
        var done = document.createElement("div"), t = document.createElement("span");
        done.className = "exitdone";
        t.textContent = j.message;
        done.appendChild(t);
        row.classList.add("exited");
        if (UNDO[act]) {
          var u = document.createElement("button");
          u.type = "button"; u.className = "tbtn"; u.textContent = "Undo";
          u.addEventListener("click", function () {
            u.disabled = true;
            JA.post("/api/checks/exit", {company_id: id, action: UNDO[act]}).then(function (k) {
              if (!k.ok) { u.disabled = false; t.textContent = JA.words(k, "Could not undo that."); return; }
              done.remove(); row.classList.remove("exited"); b.disabled = false;
            });
          });
          done.appendChild(u);
        }
        row.appendChild(done);
        var first = done.querySelector("button");
        if (first) first.focus();
      });
    });
  }, true);
})();
