/* Suggestions: Dismiss hides one suggestion for good. Add is a plain link to the Add-company form, prefilled. */
(function () {
  "use strict";
  var list = document.getElementById("sg");
  if (!list || !window.JA) return;
  list.addEventListener("click", function (e) {
    var b = e.target.closest("[data-dismiss]");
    if (!b) return;
    var row = b.closest(".sg-row"), msg = row.querySelector(".sg-msg");
    b.disabled = true;
    window.JA.post("/api/suggestions/dismiss", {key: row.dataset.key}).then(function (j) {
      if (!j.ok) { b.disabled = false; msg.textContent = window.JA.words(j); return; }
      row.remove();
      if (!list.children.length) {
        var p = document.createElement("p");
        p.className = "mut empty";
        p.textContent = "No suggestions right now. They show up here after the importer runs.";
        list.replaceWith(p);
      }
    });
  });
})();
