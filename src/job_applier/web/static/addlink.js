/* "Add jobs by link": the panel on Discover and Applications. Posts the pasted lines (or the CSV file's text) as JSON with
   the CSRF header (JA.post), then polls /api/links/status. Everything shown is set with textContent. */
(function () {
  "use strict";
  var sheet = document.getElementById("alsheet");
  if (!sheet || !window.JA) return;
  function $(id) { return document.getElementById(id); }
  function el(tag, cls, text) { var n = document.createElement(tag); if (cls) n.className = cls; if (text) n.textContent = text; return n; }
  var csvText = "", timer = null, added = 0, opener = null;

  function show(n, on) { n.hidden = !on; }
  function reset() {
    csvText = ""; $("al-text").value = ""; $("al-file").value = ""; $("al-fileinfo").textContent = ""; $("al-msg").textContent = "";
    $("al-results").textContent = ""; show($("al-form"), true); show($("al-prog"), false); show($("al-after"), false);
    $("al-go").disabled = false; added = 0;
  }
  function open(e) {
    opener = e && e.currentTarget; if (!timer && $("al-after").hidden === false) reset();
    show(sheet, true); $("al-text").focus();
  }
  function close() {
    show(sheet, false); if (timer) return;
    if (added && document.getElementById("appsroot")) location.reload();
    if (opener && opener.focus) opener.focus();
  }
  Array.prototype.forEach.call(document.querySelectorAll(".js-addlink"), function (b) { b.addEventListener("click", open); });
  Array.prototype.forEach.call(sheet.querySelectorAll(".js-close"), function (b) { b.addEventListener("click", close); });
  sheet.addEventListener("click", function (e) { if (e.target === sheet) close(); });
  sheet.addEventListener("keydown", function (e) { if (e.key === "Escape") close(); });
  $("al-more").addEventListener("click", reset);

  $("al-file").addEventListener("change", function () {
    var f = this.files && this.files[0]; csvText = ""; $("al-msg").textContent = "";
    if (!f) { $("al-fileinfo").textContent = ""; return; }
    if (f.size > 1000000) { $("al-fileinfo").textContent = "That file is over 1 MB. Split it into smaller files."; this.value = ""; return; }
    var rd = new FileReader();
    rd.onload = function () { csvText = String(rd.result || ""); $("al-fileinfo").textContent = f.name + " is ready. It is used instead of the box above."; };
    rd.onerror = function () { $("al-fileinfo").textContent = "That file could not be read."; };
    rd.readAsText(f);
  });

  function row(r) {
    var li = el("li", "alrow al-" + r.status);
    var main = el("div", "almain");
    var head = (r.company ? r.company + " · " : "") + (r.title || r.raw || r.url || "Row " + r.n);
    main.appendChild(el("b", "", head.slice(0, 120)));
    var msg = {waiting: "Waiting", added: "Added to Picked", unreadable: "Couldn't read the posting. Added to Picked anyway.",
               duplicate: "Already on your board" + (r.board_status ? " (" + r.board_status + ")" : ""), invalid: r.message || "Not usable"}[r.status] || "";
    main.appendChild(el("span", "alst", msg));
    (r.warnings || []).forEach(function (w) { if (r.status === "added") main.appendChild(el("span", "lkwarn", w)); });
    li.appendChild(main);
    var act = el("div", "alact");
    if (r.ref && (r.status === "added" || r.status === "unreadable" || (r.status === "duplicate" && r.in_apps))) {
      var a = el("a", "alink", "Open in Applications"); a.href = "/applications#a-" + r.ref; act.appendChild(a);
    } else if (r.ref && r.status === "duplicate") {
      var d = el("a", "alink", "View in Discover"); d.href = "/discover?ref=" + encodeURIComponent(r.ref); act.appendChild(d);
      if (r.pickable) {
        var p = el("button", "primary alpick", "Pick"); p.type = "button";
        p.addEventListener("click", function () {
          p.disabled = true;
          JA.post("/api/select", {refs: [r.ref]}).then(function (j) {
            var ok = j.accepted && j.accepted.indexOf(r.ref) >= 0;
            var bad = (j.refused || [])[0];
            act.textContent = ""; var s = el("span", "alst", ok ? "Picked" : (bad ? bad.message : JA.words(j)));
            act.appendChild(s);
            if (ok) { var l = el("a", "alink", "Open in Applications"); l.href = "/applications#a-" + r.ref; act.appendChild(l); }
          });
        });
        act.appendChild(p);
      }
    }
    li.appendChild(act);
    return li;
  }
  function paint(s) {
    var ul = $("al-results"); ul.textContent = "";
    (s.results || []).forEach(function (r) { if (r.status !== "waiting" || s.state === "running") ul.appendChild(row(r)); });
    $("al-line").firstChild.textContent = s.line || "";
    $("al-fill").style.width = (s.total ? Math.round(100 * s.done / s.total) : 0) + "%";
    added = s.added + s.unreadable;
  }
  function poll(id) {
    JA.get("/api/links/status?id=" + encodeURIComponent(id)).then(function (s) {
      if (s.state === "none" || s.http === 0) { timer = null; $("al-msg").textContent = "Lost track of that batch. Reload the page."; show($("al-after"), true); return; }
      paint(s);
      if (s.state === "done") {
        timer = null; show($("al-after"), true); $("al-msg").textContent = s.error || "";
        document.dispatchEvent(new Event("ja:refresh"));
      } else timer = setTimeout(function () { poll(id); }, 1000);
    });
  }
  $("al-go").addEventListener("click", function () {
    var text = $("al-text").value, body = csvText ? {csv: csvText} : {text: text};
    if (!csvText && !text.trim()) { $("al-msg").textContent = "Paste at least one link, or choose a CSV file."; return; }
    $("al-go").disabled = true; $("al-msg").textContent = "";
    JA.post("/api/links/add", body).then(function (j) {
      if (!j.ok) { $("al-go").disabled = false; $("al-msg").textContent = JA.words(j); return; }
      show($("al-form"), false); show($("al-prog"), true);
      $("al-line").firstChild.textContent = "Adding " + j.total + (j.total === 1 ? " link" : " links") + "...";
      timer = setTimeout(function () { poll(j.id); }, 300);
    });
  });
})();
