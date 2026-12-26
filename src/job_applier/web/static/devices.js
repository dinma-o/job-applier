(function () {
  "use strict";
  /* Times arrive as UTC text; show them in this device's own time. */
  function pad(n) { return (n < 10 ? "0" : "") + n; }
  function sameDay(a, b) { return a.getFullYear() === b.getFullYear() && a.getMonth() === b.getMonth() && a.getDate() === b.getDate(); }
  Array.prototype.forEach.call(document.querySelectorAll("time.lt"), function (t) {
    var raw = t.getAttribute("datetime") || "";
    if (!raw) return;
    var d = new Date(/[zZ]|[+-]\d\d:?\d\d$/.test(raw) ? raw : raw + "Z");
    if (isNaN(d.getTime())) return;
    var now = new Date(), yest = new Date(now.getTime() - 86400000), hm = pad(d.getHours()) + ":" + pad(d.getMinutes());
    var months = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"];
    t.textContent = sameDay(d, now) ? "today " + hm : sameDay(d, yest) ? "yesterday " + hm : months[d.getMonth()] + " " + d.getDate() + ", " + hm;
  });
  var b = document.getElementById("signoutall");
  if (!b || !window.JA) return;
  var msg = document.getElementById("msg");
  b.addEventListener("click", function () {
    window.JA.confirm("Sign out every paired device, including this one? Each has to pair again with a new code from the Mac.", "Sign out all").then(function (yes) {
      if (!yes) return;
      b.disabled = true;
      window.JA.post("/api/devices/revoke-all", {}).then(function (j) {
        if (j.ok) { window.location.href = "/pair"; return; }
        b.disabled = false; msg.textContent = window.JA.words(j, "Could not sign out. Nothing was changed.");
      });
    });
  });
})();
