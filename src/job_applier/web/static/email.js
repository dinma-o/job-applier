/* Email asks (Needs you) and Sync now (Settings). Confirm move / Not this / Undo post to /api/mail/<id>/... */
(function () {
  "use strict";
  if (!window.JA) return;
  var JA = window.JA;
  function say(row, text) {
    var m = row && row.querySelector("[data-again-msg]");
    if (m) m.textContent = text;
  }
  document.addEventListener("click", function (e) {
    var sync = e.target.closest(".js-mail-sync");
    if (sync) {
      sync.disabled = true;
      JA.post("/api/mail/sync", {}).then(function (j) {
        var m = document.getElementById("mailmsg");
        if (m) m.textContent = JA.words(j, "Could not start the sync.");
        sync.disabled = false;
      });
      return;
    }
    var b = e.target.closest(".js-email-confirm, .js-email-not");
    if (!b) return;
    var row = b.closest(".nrow"), id = b.dataset.messageId;
    var act = b.classList.contains("js-email-confirm") ? "confirm" : "not-this";
    row.querySelectorAll("button").forEach(function (x) { x.disabled = true; });
    JA.post("/api/mail/" + encodeURIComponent(id) + "/" + act, {}).then(function (j) {
      if (!j.ok) {
        row.querySelectorAll("button").forEach(function (x) { x.disabled = false; });
        say(row, JA.words(j, "Could not do that. Nothing was changed."));
        return;
      }
      row.querySelector(".nact").textContent = "";
      say(row, j.message + " ");
      var u = document.createElement("button");
      u.type = "button"; u.className = "tbtn"; u.textContent = "Undo";
      u.addEventListener("click", function () {
        u.disabled = true;
        JA.post("/api/mail/" + encodeURIComponent(id) + "/undo", {}).then(function (k) {
          if (k.ok) location.reload(); else { u.disabled = false; say(row, JA.words(k, "Could not undo that.")); }
        });
      });
      row.appendChild(u);
    });
  });
})();
