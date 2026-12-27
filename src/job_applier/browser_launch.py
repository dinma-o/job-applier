"""How Chromium is launched, so the tool never takes over the screen (A115).

``[apply] browser_window`` decides:
  hidden (default)  new headless Chromium (the full browser without a window, not the old headless shell).
                    If a bot wall or CAPTCHA shows up, that one job is retried once in a window placed off screen.
  minimized         a headed window that is minimized through the DevTools protocol the moment it opens (A116).
                    (offscreen is the old name for it: macOS pulls an off-screen window back onto the screen.)
  visible           the old behaviour: a normal window on screen.

Screenshots (the live hand-off view) work in every mode. Attended runs, where you review the page in the window
yourself, stay visible. Nothing here hides a bot wall from the site: it only decides where the window lives."""
from __future__ import annotations

MODES = ("hidden", "minimized", "offscreen", "visible")
DEFAULT_MODE = "hidden"
# A minimized page may be throttled; these keep rendering and timers (and so the live view's screenshots) going.
MINIMIZED_ARGS = ["--window-size=1280,900", "--disable-renderer-backgrounding",
                  "--disable-backgrounding-occluded-windows", "--disable-background-timer-throttling"]
OFFSCREEN_ARGS = MINIMIZED_ARGS  # kept for older callers

_mode = DEFAULT_MODE


def configure(mode: str) -> str:
    """Set the process-wide mode (called when settings load). Unknown values fall back to the default."""
    global _mode
    mode = (mode or "").strip().lower()
    _mode = mode if mode in MODES else DEFAULT_MODE
    return _mode


def get_mode() -> str:
    return _mode


def launch_kwargs(*, offscreen: bool = False, visible_needed: bool = False, force_hidden: bool = False,
                  mode: str | None = None) -> dict:
    """Keyword arguments for ``chromium.launch`` / ``launch_persistent_context``.

    ``offscreen``: the bot-wall retry (headed, off screen). ``visible_needed``: an attended run the owner reviews
    in the window. ``force_hidden``: an explicit ``--headless`` request."""
    mode = mode or _mode
    if force_hidden:
        return _hidden()
    if offscreen or mode in ("offscreen", "minimized"):
        return {"headless": False, "args": list(MINIMIZED_ARGS)}
    if visible_needed or mode == "visible":
        return {"headless": False}
    return _hidden()


def _hidden() -> dict:
    # channel="chromium" selects the full Chromium build in "new headless" mode (the default headless=True would
    # use the separate old headless shell, which sites detect more easily).
    return {"headless": True, "channel": "chromium"}


def can_escalate(kwargs: dict) -> bool:
    """True when this launch was headless, so an off-screen window is a different thing to try."""
    return bool(kwargs.get("headless"))


def _minimize_page(ctx, page) -> bool:
    """Minimize the window that holds ``page`` (Browser.getWindowForTarget + Browser.setWindowBounds). Never raises."""
    try:
        cdp = ctx.new_cdp_session(page)
        try:
            win = cdp.send("Browser.getWindowForTarget")
            cdp.send("Browser.setWindowBounds", {"windowId": win["windowId"], "bounds": {"windowState": "minimized"}})
        finally:
            try:
                cdp.detach()
            except Exception:  # noqa: BLE001
                pass
        return True
    except Exception:  # noqa: BLE001
        return False


def frontmost_app() -> str:
    """Display name of the frontmost macOS app ("" when unknown). Uses lsappinfo, which needs no permission."""
    import re
    import subprocess
    try:
        asn = subprocess.run(["lsappinfo", "front"], capture_output=True, text=True, timeout=3).stdout.strip()
        out = subprocess.run(["lsappinfo", "info", "-only", "name", asn], capture_output=True, text=True, timeout=3).stdout
        m = re.search(r'="([^"]+)"', out)
        return m.group(1) if m else ""
    except Exception:  # noqa: BLE001
        return ""


def restore_front(previous: str) -> bool:
    """A headed Chromium activates itself when it launches (macOS gives no way to stop that). Once its window is
    minimized, hand the focus back to the app that had it. Never raises; no-op when that app is unknown."""
    import subprocess
    if not previous or previous in ("loginwindow",) or "Chrom" in previous:
        return False
    try:
        return subprocess.run(["open", "-a", previous], capture_output=True, timeout=5).returncode == 0
    except Exception:  # noqa: BLE001
        return False


def _on_new_page(ctx, page, previous_front: str) -> None:
    import time
    _minimize_page(ctx, page)
    for _ in range(3):  # Chromium raises itself a moment after a tab opens: give the focus back each time
        time.sleep(0.35)
        if "Chrom" in frontmost_app():
            restore_front(previous_front)


def hide_window(ctx, previous_front: str = "") -> None:
    """Minimize every window of a headed context now, and any page it opens later, then give the focus back."""
    for pg in list(ctx.pages):
        _minimize_page(ctx, pg)
    try:
        ctx.on("page", lambda pg: _on_new_page(ctx, pg, previous_front))
    except Exception:  # noqa: BLE001
        pass
    restore_front(previous_front)


def needs_minimize(kwargs: dict) -> bool:
    return not kwargs.get("headless", False) and any("--disable-renderer-backgrounding" in a for a in kwargs.get("args", []))
