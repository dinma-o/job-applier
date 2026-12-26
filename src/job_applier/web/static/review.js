(function () {
  "use strict";
  var root = document.getElementById("rv");
  if (!root || !window.JA) return;
  var JA = window.JA, ref = root.dataset.ref, blocked = root.dataset.blocked === "1";
  function $(id) { return document.getElementById(id); }
  var sub = $("submitbtn"), ack = $("ack"), sheet = $("submitsheet"), word = $("word"), go = $("dosubmit"), out = $("outcome");
  var hint = $("submithint"), actmsg = $("actmsg"), skipmsg = $("skipmsg");
  var dead = !!(sub && sub.disabled);
  var boxes = Array.prototype.slice.call(document.querySelectorAll("input[data-ackid]"));

  /* A result goes next to the button that caused it (and is announced there). */
  function say(node, text, bad) {
    if (!node) return;
    node.textContent = text || "";
    node.classList.toggle("bad", !!bad);
  }

  function gate() {
    if (!sub || dead) return;
    var left = boxes.filter(function (b) { return !b.checked; }).length;
    var needAck = blocked && !(ack && ack.checked);
    sub.disabled = needAck || left > 0;
    if (!hint) return;
    if (needAck && left) hint.textContent = "Submit is off. Fill the empty required fields and tick that box, and tick " + left + " more above.";
    else if (needAck) hint.textContent = "Submit is off. Fill the empty required fields in the live view, then tick the box above.";
    else if (left) hint.textContent = "Submit is off. Tick the " + left + " remaining " + (left === 1 ? "answer" : "answers") + " above to unlock it.";
    else hint.textContent = "";
  }
  if (dead && hint && !hint.textContent) hint.textContent = "Submit is off here.";
  gate();
  if (ack) ack.addEventListener("change", gate);
  boxes.forEach(function (b) { b.addEventListener("change", gate); });

  var reo = $("reopenbtn");
  var watching = null;  // the node next to the button that started something: it hears what happens next
  function poll() {
    fetch("/api/review/" + ref + "/state", {credentials: "same-origin", cache: "no-store"}).then(function (r) { return r.ok ? r.json() : null; }).then(function (j) {
      if (!j) return;
      var line = j.message ? j.label + ": " + j.message : j.label;
      out.textContent = line;
      out.dataset.status = j.status;
      if (watching) say(watching, line);
      if (j.status === "filling" || j.status === "tailoring") { setTimeout(poll, 2500); }
      else if (reo && j.status === "ready_to_review" && !j.reopen) { window.location.reload(); }
    }).catch(function () { setTimeout(poll, 4000); });
  }

  if (reo) reo.addEventListener("click", function () {
    var node = $("reopenmsg");
    reo.disabled = true;
    say(node, "Re-opening...");
    JA.post("/api/review/" + ref + "/reopen", {}).then(function (j) {
      say(node, j.message || (j.ok ? "Re-opening..." : JA.words(j, "Could not re-open it. Try again.")), !j.ok);
      if (j.ok) { out.dataset.status = "filling"; watching = node; setTimeout(poll, 1200); } else { reo.disabled = false; }
    });
  });

  if (sub && word && go) sub.addEventListener("click", function () { word.value = ""; go.disabled = true; $("smsg").textContent = ""; sheet.hidden = false; word.focus(); });
  Array.prototype.forEach.call(document.querySelectorAll(".js-close"), function (b) { b.addEventListener("click", function () { sheet.hidden = true; if (sub) sub.focus(); }); });
  if (word && go) word.addEventListener("input", function () { go.disabled = word.value.trim() !== "submit"; });

  if (go) go.addEventListener("click", function () {
    go.disabled = true;
    JA.post("/api/review/" + ref + "/submit", {confirm: word.value.trim(), ack: !!(ack && ack.checked), plan: root.dataset.plan || "",
      acks: boxes.filter(function (b) { return b.checked; }).map(function (b) { return b.dataset.ackid; })}).then(function (j) {
      if (j.http === 200 || j.http === 202) {
        sheet.hidden = true;
        say(actmsg, j.message || "Sending...");
        watching = actmsg;
        setTimeout(poll, 1200);
      } else {
        $("smsg").textContent = JA.words(j, "That was not sent. Nothing was submitted."); go.disabled = false;
        if (/Refresh and re-check/.test(j.message || "")) offerRecheck();
      }
    });
  });
  function offerRecheck() {
    var b = $("recheckbtn");
    if (!b) {
      b = document.createElement("button"); b.type = "button"; b.id = "recheckbtn"; b.className = "ghost";
      b.textContent = "Refresh and re-check"; $("smsg").parentNode.appendChild(b);
      b.addEventListener("click", function () {
        b.disabled = true;
        JA.post("/api/review/" + ref + "/recheck", {}).then(function (j) {
          b.disabled = false; $("smsg").textContent = j.message || (j.ok ? "Re-checked." : JA.words(j, "Could not re-check. Nothing was changed."));
          if (j.ok) setTimeout(function () { window.location.reload(); }, 2500);
        });
      });
    }
  }

  function simple(id, act, node, ask, okLabel) {
    var b = $(id);
    if (!b) return;
    function run() {
      b.disabled = true;
      say(node, "Working...");
      JA.post("/api/review/" + ref + "/" + act, {}).then(function (j) {
        b.disabled = false;
        say(node, j.message || (j.ok ? "Done." : JA.words(j, "That did not work. Nothing was changed.")), !j.ok);
        if (j.ok) { watching = node; setTimeout(poll, 500); }
      });
    }
    b.addEventListener("click", function () {
      if (!ask) return run();
      JA.confirm(ask, okLabel).then(function (yes) { if (yes) run(); });
    });
  }
  simple("holdbtn", "hold", actmsg, "");
  simple("skipbtn", "skip", skipmsg, "Skip this job? It leaves your list and nothing is sent.", "Skip it");
  if (out && out.dataset.status === "filling") poll();
})();
