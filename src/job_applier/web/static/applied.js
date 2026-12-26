(function () {
  "use strict";
  var list = document.getElementById("applied");
  if (!list) return;
  var meta = document.querySelector('meta[name="csrf-token"]');
  var csrf = meta ? meta.content : "";
  Array.prototype.forEach.call(list.querySelectorAll(".stagesel"), function (sel) {
    sel.addEventListener("change", function () {
      sel.disabled = true;
      fetch("/api/applied/" + sel.dataset.ref + "/stage", {method: "POST", credentials: "same-origin",
        headers: {"Content-Type": "application/json", "X-CSRF-Token": csrf}, body: JSON.stringify({stage: sel.value})})
        .then(function (r) { return r.json().catch(function () { return {}; }); })
        .then(function (j) { sel.disabled = false; if (!j.ok) { alert(j.message || "Could not save."); } })
        .catch(function () { sel.disabled = false; alert("Could not save."); });
    });
  });
})();
