"""How Chromium is launched, so the tool never takes over the screen (A115).

``[apply] browser_window`` decides:
  hidden (default)  new headless Chromium (the full browser without a window, not the old headless shell).
                    If a bot wall or CAPTCHA shows up, that one job is retried once in a window placed off screen.
  offscreen         a normal (headed) window parked far off screen.
  visible           the old behaviour: a normal window on screen.

Screenshots (the live hand-off view) work in every mode. Attended runs, where you review the page in the window
yourself, stay visible. Nothing here hides a bot wall from the site: it only decides where the window lives."""
from __future__ import annotations

MODES = ("hidden", "offscreen", "visible")
DEFAULT_MODE = "hidden"
OFFSCREEN_ARGS = ["--window-position=-32000,-32000", "--window-size=1280,900"]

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
    if offscreen or mode == "offscreen":
        return {"headless": False, "args": list(OFFSCREEN_ARGS)}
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
