(function () {
  "use strict";
  var list = document.getElementById("applied");
  if (!list || !window.JA) return;
  var JA = window.JA;
  Array.prototype.forEach.call(list.querySelectorAll(".stagesel"), function (sel) {
    var was = sel.value;
    sel.addEventListener("change", function () {
      var box = sel.closest(".stagebox"), msg = box.querySelector(".stagemsg"), card = sel.closest(".card"), fu = card.querySelector("[data-fu]");
      sel.disabled = true;
      msg.textContent = "Saving...";
      JA.post("/api/applied/" + sel.dataset.ref + "/stage", {stage: sel.value}).then(function (j) {
        sel.disabled = false;
        if (!j.ok) { sel.value = was; msg.textContent = JA.words(j, "Could not save that stage. It was not changed."); return; }
        was = sel.value;
        msg.textContent = "Saved";
        if (fu) {
          fu.textContent = j.followup || "";
          fu.className = "fu small " + (j.due ? "warn" : "mut");
        }
        setTimeout(function () { if (msg.textContent === "Saved") msg.textContent = ""; }, 3000);
      });
    });
  });
})();
