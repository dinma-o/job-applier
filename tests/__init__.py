"""Test package. Importing it makes every browser the tests start run hidden.

A few tests exercise the attended flow (the code is told ``headless=False`` so it will ask a person for help),
which used to open a real Chromium window in front of whoever ran the suite. The code under test still receives
its own ``headless`` argument unchanged; only the browser process Playwright launches is forced to be hidden.
Set JOB_APPLIER_TESTS_SHOW_BROWSER=1 to see the windows when debugging a test.
"""

import os

if not os.environ.get("JOB_APPLIER_TESTS_SHOW_BROWSER"):
    try:
        from playwright.sync_api import BrowserType
    except ImportError:  # Playwright is optional; without it there is no browser to hide
        BrowserType = None

    if BrowserType is not None:
        def _hidden(original):
            def launch(self, *args, **kwargs):
                kwargs["headless"] = True
                return original(self, *args, **kwargs)
            launch.__wrapped__ = original
            return launch

        for _name in ("launch", "launch_persistent_context"):
            _orig = getattr(BrowserType, _name)
            if not hasattr(_orig, "__wrapped__"):  # patch once even if the package is imported twice
                setattr(BrowserType, _name, _hidden(_orig))
