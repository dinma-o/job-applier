/* Home: the Pick buttons in "Top new matches" post /api/select with the CSRF header (via ui.js). No inline scripts. */
(function () {
  "use strict";
  document.addEventListener("click", function (e) {
    var b = e.target.closest ? e.target.closest(".js-pick") : null;
    if (!b || b.disabled || !window.JA) return;
    b.disabled = true;
    var old = b.textContent;
    b.textContent = "Picking...";
    window.JA.post("/api/select", {refs: [b.getAttribute("data-ref")]}).then(function (j) {
      if (j && j.accepted && j.accepted.length) {
        b.textContent = "Picked";
        b.classList.add("on");
        window.JA.toast("Picked. Open Discover to tailor and apply.");
        return;
      }
      var why = j && j.refused && j.refused[0] && j.refused[0].message;
      b.disabled = false;
      b.textContent = old;
      window.JA.toast(why || window.JA.words(j, "That role could not be picked."));
    });
  });
})();
