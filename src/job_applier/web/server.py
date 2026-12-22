"""The HTTP server: 127.0.0.1 only, device-cookie auth, CSRF, security headers. No Playwright in this module."""

from __future__ import annotations

import json
import logging
import re
import threading
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from .. import config, manual_only
from ..apply import handoff
from ..config import Settings
from ..db import Database
from . import auth, board, views

log = logging.getLogger("job_applier.web")

BIND_HOST = "127.0.0.1"
STATIC_DIR = Path(__file__).resolve().parent / "static"
STATIC_TYPES = {".css": "text/css; charset=utf-8", ".js": "text/javascript; charset=utf-8"}
MAX_BODY = 64 * 1024
CSP = ("default-src 'self'; img-src 'self' data: blob:; style-src 'self' 'unsafe-inline'; script-src 'self'; "
       "frame-ancestors 'none'")
HEADERS = {"Content-Security-Policy": CSP, "X-Content-Type-Options": "nosniff", "Referrer-Policy": "same-origin",
           "Cache-Control": "no-store"}
_PROXY_HEADERS = ("Tailscale-User-Login", "X-Forwarded-For", "X-Forwarded-Proto", "X-Forwarded-Host", "Forwarded",
                  "X-Real-Ip")


class BindRefused(ValueError):
    """The app only ever listens on 127.0.0.1."""


@dataclass
class App:
    settings: Settings
    data_dir: Path
    worker: object | None = None  # a worker.Worker, or None for viewing only
    pairing: auth.Pairing = field(default=None)  # type: ignore[assignment]
    devices: auth.DeviceStore = field(default=None)  # type: ignore[assignment]
    limiter: auth.PairLimiter = field(default_factory=auth.PairLimiter)
    audit: auth.AuditLog = field(default=None)  # type: ignore[assignment]
    criteria_loader: object = None

    def __post_init__(self):
        self.pairing = self.pairing or auth.Pairing(self.data_dir)
        self.devices = self.devices or auth.DeviceStore(self.data_dir)
        self.audit = self.audit or auth.AuditLog(self.data_dir)

    def db(self) -> Database:  # one connection per request thread
        return Database(self.data_dir / "jobs.db")

    def criteria(self):
        try:
            return (self.criteria_loader or config.load_criteria)(self.settings)
        except Exception:  # noqa: BLE001 - a missing criteria file means no extra rule, never a crash
            from ..models import Criteria
            return Criteria()

    def allowed_hosts(self) -> set[str]:
        hosts = {"127.0.0.1", "localhost"}
        url = urlsplit(self.settings.web.app_url or "")
        if url.hostname:
            hosts.add(url.hostname.lower())
        return hosts


def make_server(app: App, host: str = BIND_HOST, port: int | None = None) -> ThreadingHTTPServer:
    if host != BIND_HOST:
        raise BindRefused(f"refusing to listen on {host!r}: this app binds 127.0.0.1 only (use Tailscale Serve for the phone)")
    srv = ThreadingHTTPServer((host, app.settings.web.port if port is None else port), Handler)
    srv.daemon_threads = True
    srv.app = app  # type: ignore[attr-defined]
    return srv


def serve_in_thread(srv: ThreadingHTTPServer) -> threading.Thread:
    t = threading.Thread(target=lambda: srv.serve_forever(poll_interval=0.05), name="job-applier-http", daemon=True)
    t.start()
    return t


