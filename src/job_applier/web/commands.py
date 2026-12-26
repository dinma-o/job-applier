"""`./run web [run|setup|pair|devices]`."""

from __future__ import annotations

import re
import shutil
import subprocess
from pathlib import Path
from typing import Callable

from . import auth
from .server import BIND_HOST, App, BindRefused, make_server

MAC_TAILSCALE = "/Applications/Tailscale.app/Contents/MacOS/Tailscale"


def find_tailscale() -> str:
    return shutil.which("tailscale") or (MAC_TAILSCALE if Path(MAC_TAILSCALE).exists() else "")


def _run_ro(runner: Callable, exe: str, *args: str) -> tuple[int, str]:
    try:
        p = runner([exe, *args], capture_output=True, text=True, timeout=10)
        return p.returncode, (p.stdout or "") + (p.stderr or "")
    except Exception as e:  # noqa: BLE001
        return 1, type(e).__name__


def setup_report(port: int, app_url: str, *, runner: Callable = subprocess.run, find: Callable[[], str] = find_tailscale) -> list[str]:
    """Read-only checks (`tailscale status`, `tailscale serve status`) plus the steps to do. Changes nothing."""
    out = ["Private web app: one-time setup", "",
           "1. Install Tailscale on this Mac and on your iPhone and sign in to the SAME account.",
           f"2. On the Mac, once:   tailscale serve --bg {port}",
           "   (never use `tailscale funnel`: that would open the app to the internet)",
           "3. Start the app:       ./run web",
           "4. On the iPhone, open your https://<mac-name>.<tailnet>.ts.net address in Safari.",
           "5. Pair it: run `./run web pair` on the Mac and type the 6-digit code on the phone.", ""]
    exe = find()
    if not exe:
        out.append("Check: the tailscale command was not found (install Tailscale, then run this again).")
        return out
    out.append(f"Check: tailscale command found at {exe}")
    code, text = _run_ro(runner, exe, "status")
    out.append("Check: tailscale status: " + ("connected" if code == 0 and text.strip() else "not running or not signed in"))
    code, text = _run_ro(runner, exe, "serve", "status")
    url = re.search(r"https://[A-Za-z0-9.-]+\.ts\.net", text) if code == 0 else None
    if url and str(port) in text:
        out.append(f"Check: serve is active for port {port}: {url.group(0)}")
        if app_url.rstrip("/") != url.group(0):
            out.append(f'To use it in alerts, add to config/settings.toml under [web]:   app_url = "{url.group(0)}"')
    else:
        out.append(f"Check: serve is not active for port {port}: run step 2.")
    return out


def _warm_board_cache(app: App) -> None:
    """Build the Board once in the background at start, so the first click after a restart is fast
    (the rule cache in pipeline/filter.py starts empty). Best effort: a failure here only means a slow first load."""
    import threading

    def warm() -> None:
        try:
            from . import board

            db = app.db()
            try:
                board.board_rows(db, app.criteria(), scorer=board.profile_scorer(app.settings))
            finally:
                db.close()
        except Exception:  # noqa: BLE001
            pass

    threading.Thread(target=warm, name="board-warm", daemon=True).start()


def run_command(ctx, *, out: Callable[[str], None] = print) -> int:
    a = ctx.args
    s = ctx.settings
    action = getattr(a, "action", "run") or "run"
    if getattr(a, "func_name", "") == "web-devices":
        action = "devices"
    data_dir = s.data_dir
    if action == "setup":
        for line in setup_report(s.web.port, s.web.app_url):
            out(line)
        return 0
    if action == "pair":
        code = auth.Pairing(data_dir).new_code()
        out(f"Pairing code: {code}")
        out(f"Valid {auth.CODE_MINUTES} minutes, one use. Open the app on the new device and enter it at /pair.")
        return 0
    if action == "devices":
        store = auth.DeviceStore(data_dir)
        if a.revoke_all:
            out(f"revoked {auth.revoke_all_devices(data_dir)} device(s); every paired phone must pair again")
        elif a.revoke:
            ok = store.revoke(a.revoke)
            out(f"revoked {a.revoke}" if ok else f"no device {a.revoke}")
            if ok:
                auth.AuditLog(data_dir).write("cli", "revoke", a.revoke)
            return 0 if ok else 1
        for d in store.list():
            out(f"  {d.id}  {d.label:24} paired {d.created_at[:16]}  last seen {d.last_seen[:16]}")
        if not store.list():
            out("No paired devices. Run `./run web pair`.")
        return 0
    # run
    from .worker import Worker

    worker = None
    if s.web.worker and not a.no_worker:
        worker = Worker(s)
    app = App(s, data_dir, worker=worker)
    port = a.port if getattr(a, "port", None) is not None else s.web.port
    try:
        srv = make_server(app, BIND_HOST, port)
    except BindRefused as e:
        out(str(e))
        return 1
    except OSError as e:
        out(f"cannot listen on {BIND_HOST}:{port}: {e.strerror or type(e).__name__}")
        return 1
    if worker is not None:
        worker.start()
    _warm_board_cache(app)
    out(f"Private web app on http://{BIND_HOST}:{port} (this Mac only). "
        + ("Worker on." if worker else "Viewing only (no worker)."))
    out("Phone: `tailscale serve --bg %d` once, then open your ts.net address. `./run web setup` shows the steps." % port)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        srv.server_close()
        if worker is not None:
            worker.stop()
    return 0
