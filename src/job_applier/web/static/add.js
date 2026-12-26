/* Add a company: test the link, show what the app found, then save. Nothing is saved until Save is tapped. */
(function () {
  "use strict";
  var form = document.getElementById("addform");
  if (!form || !window.JA) return;
  var JA = window.JA;
  var name = document.getElementById("aname"), url = document.getElementById("aurl"), test = document.getElementById("atest");
  var res = document.getElementById("aresult"), row = document.getElementById("asave-row");
  var save = document.getElementById("asave"), edit = document.getElementById("aedit");
  var testId = "", busy = false;

  function show(text, cls, list) {
    res.className = "aresult " + (cls || "");
    res.textContent = "";
    var p = document.createElement("p");
    p.textContent = text;
    res.appendChild(p);
    if (list && list.length) {
      var ul = document.createElement("ul");
      list.forEach(function (t) { var li = document.createElement("li"); li.textContent = t; ul.appendChild(li); });
      res.appendChild(ul);
    }
  }
  function reset() { row.hidden = true; testId = ""; }
  name.addEventListener("input", reset);
  url.addEventListener("input", reset);
  edit.addEventListener("click", function () { reset(); res.textContent = ""; url.focus(); });

  function poll(id, tries) {
    JA.get("/api/companies/preview-status?id=" + encodeURIComponent(id)).then(function (j) {
      if (j.state === "running" && tries < 120) { setTimeout(function () { poll(id, tries + 1); }, 1500); return; }
      busy = false; test.disabled = false;
      if (j.state !== "done") { show(JA.words(j, "The test took too long. Try again."), "bad"); return; }
      if (!j.ok) { show(j.message || "The app could not read that page.", "bad"); return; }
      testId = id;
      var zero = !j.found;
      show(j.message + (zero ? " You can still save it; it will be checked every day." : ""), zero ? "warn2" : "good", j.samples);
      save.textContent = zero ? "Save anyway" : "Save company";
      row.hidden = false;
      save.focus();
    });
  }
  form.addEventListener("submit", function (e) {
    e.preventDefault();
    if (busy) return;
    busy = true; test.disabled = true; reset();
    show("Testing the link. This can take a minute.", "");
    JA.post("/api/companies/preview", {name: name.value, url: url.value}).then(function (j) {
      if (j.http === 200 && j.id) { poll(j.id, 0); return; }
      busy = false; test.disabled = false;
      show(j.message || JA.words(j), "bad");
    });
  });
  save.addEventListener("click", function () {
    save.disabled = true;
    JA.post("/api/companies/add", {name: name.value, url: url.value, test: testId}).then(function (j) {
      if (!j.ok) { save.disabled = false; show(JA.words(j), "bad"); return; }
      row.hidden = true;
      show(j.message, "good");
      var p = document.createElement("p"), a = document.createElement("a"), b = document.createElement("a");
      a.className = "btn primary"; a.href = "/companies/add"; a.textContent = "Add another";
      b.className = "btn ghostlink"; b.href = "/"; b.textContent = "Back to the Board";
      p.className = "btnrow"; p.appendChild(a); p.appendChild(b); res.appendChild(p);
      form.hidden = true;
    });
  });
})();
