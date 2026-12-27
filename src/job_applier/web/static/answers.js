/* The hand-off page: answer the open questions here (A116) and keep the wait open while this page is in view.
   Text is set with textContent only. Answers go to POST /api/needs/<ref>/answers; the Mac fills them into the real
   page and carries on. Nothing is submitted from here. */
(function () {
  "use strict";
  var meta = document.querySelector('meta[name="csrf-token"]');
  var csrf = meta ? meta.content : "";
  var form = document.getElementById("answers");
  var live = document.getElementById("live");
  var ref = form ? form.dataset.ref : (live ? live.dataset.ref : "");
  if (!ref) return;

  function post(path, body) {
    return fetch(path, {method: "POST", credentials: "same-origin",
      headers: {"Content-Type": "application/json", "X-CSRF-Token": csrf}, body: JSON.stringify(body || {})})
      .then(function (r) { return r.json().catch(function () { return {}; }).then(function (j) { j.http = r.status; return j; }); })
      .catch(function () { return {ok: false, message: "Could not reach the app. Try again."}; });
  }

  /* Heartbeat: while this page is open and visible, the hand-off does not run out. */
  function beat() { if (!document.hidden) post("/api/needs/" + ref + "/heartbeat", {}); }
  beat();
  setInterval(beat, 60000);
  document.addEventListener("visibilitychange", beat);

  if (!form) return;
  var msg = document.getElementById("ansmsg"), btn = document.getElementById("sendanswers");

  function gather() {
    var answers = {}, remember = {};
    Array.prototype.forEach.call(form.querySelectorAll("fieldset.q"), function (fs) {
      var id = fs.dataset.id, kind = fs.dataset.kind;
      var ctl = fs.querySelectorAll("[data-q]");
      if (kind === "checkbox") { if (ctl[0] && ctl[0].checked) answers[id] = true; }
      else if (kind === "radio") { Array.prototype.forEach.call(ctl, function (r) { if (r.checked) answers[id] = r.value; }); }
      else if (ctl[0] && ctl[0].value.trim()) { answers[id] = ctl[0].value.trim(); }
      var rem = fs.querySelector("[data-rem]");
      if (rem && rem.checked) remember[id] = true;
    });
    return {answers: answers, remember: remember};
  }

  form.addEventListener("submit", function (e) {
    e.preventDefault();
    var body = gather();
    if (!Object.keys(body.answers).length) { msg.textContent = "Answer at least one question first."; return; }
    btn.disabled = true;
    msg.textContent = "Sending...";
    post("/api/needs/" + ref + "/answers", body).then(function (j) {
      if (j.ok) {
        msg.textContent = "Sent. The Mac is filling them in. If anything is still open, it asks again here.";
        setTimeout(function () { location.reload(); }, 6000);
      } else {
        msg.textContent = j.message || "That did not work. Nothing was sent.";
        btn.disabled = false;
      }
    });
  });
})();
