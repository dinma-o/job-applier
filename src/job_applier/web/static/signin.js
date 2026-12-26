/* Keychain sign-in in the page (A112): "Save login" opens a form, "Create account" asks once, and either one then
   waits ("Signing in...") and reloads when the job moves to its next state. Used on the Board, Applications,
   Needs you and the hand-off page. The password is only ever in the form field: it is cleared as soon as it is
   sent, never put in the page, a URL, storage or a log. Everything shown is set with textContent. */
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
  function field(label, input, id) {
    var wrap = el("label", "sf-field"), t = el("span", "", label);
    input.id = id;
    wrap.appendChild(t); wrap.appendChild(input);
    return wrap;
  }
  function slot(btn) {
    var row = btn.closest(".nrow") || btn.parentNode;
    return {row: row, msg: row.querySelector("[data-again-msg]")};
  }
  function say(btn, text) { var m = slot(btn).msg; if (m) m.textContent = text; }

  /* After a send: show "Signing in..." and ask the app what the job waits for until it is something else. */
  function waitNext(btn, kind, working) {
    var s = slot(btn), tries = 0;
    var box = s.row.querySelector(".sform");
    if (box) box.remove();
    var old = s.row.querySelector(".signing");
    if (old) old.remove();
    var p = el("p", "signing", working);
    p.setAttribute("role", "status");
    s.row.appendChild(p);
    btn.disabled = true;
    (function tick() {
      tries++;
      JA.get("/api/needs/" + btn.dataset.ref + "/state").then(function (j) {
        if (j.http === 200 && (!j.waiting || j.kind !== kind)) { location.reload(); return; }
        if (tries > 45) { p.textContent = "Still working. This page updates by itself; you can leave it."; return; }
        setTimeout(tick, 2000);
      });
    })();
  }

  function openForm(btn) {
    var s = slot(btn), open = s.row.querySelector(".sform");
    if (open) { open.querySelector("input").focus(); return; }
    var host = btn.dataset.host || "this site", failed = btn.dataset.form === "sign_in_failed";
    var form = el("form", "sform");
    form.setAttribute("autocomplete", "on");
    form.setAttribute("novalidate", "");
    form.appendChild(el("h3", "", failed ? host + " rejected the saved login: enter it again" : "Save your login for " + host));
    var email = el("input"), pw = el("input");
    email.type = "email"; email.name = "email"; email.autocomplete = "username"; email.required = true;
    email.setAttribute("autocapitalize", "off"); email.spellcheck = false;
    pw.type = "password"; pw.name = "password"; pw.autocomplete = "current-password"; pw.required = true;
    form.appendChild(field("Email", email, "sf-email-" + btn.dataset.ref));
    form.appendChild(field("Password", pw, "sf-pw-" + btn.dataset.ref));
    form.appendChild(el("p", "sf-note small", "Saved only in this Mac's Keychain, for " + host + " only. Never shown again."));
    var err = el("p", "sf-err small"); err.setAttribute("role", "alert");
    var go = el("button", "primary", "Save login"), no = el("button", "ghost", "Cancel");
    go.type = "submit"; no.type = "button";
    var row = el("div", "sf-btns"); row.appendChild(go); row.appendChild(no);
    form.appendChild(err); form.appendChild(row);
    no.addEventListener("click", function () { form.remove(); btn.setAttribute("aria-expanded", "false"); btn.focus(); });
    form.addEventListener("submit", function (e) {
      e.preventDefault();
      err.textContent = "";
      if (!email.value.trim() || !pw.value) { err.textContent = "Enter the email and the password."; (email.value.trim() ? pw : email).focus(); return; }
      go.disabled = true;
      var req = JA.post("/api/needs/" + btn.dataset.ref + "/save-login", {email: email.value.trim(), password: pw.value});
      pw.value = "";  // out of the page as soon as it is sent
      req.then(function (j) {
        if (!j.ok) { go.disabled = false; err.textContent = JA.words(j, "Could not save the login. Try again."); pw.focus(); return; }
        waitNext(btn, btn.dataset.form, "Signing in…");
      });
    });
    btn.setAttribute("aria-expanded", "true");
    s.row.appendChild(form);
    email.focus();
  }

  document.addEventListener("click", function (e) {
    var t = e.target instanceof Element ? e.target.closest(".js-login, .js-acct") : null;
    if (!t) return;
    e.preventDefault();
    if (t.classList.contains("js-login")) { openForm(t); return; }
    var all = t.parentNode.querySelectorAll("button");
    Array.prototype.forEach.call(all, function (b) { b.disabled = true; });
    JA.post("/api/needs/" + t.dataset.ref + "/create-account", {confirm: true}).then(function (j) {
      if (!j.ok) { Array.prototype.forEach.call(all, function (b) { b.disabled = false; }); say(t, JA.words(j, "Could not do that. Try again.")); return; }
      waitNext(t, "create_account_confirm", "Creating the account…");
    });
  });
})();
