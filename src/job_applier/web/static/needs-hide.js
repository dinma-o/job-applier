/* "Needs you" on the Board can be hidden completely. The choice lives per device in localStorage as {refs: [...]}
   (the items present when hidden). On the Board this runs synchronously right after the block, so the block is
   removed before first paint (no flash, no layout jump). The way back is a toggle on the Needs you page.
   decide() is pure and also exported for the tests. New items never reopen it: the sidebar and tab-bar counts stay. */
(function (root) {
  "use strict";
  var KEY = "ja.needsHidden";

  /* stored: null or {refs: [...]}. Hidden whenever a valid choice is stored. */
  function decide(stored) {
    return { hidden: !!stored && Array.isArray(stored.refs) };
  }

  if (typeof module !== "undefined" && module.exports) { module.exports = { decide: decide }; return; }

  var store = null;
  try { store = JSON.parse(root.localStorage.getItem(KEY)); } catch (e) { store = null; }
  function save(v) { try { if (v) root.localStorage.setItem(KEY, JSON.stringify(v)); else root.localStorage.removeItem(KEY); } catch (e) { /* private mode */ } }
  function refsOf(el) { return (el.getAttribute("data-refs") || "").split(" ").filter(Boolean); }
  var hidden = decide(store).hidden;

  var blk = document.getElementById("needsblock");
  if (blk) {
    blk.classList.toggle("is-hidden", hidden);
    var x = document.getElementById("needshide");
    if (x) x.addEventListener("click", function () { save({ refs: refsOf(blk) }); blk.classList.add("is-hidden"); });
  }

  var tg = document.getElementById("needsboardtoggle");
  if (tg) {
    var paint = function () { tg.textContent = hidden ? "Show Needs you on the Board" : "Hide Needs you on the Board"; };
    paint();
    tg.addEventListener("click", function () { hidden = !hidden; save(hidden ? { refs: refsOf(tg) } : null); paint(); });
  }
})(typeof window !== "undefined" ? window : this);
