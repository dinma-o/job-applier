/* Insights: the Pick button on "Apply before they close". Posts to /api/select; the answer is set with textContent. */
(function () {
  "use strict";
  document.addEventListener("click", function (e) {
    var b = e.target.closest ? e.target.closest(".js-pick") : null;
    if (!b || b.disabled || !window.JA) return;
    var msg = document.getElementById("pickmsg");
    b.disabled = true;
    window.JA.post("/api/select", {refs: [b.getAttribute("data-ref")]}).then(function (j) {
      var ok = j && j.accepted && j.accepted.length;
      if (ok) { b.textContent = "Picked"; b.classList.add("done"); }
      else { b.disabled = false; }
      if (msg) msg.textContent = ok ? "Picked. It is in Applications now." : (j && j.refused && j.refused[0] ? j.refused[0].message : window.JA.words(j));
    });
  });
})();