class Handler(BaseHTTPRequestHandler):
    server_version = "JobApplierWeb"
    sys_version = ""
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):  # no request lines (they may carry refs); the audit log is the record
        pass

    # ------------------------------------------------------------ plumbing

    @property
    def app(self) -> App:
        return self.server.app  # type: ignore[attr-defined]

    def _send(self, status: int, body: bytes | str, ctype: str = "text/html; charset=utf-8",
              extra: dict[str, str] | None = None, cookie: str = "") -> None:
        data = body.encode() if isinstance(body, str) else body
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Connection", "close")  # unread request bodies on early refusals must not leak into the next request
        self.close_connection = True
        for k, v in HEADERS.items():
            self.send_header(k, v)
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        if cookie:
            self.send_header("Set-Cookie", cookie)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(data)

    def _json(self, status: int, obj: dict, cookie: str = "") -> None:
        self._send(status, json.dumps(obj), "application/json", cookie=cookie)

    def _redirect(self, where: str, cookie: str = "") -> None:
        self._send(303, "", extra={"Location": where}, cookie=cookie)

    def _secure(self) -> bool:
        return (self.headers.get("X-Forwarded-Proto") or "").lower() == "https"

    def _is_local(self) -> bool:
        """Truly local: loopback peer, no proxy headers, Host is a loopback name."""
        if self.client_address[0] != "127.0.0.1" or any(self.headers.get(h) for h in _PROXY_HEADERS):
            return False
        host = (self.headers.get("Host") or "").rsplit(":", 1)[0].lower()
        return host in ("127.0.0.1", "localhost")

    def _host_ok(self) -> bool:
        host = (self.headers.get("Host") or "")
        name = host.rsplit(":", 1)[0].lower() if not host.startswith("[") else ""
        return name in self.app.allowed_hosts() or name.endswith(".ts.net")

    @staticmethod
    def _norm_host(value: str, scheme: str = "") -> str:
        """Lowercase host[:port] with the scheme's default port dropped (Safari sends no port for https)."""
        value = (value or "").strip().lower()
        for suffix in (":443", ":80"):
            if value.endswith(suffix):
                value = value[: -len(suffix)]
        return value

    def _effective_hosts(self) -> set[str]:
        """The names this request was addressed to. Behind `tailscale serve` the browser's host can arrive as
        X-Forwarded-Host (or Host may be rewritten), so accept either, but only names _host_ok would accept."""
        names = {self._norm_host(self.headers.get("Host") or "")}
        fwd = (self.headers.get("X-Forwarded-Host") or "").split(",")[0]
        if fwd and self.client_address[0] == "127.0.0.1":
            names.add(self._norm_host(fwd))
        allowed = self.app.allowed_hosts()
        return {n for n in names if n and (n.rsplit(":", 1)[0] in allowed or n.rsplit(":", 1)[0].endswith(".ts.net"))}

    def _origin_ok(self) -> bool:
        origin = self.headers.get("Origin")
        if origin is None:
            return True
        if origin == "null":
            # Safari sends Origin: null on same-site form posts in some privacy modes. Accept it only when the
            # browser itself vouches the request came from this site (Fetch Metadata); cross-site posts say
            # cross-site or same-site, and old browsers that omit the header are refused.
            return (self.headers.get("Sec-Fetch-Site") or "").lower() == "same-origin"
        parts = urlsplit(origin)
        return self._norm_host(parts.netloc) in self._effective_hosts()

    def _token(self) -> str:
        for part in (self.headers.get("Cookie") or "").split(";"):
            k, _, v = part.strip().partition("=")
            if k == auth.COOKIE:
                return v
        return ""

    def _body(self) -> bytes:
        try:
            n = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            n = 0
        return self.rfile.read(min(max(n, 0), MAX_BODY))

    def _json_body(self) -> dict:
        try:
            v = json.loads(self._body().decode() or "{}")
            return v if isinstance(v, dict) else {}
        except ValueError:
            return {}

    # ------------------------------------------------------------ dispatch

    def do_GET(self):
        self._dispatch("GET")

    def do_POST(self):
        self._dispatch("POST")

    def do_HEAD(self):
        self._send(405, "", extra={"Allow": "GET, POST"})

    do_PUT = do_DELETE = do_PATCH = do_HEAD

    def _dispatch(self, method: str) -> None:
        try:
            self._route(method)
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception as e:  # noqa: BLE001 - never leak a traceback to the browser
            log.warning("web: %s on %s", type(e).__name__, method)
            try:
                self._send(500, views.error_page("Something went wrong", "The app hit an error. Try again."))
            except Exception:  # noqa: BLE001
                pass

    def _route(self, method: str) -> None:
        path = urlsplit(self.path).path
        if not self._host_ok():
            return self._send(421, views.error_page("Wrong address", "Open the app at its own address."))
        if method == "POST" and not self._origin_ok():
            log.warning("refused cross-site POST %s: origin=%r host=%r x-forwarded-host=%r", path,
                        self.headers.get("Origin"), self.headers.get("Host"), self.headers.get("X-Forwarded-Host"))
            return self._send(403, views.error_page("Refused", "Cross-site request refused."))
        if path.startswith("/static/") and method == "GET":
            return self._static(path[len("/static/"):])
        if path == "/pair":
            return self._pair(method)
        if path == "/pair/new":
            return self._pair_new(method)

        dev = self.app.devices.lookup(self._token())
        api = path.startswith("/api/")
        if dev is None:
            if api:
                return self._json(401, {"error": "not paired"})
            return self._redirect("/pair") if method == "GET" else self._send(
                401, views.error_page("Not paired", "Pair this device first at /pair."))
        cookie = auth.cookie_header(self._token(), secure=self._secure())  # sliding 30-day expiry
        if method == "POST":
            sent = self.headers.get("X-CSRF-Token") or ""
            if not sent or not auth.hmac.compare_digest(sent, dev.csrf):
                return self._json(403, {"error": "bad CSRF token"}, cookie) if api else self._send(
                    403, views.error_page("Refused", "Missing or wrong CSRF token."), cookie=cookie)
        self.dev, self.cookie = dev, cookie
        if method == "GET":
            return self._get(path)
        return self._post(path)

    # ------------------------------------------------------------ static and pairing

    def _static(self, name: str) -> None:
        if not re.fullmatch(r"[A-Za-z0-9_.-]+\.(css|js)", name) or ".." in name:
            return self._send(404, views.error_page("Not found", "No such file."))
        f = STATIC_DIR / name
        if not f.is_file():
            return self._send(404, views.error_page("Not found", "No such file."))
        self._send(200, f.read_bytes(), STATIC_TYPES[f.suffix])

    def _pair(self, method: str) -> None:
        app = self.app
        if method == "GET":
            return self._send(200, views.pair_page())
        if app.limiter.locked():
            app.audit.write("", "pair_locked")
            return self._send(429, views.pair_page(f"Too many wrong codes. Try again in {app.limiter.seconds_left() // 60 + 1} minutes."))
        form = parse_qs(self._body().decode(errors="replace"))
        code = (form.get("code") or [""])[0]
        if not app.pairing.consume(code):
            app.limiter.fail()
            app.audit.write("", "pair_fail")
            return self._send(403, views.pair_page("That code is wrong or has expired."))
        app.limiter.success()
        dev_id, token = app.devices.add(auth.device_label(self.headers.get("User-Agent") or ""))
        app.audit.write(dev_id, "pair")
        self._redirect("/", auth.cookie_header(token, secure=self._secure()))

    def _pair_new(self, method: str) -> None:
        if not self._is_local():
            return self._send(404, views.error_page("Not found", "No such page."))
        if method == "GET":
            return self._send(200, views.pair_new_page())
        self._send(200, views.pair_new_page(self.app.pairing.new_code()))

    # ------------------------------------------------------------ pages

    def _get(self, path: str) -> None:
        app, dev = self.app, self.dev
        csrf, worker = dev.csrf, app.worker is not None

        def page(html: str, status: int = 200):
            self._send(status, html, cookie=self.cookie)

        if path == "/api/queue":
            db = app.db()
            try:
                rows = board.queue_rows(db)
            finally:
                db.close()
            return self._json(200, {"rows": rows}, self.cookie)
        if path == "/api/status":
            db = app.db()
            try:
                by_ref = {board.job_ref(j): v for j, v in board.status_map(db).items()}
            finally:
                db.close()
            return self._json(200, {"status": {r: [s, m] for r, (s, m) in by_ref.items()}}, self.cookie)
        db = app.db()
        try:
            needs = self._needs(db)
            cn = board.counts(db, len(needs))
            if path == "/":
                rows, d = board.board_rows(db, app.criteria())
                return page(views.board_page(rows, d, csrf=csrf, worker=worker, counts=cn))
            if path == "/unconfirmed":
                from .. import dashboard
                return page(views.unconfirmed_page(dashboard.counted_roles(db, app.criteria()), csrf=csrf, counts=cn))
            if path == "/queue":
                return page(views.queue_page(board.queue_rows(db), csrf=csrf, worker=worker, counts=cn))
            if path == "/needs":
                return page(views.needs_page(needs, csrf=csrf, counts=cn))
            if path == "/review":
                return page(views.review_page(board.review_rows(db), csrf=csrf, counts=cn))
            m = re.fullmatch(r"/live/([0-9a-f]{8})", path)
            if m:
                st = board.resolve_ref(db, m.group(1))
                if st is None:
                    return page(views.error_page("Not found", "No such job."), 404)
                waiting = any(w["id"] == st.job.job_id for w in handoff.list_waiting(app.data_dir))
                return page(views.live_placeholder(m.group(1), st.job.title, waiting, csrf=csrf, counts=cn))
            if path == "/manual":
                s = app.settings
                try:
                    rows = manual_only.load_manual_only(s.path(s.paths.manual_only))
                    removed = manual_only.load_removed(s.path(s.paths.removed_companies))
                except Exception:  # noqa: BLE001
                    rows, removed = [], []
                return page(views.manual_page(rows, removed, csrf=csrf, counts=cn))
        finally:
            db.close()
        page(views.error_page("Not found", "No such page."), 404)

    def _needs(self, db: Database) -> list[dict]:
        """Jobs waiting on a human step: live hand-offs, picks marked needs_you, and parked queue rows."""
        seen: dict[str, dict] = {}

        def add(job_id: str, reason: str, message: str) -> None:
            st = db.get_job(job_id)
            if st is None or job_id in seen:
                return
            c = db.get_company(st.job.company_id)
            seen[job_id] = {"ref": board.job_ref(job_id), "company": c.name if c else st.job.company_id,
                            "title": st.job.title, "reason": reason, "message": message}

        for w in handoff.list_waiting(self.app.data_dir):
            add(w["id"], w["reason"], f"waiting, {w['minutes_left']:.0f} min left")
            if w["id"] in seen:
                seen[w["id"]]["waiting"] = True
        for r in db.list_selections(["needs_you"]):
            add(r["job_id"], "needs you", r["message"])
        for q in db.list_queue(["needs_human"]):
            add(q["job_id"], q["reason"] or "needs you", q["detail"])
        return list(seen.values())

    # ------------------------------------------------------------ API

    def _post(self, path: str) -> None:
        app, dev = self.app, self.dev
        body = self._json_body()
        refs = [r for r in body.get("refs", []) if isinstance(r, str)][:500] if isinstance(body.get("refs"), list) else []
        db = app.db()
        try:
            if path in ("/api/select", "/api/start"):
                accepted, refused = board.select_refs(db, app.settings, app.criteria(), refs)
                for r in accepted:
                    app.audit.write(dev.id, "select", r)
                out = {"accepted": accepted, "refused": refused}
                if path == "/api/start":
                    app.audit.write(dev.id, "start", f"{len(accepted)}")
                    if app.worker is not None:
                        app.worker.start_batch()  # type: ignore[attr-defined]
                    else:
                        out["note"] = "viewing only: the worker is off, so nothing will run"
                return self._json(200, out, self.cookie)
            if path == "/api/unselect":
                done, refused = board.unselect_refs(db, refs)
                for r in done:
                    app.audit.write(dev.id, "unselect", r)
                return self._json(200, {"cancelled": done, "refused": refused}, self.cookie)
            if path in ("/api/continue", "/api/skip"):
                ref = body.get("ref") if isinstance(body.get("ref"), str) else ""
                st = board.resolve_ref(db, ref)
                if st is None:
                    return self._json(404, {"ok": False, "message": "no such job"}, self.cookie)
                if not any(w["id"] == st.job.job_id for w in handoff.list_waiting(app.data_dir)):
                    return self._json(409, {"ok": False, "message": "not waiting at a step right now"}, self.cookie)
                if path == "/api/continue":
                    handoff.signal_resume(st.job.job_id, app.data_dir)
                else:
                    handoff.signal_skip(st.job.job_id, app.data_dir)
                app.audit.write(dev.id, path.rsplit("/", 1)[1], ref)
                return self._json(200, {"ok": True, "message": "Sent."}, self.cookie)
        finally:
            db.close()
        self._json(404, {"error": "no such endpoint"}, self.cookie)
