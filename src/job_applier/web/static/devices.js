(function () {
  "use strict";
  var b = document.getElementById("signoutall");
  if (!b) return;
  var meta = document.querySelector('meta[name="csrf-token"]');
  var csrf = meta ? meta.content : "";
  b.addEventListener("click", function () {
    if (!window.confirm("Sign out every paired device, including this one? Each has to pair again with a new code from the Mac.")) return;
    b.disabled = true;
    fetch("/api/devices/revoke-all", {method: "POST", credentials: "same-origin",
      headers: {"Content-Type": "application/json", "X-CSRF-Token": csrf}, body: "{}"})
      .then(function (r) { return r.json().catch(function () { return {}; }); })
      .then(function (j) {
        if (j.ok) { window.location.href = "/pair"; return; }
        b.disabled = false; document.getElementById("msg").textContent = j.message || "Could not sign out.";
      })
      .catch(function () { b.disabled = false; document.getElementById("msg").textContent = "Could not sign out."; });
  });
})();
