(function () {
  "use strict";
  /* Answer bank: filter the rows as you type (client-side only). */
  var q = document.getElementById("bank-q"), list = document.getElementById("banklist"), none = document.getElementById("bank-none");
  if (!q || !list) return;
  var rows = Array.prototype.slice.call(list.querySelectorAll(".pf-bank"));
  q.addEventListener("input", function () {
    var t = q.value.trim().toLowerCase(), shown = 0;
    rows.forEach(function (r) {
      var hit = !t || (r.getAttribute("data-q") || "").indexOf(t) !== -1;
      r.hidden = !hit;
      if (hit) shown++;
    });
    if (none) none.hidden = shown > 0;
  });
})();
