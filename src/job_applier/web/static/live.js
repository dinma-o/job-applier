(function () {
  "use strict";
  var root = document.getElementById("live");
  if (!root) return;
  var ref = root.dataset.ref;
  var meta = document.querySelector('meta[name="csrf-token"]');
  var csrf = meta ? meta.content : "";
  var img = document.getElementById("frame"), status = document.getElementById("framestatus");
  var box = document.getElementById("typebox"), msg = document.getElementById("msg");
  var inflight = false, over = false, timer = null, hiddenAt = 0;

  function post(path, body) {
    return fetch(path, {method: "POST", credentials: "same-origin",
      headers: {"Content-Type": "application/json", "X-CSRF-Token": csrf}, body: JSON.stringify(body || {})})
      .then(function (r) { return r.json().catch(function () { return {}; }).then(function (j) { j.http = r.status; return j; }); });
  }
  function say(t) { if (msg) msg.textContent = t; }

  /* The page is gone (the app restarted, or it closed): swap to the one-line "Resume" state, no reload. */
  function gone() {
    fetch("/api/review/" + ref + "/state", {credentials: "same-origin", cache: "no-store"}).then(function (r) { return r.ok ? r.json() : {}; }).then(function (j) {
      var lost = document.getElementById("lost"), line = document.getElementById("lostline");
      if (j && j.reopen && !j.closed && lost) {
        if (line && j.line) line.textContent = j.line;
        root.hidden = true;
        lost.hidden = false;
      } else if (j && j.closed) {
        root.textContent = "";
        var p = document.createElement("p"); p.className = "warn"; p.textContent = "This posting has closed, so there is nothing to start again.";
        root.appendChild(p);
      } else {
        status.textContent = "This job is no longer waiting. Go back to Needs you.";
      }
    }).catch(function () { status.textContent = "This job is no longer waiting. Go back to Needs you."; });
  }

  function tick() {
    if (inflight || over) return;
    inflight = true;
    fetch("/api/live/" + ref + "/frame", {credentials: "same-origin", cache: "no-store"}).then(function (r) {
      if (r.status === 200) {
        return r.blob().then(function (b) {
          var old = img.src;
          img.src = URL.createObjectURL(b);
          if (old && old.indexOf("blob:") === 0) URL.revokeObjectURL(old);
          status.textContent = "";
        });
      }
      if (r.status === 409) { over = true; status.textContent = ""; gone(); return; }
      if (r.status === 503) {
        return r.json().catch(function () { return {}; }).then(function (j) {
          if (j && j.error === "hidden") { status.textContent = "The page is hidden on the Mac, so there is no picture. Use the questions above."; hiddenAt = Date.now(); }
          else status.textContent = "Waiting for the Mac...";
        });
      }
      status.textContent = "Waiting for the Mac...";
    }).catch(function () { status.textContent = "Cannot reach the Mac."; })
      .then(function () { inflight = false; if (!over) timer = setTimeout(tick, hiddenAt && Date.now() - hiddenAt < 6000 ? 5000 : 700); });
  }
  function soon() { if (timer) clearTimeout(timer); timer = setTimeout(tick, 350); }

  img.addEventListener("click", function (e) {
    var r = img.getBoundingClientRect();
    if (!r.width || !r.height) return;
    var x = Math.min(1, Math.max(0, (e.clientX - r.left) / r.width)), y = Math.min(1, Math.max(0, (e.clientY - r.top) / r.height));
    post("/api/live/" + ref + "/click", {x: x, y: y}).then(function (j) { if (j.http !== 200) say(j.message || "Tap not sent."); soon(); });
  });
  function typeNow() {
    var t = box.value;
    if (!t) return;
    post("/api/live/" + ref + "/type", {text: t}).then(function (j) {
      if (j.http === 200) { box.value = ""; say("Typed."); } else { say(j.message || "Not typed."); }
      soon();
    });
  }
  document.getElementById("typego").addEventListener("click", typeNow);
  box.addEventListener("keydown", function (e) { if (e.key === "Enter") { e.preventDefault(); typeNow(); } });
  document.getElementById("hidetext").addEventListener("change", function (e) { box.type = e.target.checked ? "password" : "text"; });
  root.addEventListener("click", function (e) {
    var t = e.target;
    if (!(t instanceof HTMLElement) || !t.classList.contains("js-key")) return;
    post("/api/live/" + ref + "/key", {key: t.dataset.key}).then(function (j) { if (j.http !== 200) say(j.message || "Not sent."); soon(); });
  });
  /* Under "See the page" the picture is only fetched while the section is open. */
  var see = document.getElementById("seepage");
  if (see) { see.addEventListener("toggle", function () { if (see.open) tick(); }); if (see.open) tick(); }
  else tick();
})();
