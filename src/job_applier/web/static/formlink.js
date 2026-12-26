/* "No form found" (A114): "Give the form link" opens a one-field form for the link to the application form; the app
   saves it for this job and starts it again from there, then shows live status. "Dismiss" asks first, then says
   "Dismissed" with an Undo. Used on the Board, Applications, Needs you and the hand-off page. Nothing is ever
   submitted from here. Everything shown is set with textContent. */
(function () {
  "use strict";
  if (!window.JA) return;
  var JA = window.JA;

  function el(tag, cls, text) {
    var n = document.createElement(tag);
    if (cls) n.className = cls;
    if (text) n.textContent = text;
    return n;
  }
  function rowOf(btn) { return btn.closest(".nrow") || btn.closest("#lost") || btn.parentNode; }
  function say(row, text) {
    var m = row.querySelector("[data-again-msg], #lostmsg");
    if (m) m.textContent = text;
  }
  function allButtons(row) { return row.querySelectorAll(".nact button, .nact a.btn, #lost .btnrow button, #lost .btnrow a.btn, .nact summary"); }
  function lock(row, on) {
    Array.prototype.forEach.call(allButtons(row), function (b) { if (b.tagName === "BUTTON") b.disabled = on; });
  }

  /* After the app started it again: show the status and ask the app until the job is somewhere else. */
  function watch(btn, row) {
    var ref = btn.dataset.ref, tries = 0;
    var box = row.querySelector(".sform");
    if (box) box.remove();
    var old = row.querySelector(".signing");
    if (old) old.remove();
    var p = el("p", "signing", "Trying again from your link…");
    p.setAttribute("role", "status");
    row.appendChild(p);
    lock(row, true);
    (function tick() {
      tries++;
      JA.get("/api/needs/" + ref + "/state").then(function (j) {
        var working = ["filling", "tailoring", "selected"].indexOf(j.status) >= 0;
        if (j.http === 200 && !working) {
          if (!j.noform) { location.reload(); return; }
          p.textContent = "That link did not show a form either. You can try another link, open the posting, mark it as applied or dismiss it.";
          lock(row, false);
          btn.setAttribute("aria-expanded", "false");
          return;
        }
        if (tries > 60) { p.textContent = "Still working. This page updates by itself; you can leave it."; return; }
        if (j.status === "filling") p.textContent = "Trying again from your link… filling the form.";
        setTimeout(tick, 2000);
      });
    })();
  }

  function openForm(btn) {
    var row = rowOf(btn), open = row.querySelector(".sform");
    if (open) { open.querySelector("input").focus(); return; }
    var form = el("form", "sform");
    form.setAttribute("novalidate", "");
    var label = el("label", "sf-field"), t = el("span", "", "Paste the link to the application form (where the Apply button takes you)");
    var input = el("input");
    input.type = "text"; input.name = "url"; input.id = "fl-url-" + btn.dataset.ref;
    input.setAttribute("inputmode", "url"); input.setAttribute("autocapitalize", "off"); input.setAttribute("autocorrect", "off");
    input.autocomplete = "off"; input.spellcheck = false; input.placeholder = "https://";
    label.appendChild(t); label.appendChild(input);
    var err = el("p", "sf-err small"); err.setAttribute("role", "alert");
    var go = el("button", "primary", "Use this link"), no = el("button", "ghost", "Cancel");
    go.type = "submit"; no.type = "button";
    var btns = el("div", "sf-btns"); btns.appendChild(go); btns.appendChild(no);
    form.appendChild(label); form.appendChild(err); form.appendChild(btns);
    no.addEventListener("click", function () { form.remove(); btn.setAttribute("aria-expanded", "false"); btn.focus(); });
    form.addEventListener("submit", function (e) {
      e.preventDefault();
      err.textContent = "";
      var v = input.value.trim();
      if (!v) { err.textContent = "Paste the link first."; input.focus(); return; }
      go.disabled = true;
      JA.post("/api/needs/" + btn.dataset.ref + "/form-link", {url: v}).then(function (j) {
        if (!j.ok) { go.disabled = false; err.textContent = JA.words(j, "Could not use that link. Nothing was changed."); input.focus(); return; }
        watch(btn, row);
      });
    });
    btn.setAttribute("aria-expanded", "true");
    row.appendChild(form);
    input.focus();
  }

  function dismiss(btn) {
    var row = rowOf(btn), ref = btn.dataset.ref;
    JA.confirm("Dismiss this? It leaves Needs you. You can undo it right after.", "Dismiss").then(function (yes) {
      if (!yes) return;
      lock(row, true);
      JA.post("/api/needs/" + ref + "/dismiss", {}).then(function (j) {
        if (!j.ok) { lock(row, false); say(row, JA.words(j, "Could not dismiss it. Nothing was changed.")); return; }
        say(row, "");
        Array.prototype.forEach.call(row.querySelectorAll(".nact, #lost .btnrow, .sform, .signing"), function (n) { n.hidden = true; });
        var done = el("p", "dismissed"), u = el("button", "ghost", "Undo");
        done.setAttribute("role", "status");
        done.appendChild(el("span", "", "Dismissed. "));
        u.type = "button";
        u.addEventListener("click", function () {
          u.disabled = true;
          JA.post("/api/needs/" + ref + "/undismiss", {}).then(function (k) {
            if (!k.ok) { u.disabled = false; done.firstChild.textContent = JA.words(k, "Could not undo that. "); return; }
            location.reload();
          });
        });
        done.appendChild(u);
        row.appendChild(done);
        u.focus();
      });
    });
  }

  document.addEventListener("click", function (e) {
    var t = e.target instanceof Element ? e.target.closest(".js-formlink, .js-dismiss") : null;
    if (!t) return;
    e.preventDefault();
    if (t.classList.contains("js-formlink")) openForm(t); else dismiss(t);
  });
})();
