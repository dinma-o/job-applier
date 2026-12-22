"""Private web app: board, queue and hand-off for your own job search. Standard library only.

The server listens on 127.0.0.1 and nothing else. Phone access is Tailscale Serve (see ``./run web setup``).
Only ``worker.py`` touches Playwright; the HTTP threads never do.
"""
