"""The HTTP server: 127.0.0.1 only, device-cookie auth, CSRF, security headers. No Playwright in this module."""

from __future__ import annotations

import json
import logging
import re
import threading
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from datetime import datetime, timezone
from urllib.parse import parse_qs, unquote, urlsplit

from .. import config, manual_only
from ..apply import handoff
from ..config import Settings
from ..db import Database
from . import auth, board, plain, review, views

log = logging.getLogger("job_applier.web")

BIND_HOST = "127.0.0.1"
STATIC_DIR = Path(__file__).resolve().parent / "static"
STATIC_TYPES = {".css": "text/css; charset=utf-8", ".js": "text/javascript; charset=utf-8",
                ".webmanifest": "application/manifest+json", ".png": "image/png"}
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
        if not re.fullmatch(r"[A-Za-z0-9_.-]+\.(css|js|webmanifest|png)", name) or ".." in name:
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
            cn["worker"] = worker
            if path == "/":
                crit = app.criteria()
                rows, d = board.board_rows(db, crit)
                try:
                    s = app.settings
                    manual_n = len(manual_only.load_manual_only(s.path(s.paths.manual_only)))
                except Exception:  # noqa: BLE001
                    manual_n = None
                return page(views.board_page(rows, d, csrf=csrf, worker=worker, counts=cn,
                                             ov=board.overview(db, rows, d, manual_n), needs=needs, tl=board.timeline(db),
                                             max_years=getattr(crit, "max_required_years", 0),
                                             name=getattr(app.settings.web, "greeting_name", "")))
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
                jid = st.job.job_id
                row = next((w for w in handoff.list_waiting(app.data_dir) if w["id"] == jid), None)
                live = app.worker is not None and app.worker.can_interact(jid)  # type: ignore[attr-defined]
                if row is None and not live:
                    return page(views.live_page(m.group(1), "", st.job.title, "", False, csrf=csrf, counts=cn))
                company = self._company_name(db, st)
                words = (plain.plain_reason(row["reason"], company, "", row["page_kind"]) if row
                         else (plain.fix_pronoun(self._sel_message(db, jid), company) or f"{plain.clean_company(company)} needs you"))
                return page(views.live_page(m.group(1), plain.clean_company(company), st.job.title, words, True, csrf=csrf, counts=cn))
            m = re.fullmatch(r"/review/([0-9a-f]{8})", path)
            if m:
                return self._review_page(db, m.group(1), cn)
            m = re.fullmatch(r"/review/([0-9a-f]{8})/file/(.+)", path)
            if m:
                return self._review_file(db, m.group(1), unquote(m.group(2)))
            m = re.fullmatch(r"/api/live/([0-9a-f]{8})/frame", path)
            if m:
                return self._frame(db, m.group(1))
            m = re.fullmatch(r"/api/review/([0-9a-f]{8})/state", path)
            if m:
                st = board.resolve_ref(db, m.group(1))
                if st is None:
                    return self._json(404, {"error": "no such job"}, self.cookie)
                key, msg = board.status_map(db).get(st.job.job_id, (board.NEW, ""))
                return self._json(200, {"status": key, "label": board.label(key), "message": plain.scrub(msg, 300)}, self.cookie)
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

    def _company_name(self, db: Database, st) -> str:
        c = db.get_company(st.job.company_id)
        return c.name if c else st.job.company_id

    @staticmethod
    def _sel_message(db: Database, job_id: str) -> str:
        row = db.get_selection(job_id)
        return plain.scrub(row["message"], 200) if row else ""

    @staticmethod
    def _minutes_since(iso: str) -> float | None:
        try:
            t = datetime.fromisoformat(iso)
            if t.tzinfo is None:
                t = t.replace(tzinfo=timezone.utc)
            return max(0.0, (datetime.now(timezone.utc) - t).total_seconds() / 60)
        except (ValueError, TypeError):
            return None

    def _needs(self, db: Database) -> list[dict]:
        """Jobs waiting on a human step: live hand-offs, picks marked needs_you, and parked queue rows. Plain words only."""
        seen: dict[str, dict] = {}
        worker = self.app.worker

        def add(job_id: str, text: str, **extra) -> None:
            st = db.get_job(job_id)
            if st is None or job_id in seen:
                return
            seen[job_id] = {"ref": board.job_ref(job_id), "company": plain.clean_company(self._company_name(db, st)),
                            "title": st.job.title, "text": text, **extra}

        for w in handoff.list_waiting(self.app.data_dir):
            hst = db.get_job(w["id"])
            hname = (self._company_name(db, hst) if hst else "") or w["company"]
            add(w["id"], plain.plain_reason(w["reason"], hname, "", w["page_kind"]), waiting=True,
                waited=w["minutes_waiting"], expires=w["minutes_left"])
        for r in db.list_selections(["needs_you"]):
            st = db.get_job(r["job_id"])
            name = self._company_name(db, st) if st else ""
            add(r["job_id"], plain.fix_pronoun(plain.scrub(r["message"], 160), name) or f"{plain.clean_company(name)} needs you",
                waited=self._minutes_since(r["updated_at"]))
        for q in db.list_queue(["needs_human"]):
            st = db.get_job(q["job_id"])
            name = self._company_name(db, st) if st else ""
            add(q["job_id"], plain.plain_reason(q["reason"] or "", name, q["detail"] or ""),
                waited=self._minutes_since(q["updated_at"]))
        return list(seen.values())

    # ------------------------------------------------------------ live view and review

    def _frame(self, db: Database, ref: str) -> None:
        worker = self.app.worker
        st = board.resolve_ref(db, ref)
        if st is None:
            return self._json(404, {"error": "no such job"}, self.cookie)
        jid = st.job.job_id
        if worker is None or not worker.can_interact(jid):  # type: ignore[attr-defined]
            return self._json(409, {"error": "not waiting"}, self.cookie)
        res = worker.frame(jid)  # type: ignore[attr-defined]
        if res.get("ok"):
            return self._send(200, res["jpeg"], "image/jpeg", cookie=self.cookie)
        if res.get("gone"):
            return self._json(409, {"error": "not waiting"}, self.cookie)
        return self._json(503, {"error": "busy"}, self.cookie)

    def _review_page(self, db: Database, ref: str, counts: dict) -> None:
        app = self.app
        st = board.resolve_ref(db, ref)
        if st is None:
            return self._send(404, views.error_page("Not found", "No such job."), cookie=self.cookie)
        jid = st.job.job_id
        key, msg = board.status_map(db).get(jid, (board.NEW, ""))
        parked = app.worker is not None and app.worker.has_parked(jid)  # type: ignore[attr-defined]
        if key not in ("ready_to_review", "submitted", "held", "skipped", "failed") and not (key in ("needs_you", "filling") and parked):
            return self._send(404, views.error_page("Nothing to review", "This job is not waiting for review."), cookie=self.cookie)
        company = self._company_name(db, st)
        view = review.load_view(app.settings, st, company)
        html = views.review_detail_page(ref, plain.clean_company(company), st.job.title, view, status=key,
                                        message=plain.scrub(msg, 300), can_act=app.worker is not None and key in ("ready_to_review", "needs_you"),
                                        csrf=self.dev.csrf, counts=counts)
        self._send(200, html, cookie=self.cookie)

    def _review_file(self, db: Database, ref: str, name: str) -> None:
        st = board.resolve_ref(db, ref)
        if st is None:
            return self._send(404, views.error_page("Not found", "No such file."), cookie=self.cookie)
        folder = review.packet_folder(self.app.settings, st, self._company_name(db, st))
        f = review.safe_file(folder, name)
        if f is None:
            return self._send(404, views.error_page("Not found", "No such file."), cookie=self.cookie)
        self._send(200, f.read_bytes(), review.SERVED[f.suffix.lower()], extra={"Content-Disposition": "inline"}, cookie=self.cookie)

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
            m = re.fullmatch(r"/api/live/([0-9a-f]{8})/(click|type|key)", path)
            if m:
                return self._live_post(db, m.group(1), m.group(2), body)
            m = re.fullmatch(r"/api/review/([0-9a-f]{8})/(submit|hold|skip)", path)
            if m:
                return self._review_post(db, m.group(1), m.group(2), body)
            if path in ("/api/continue", "/api/skip"):
                ref = body.get("ref") if isinstance(body.get("ref"), str) else ""
                st = board.resolve_ref(db, ref)
                if st is None:
                    return self._json(404, {"ok": False, "message": "no such job"}, self.cookie)
                if not any(w["id"] == st.job.job_id for w in handoff.list_waiting(app.data_dir)):
                    worker = app.worker
                    if worker is not None and worker.has_parked(st.job.job_id):  # type: ignore[attr-defined]
                        if path == "/api/continue":  # the page is already parked: the next step is the review
                            app.audit.write(dev.id, "continue", ref)
                            return self._json(200, {"ok": True, "message": "Opening the review.", "go": f"/review/{ref}"}, self.cookie)
                        return self._review_post(db, ref, "skip", {})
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

    def _live_post(self, db: Database, ref: str, kind: str, body: dict) -> None:
        app, dev, worker = self.app, self.dev, self.app.worker
        st = board.resolve_ref(db, ref)
        if st is None:
            return self._json(404, {"ok": False, "message": "no such job"}, self.cookie)
        jid = st.job.job_id
        if worker is None or not worker.can_interact(jid):  # type: ignore[attr-defined]
            return self._json(409, {"ok": False, "message": "not waiting at a step right now"}, self.cookie)
        args: dict = {}
        if kind == "click":
            try:
                x, y = float(body.get("x")), float(body.get("y"))
            except (TypeError, ValueError):
                return self._json(400, {"ok": False, "message": "bad position"}, self.cookie)
            if not (0.0 <= x <= 1.0 and 0.0 <= y <= 1.0):  # also rejects nan
                return self._json(400, {"ok": False, "message": "bad position"}, self.cookie)
            args = {"x": x, "y": y}
        elif kind == "type":
            text = body.get("text")
            if not isinstance(text, str) or not text or len(text) > 500:
                return self._json(400, {"ok": False, "message": "nothing to type"}, self.cookie)
            args = {"text": text}
        else:
            if body.get("key") not in ("Enter", "Tab", "Backspace", "ScrollUp", "ScrollDown", "Back"):
                return self._json(400, {"ok": False, "message": "unknown key"}, self.cookie)
            args = {"key": body["key"]}
        res = worker.request(kind, jid, **args)  # type: ignore[attr-defined]
        app.audit.write(dev.id, "live_" + kind, ref)  # never the typed text
        if res.get("gone"):
            return self._json(409, {"ok": False, "message": res["message"]}, self.cookie)
        if res.get("busy"):
            return self._json(503, {"ok": False, "message": res["message"]}, self.cookie)
        return self._json(200 if res.get("ok") else 500, {"ok": bool(res.get("ok")), "message": res.get("message", "")}, self.cookie)

    def _review_post(self, db: Database, ref: str, action: str, body: dict) -> None:
        app, dev, worker = self.app, self.dev, self.app.worker
        st = board.resolve_ref(db, ref)
        if st is None:
            return self._json(404, {"ok": False, "message": "no such job"}, self.cookie)
        jid = st.job.job_id
        if worker is None:
            return self._json(503, {"ok": False, "message": "viewing only: the worker is off"}, self.cookie)
        key, _ = board.status_map(db).get(jid, (board.NEW, ""))
        parked = worker.has_parked(jid)  # type: ignore[attr-defined]
        if not (key == "ready_to_review" or (key == "needs_you" and parked) or (action != "submit" and key == "held")):
            return self._json(409, {"ok": False, "message": "this job is not waiting for review"}, self.cookie)
        ack = False
        if action == "submit":
            if body.get("confirm") != "submit":  # exactly the word the owner typed; the sheet sends it verbatim
                return self._json(400, {"ok": False, "message": "Type the word submit to confirm."}, self.cookie)
            ack = body.get("ack") is True
            company = self._company_name(db, st)
            empty = review.read_state(review.packet_folder(app.settings, st, company)).get("required_empty") or []
            if empty and not ack:
                return self._json(409, {"ok": False, "message": "Required fields are still empty. Fill them in the live view and tick the box, or hold this job."}, self.cookie)
        app.audit.write(dev.id, action, ref + (":ack" if ack else ""))
        res = worker.request(action, jid, wait=4.0, **({"ack": ack} if action == "submit" else {}))  # type: ignore[attr-defined]
        if res.get("busy"):  # queued behind another step: it will run, and the page shows the outcome
            return self._json(202, {"ok": True, "queued": True, "message": "Queued. The Mac will do it as soon as it is free."}, self.cookie)
        return self._json(200 if res.get("ok") else 409, {"ok": bool(res.get("ok")), "message": plain.scrub(res.get("message", ""), 300),
                                                          "status": res.get("status", "")}, self.cookie)
