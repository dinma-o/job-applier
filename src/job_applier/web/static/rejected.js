/* Rejected page: Rescue turns the row into "Moved to Board · Undo"; Undo puts the role back where it was. */
(function () {
  "use strict";
  var root = document.getElementById("rj");
  if (!root || !window.JA) return;
  function parts(row) {
    return {btn: row.querySelector("[data-rescue]"), done: row.querySelector(".rj-done"), err: row.querySelector(".rj-err")};
  }
  root.addEventListener("click", function (e) {
    var b = e.target.closest("[data-rescue],[data-undo]");
    if (!b) return;
    var row = b.closest(".rj-row"), p = parts(row), undo = b.hasAttribute("data-undo");
    b.disabled = true;
    p.err.textContent = "";
    window.JA.post(undo ? "/api/rescue/undo" : "/api/rescue", {ref: row.dataset.ref}).then(function (j) {
      b.disabled = false;
      if (!j.ok) { p.err.textContent = window.JA.words(j); return; }
      p.btn.hidden = !undo;
      p.done.hidden = undo;
      row.classList.toggle("rescued", !undo);
      var n = p.done.querySelector("button");
      if (!undo && n) n.focus(); else if (p.btn) p.btn.focus();
    });
  });
  /* "Rules you keep rescuing": one button adds the word to the weak title list; Undo takes it out again. */
  var rules = document.getElementById("rj-rules");
  if (rules) rules.addEventListener("click", function (e) {
    var b = e.target.closest("[data-rule-add],[data-rule-undo]");
    if (!b) return;
    var li = b.closest(".rj-rule"), undo = b.hasAttribute("data-rule-undo");
    var add = li.querySelector("[data-rule-add]"), done = li.querySelector(".rj-done"), err = li.querySelector(".rj-err");
    b.disabled = true;
    err.textContent = "";
    window.JA.post(undo ? "/api/rules/undo" : "/api/rules/add", {word: li.dataset.word}).then(function (j) {
      b.disabled = false;
      if (!j.ok) { err.textContent = window.JA.words(j); return; }
      li.querySelector(".rj-rule-msg").textContent = j.message;
      add.hidden = !undo;
      done.hidden = undo;
      (undo ? add : li.querySelector("[data-rule-undo]")).focus();
    });
  });
})();
