/* "Start again" and "Skip this job" for a job whose browser page is gone (A110). One handler for the hand-off page,
   Needs you, Queue and the Board row. Start again re-runs the fill through the reopen path (the packet, tailored
   resume and answers are reused); nothing is ever submitted from here. Words are set with textContent. */
(function () {
  "use strict";
  var meta = document.querySelector('meta[name="csrf-token"]');
  var csrf = meta ? meta.content : "";
  function post(path) {
    return fetch(path, {method: "POST", credentials: "same-origin",
      headers: {"Content-Type": "application/json", "X-CSRF-Token": csrf}, body: "{}"})
      .then(function (r) { return r.json().catch(function () { return {}; }).then(function (j) { j.http = r.status; return j; }); })
      .catch(function () { return {ok: false, message: "Could not reach the app. Try again."}; });
  }
  function note(btn) {
    var box = btn.closest("#lost") || btn.closest("li") || btn.closest(".fx") || document;
    return box.querySelector("#lostmsg, [data-again-msg]") || document.getElementById("msg");
  }
  function run(btn, act, working) {
    var ref = btn.dataset.ref, out = note(btn);
    var url = act === "applied" ? "/api/needs/" + ref + "/applied" : "/api/review/" + ref + "/" + act;
    var all = btn.parentNode ? btn.parentNode.querySelectorAll("button") : [btn];
    Array.prototype.forEach.call(all, function (b) { b.disabled = true; });
    if (out) out.textContent = working;
    post(url).then(function (j) {
      var msg = j.message || (j.ok ? "Done." : "That did not work. Nothing was changed.");
      if (out) out.textContent = msg;
      if (!j.ok) { Array.prototype.forEach.call(all, function (b) { b.disabled = false; }); return; }
      if (act === "skip" || act === "applied") { var row = btn.closest("li, .fx"); if (row) row.hidden = true; else location.href = "/needs"; return; }
      if (btn.closest("#lost")) { var line = document.getElementById("lostline"); if (line) line.textContent = "Starting it again. This page shows the form when it is ready."; setTimeout(function () { location.href = "/needs"; }, 1500); }
    });
  }
  document.addEventListener("click", function (e) {
    var t = e.target instanceof Element ? e.target.closest(".js-again, .js-skipjob, .js-applied") : null;
    if (!t) return;
    e.preventDefault();
    if (t.classList.contains("js-again")) run(t, "reopen", "Starting it again...");
    else if (t.classList.contains("js-applied")) {
      if (window.JA && JA.confirm) JA.confirm("Mark this as applied? Only do this if you applied on the posting yourself.", "Yes, I applied").then(function (y) { if (y) run(t, "applied", "Saving..."); });
      else run(t, "applied", "Saving...");
    } else run(t, "skip", "Skipping...");
  });
})();
