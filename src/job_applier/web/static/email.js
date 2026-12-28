/* Email: Confirm move / Not this / Undo (Needs you rows, Applications cards) and Sync now (Settings).
   Posts to /api/mail/<message id>/(confirm|not-this|undo). Text is set with textContent only. */
(function () {
  "use strict";
  if (!window.JA) return;
  var JA = window.JA;
  function msgBox(box) {
    var m = box.querySelector("[data-again-msg], .js-mailmsg");
    if (!m) { m = document.createElement("span"); m.className = "mut small js-mailmsg"; m.setAttribute("role", "status"); box.appendChild(m); }
    return m;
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
    var b = e.target.closest(".js-email-confirm, .js-email-not, .js-mailconfirm[data-message-id]");
    if (!b || !b.dataset.messageId) return;
    var box = b.closest(".nrow") || b.parentElement, id = b.dataset.messageId;
    var act = b.classList.contains("js-email-not") ? "not-this" : "confirm";
    box.querySelectorAll("button").forEach(function (x) { x.disabled = true; });
    JA.post("/api/mail/" + encodeURIComponent(id) + "/" + act, {}).then(function (j) {
      var m = msgBox(box);
      if (!j.ok) {
        box.querySelectorAll("button").forEach(function (x) { x.disabled = false; });
        m.textContent = JA.words(j, "Could not do that. Nothing was changed.");
        return;
      }
      box.querySelectorAll("button").forEach(function (x) { x.remove(); });
      m.textContent = j.message + " ";
      var u = document.createElement("button");
      u.type = "button"; u.className = "tbtn"; u.textContent = "Undo";
      u.addEventListener("click", function () {
        u.disabled = true;
        JA.post("/api/mail/" + encodeURIComponent(id) + "/undo", {}).then(function (k) {
          if (k.ok) location.reload(); else { u.disabled = false; m.textContent = JA.words(k, "Could not undo that."); }
        });
      });
      box.appendChild(u);
    });
  });
})();
