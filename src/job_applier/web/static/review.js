(function () {
  "use strict";
  var root = document.getElementById("rv");
  if (!root) return;
  var ref = root.dataset.ref, blocked = root.dataset.blocked === "1";
  var meta = document.querySelector('meta[name="csrf-token"]');
  var csrf = meta ? meta.content : "";
  function $(id) { return document.getElementById(id); }
  function post(path, body) {
    return fetch(path, {method: "POST", credentials: "same-origin",
      headers: {"Content-Type": "application/json", "X-CSRF-Token": csrf}, body: JSON.stringify(body || {})})
      .then(function (r) { return r.json().catch(function () { return {}; }).then(function (j) { j.http = r.status; return j; }); });
  }
  var sub = $("submitbtn"), ack = $("ack"), sheet = $("submitsheet"), word = $("word"), go = $("dosubmit"), out = $("outcome");
  var dead = !!(sub && sub.disabled);
  function gate() { if (blocked && sub && !dead) sub.disabled = !(ack && ack.checked); }
  gate();
  if (ack) ack.addEventListener("change", gate);
  if (sub) sub.addEventListener("click", function () { word.value = ""; go.disabled = true; $("smsg").textContent = ""; sheet.hidden = false; word.focus(); });
  Array.prototype.forEach.call(document.querySelectorAll(".js-close"), function (b) { b.addEventListener("click", function () { sheet.hidden = true; }); });
  word.addEventListener("input", function () { go.disabled = word.value.trim() !== "submit"; });

  var timer = null;
  function poll() {
    fetch("/api/review/" + ref + "/state", {credentials: "same-origin", cache: "no-store"}).then(function (r) { return r.ok ? r.json() : null; }).then(function (j) {
      if (!j) return;
      out.textContent = j.message ? j.label + ": " + j.message : j.label;
      out.dataset.status = j.status;
      if (j.status === "filling" || j.status === "tailoring") { timer = setTimeout(poll, 2500); }
    }).catch(function () { timer = setTimeout(poll, 4000); });
  }
  go.addEventListener("click", function () {
    go.disabled = true;
    post("/api/review/" + ref + "/submit", {confirm: word.value.trim(), ack: !!(ack && ack.checked)}).then(function (j) {
      if (j.http === 200 || j.http === 202) {
        sheet.hidden = true; out.textContent = j.message || "Working..."; setTimeout(poll, 1200);
      } else { $("smsg").textContent = j.message || "Refused."; go.disabled = false; }
    });
  });
  function simple(id, act, ask) {
    var b = $(id);
    if (!b) return;
    b.addEventListener("click", function () {
      if (ask && !window.confirm(ask)) return;
      post("/api/review/" + ref + "/" + act, {}).then(function (j) { out.textContent = j.message || (j.ok ? "Done." : "Refused."); if (j.ok) setTimeout(poll, 500); });
    });
  }
  simple("holdbtn", "hold", "");
  simple("skipbtn", "skip", "Skip this job?");
  if (out && out.dataset.status === "filling") poll();
})();
