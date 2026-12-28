"""The HTTP server: 127.0.0.1 only, device-cookie auth, CSRF, security headers. No Playwright in this module."""

from __future__ import annotations

import json
import logging
import re
import threading
import time
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from datetime import datetime, timezone
from urllib.parse import parse_qs, unquote, urlsplit

from .. import bulk_add, checks, config, link_add, manual_only
from ..apply import handoff
from ..config import Settings
from ..db import Database
from ..mailtrack import apply as mail_apply
from . import answers as answers_mod, auth, board, formlink, staticfiles, outcomes, pages_add, pages_apps, pages_rejected, plain, review, views
from . import pages_applications, pages_discover, pages_home, pages_insights, pages_needs, pages_profile, pages_settings
from .pagectx import PageCtx

log = logging.getLogger("job_applier.web")

BIND_HOST = "127.0.0.1"
STATIC_DIR = Path(__file__).resolve().parent / "static"
STATIC_TYPES = {".css": "text/css; charset=utf-8", ".js": "text/javascript; charset=utf-8",
                ".webmanifest": "application/manifest+json", ".png": "image/png"}
MAX_BODY = 64 * 1024
MAX_LINK_BODY = 1_300_000  # "Add jobs by link": a pasted list or a CSV of up to 1 MB, sent as JSON text
CSP = ("default-src 'self'; img-src 'self' data: blob:; style-src 'self' 'unsafe-inline'; script-src 'self'; "
       "frame-ancestors 'none'")
HEADERS = {"Content-Security-Policy": CSP, "X-Content-Type-Options": "nosniff", "Referrer-Policy": "same-origin",
           "Cache-Control": "no-store"}
_PROXY_HEADERS = ("Tailscale-User-Login", "X-Forwarded-For", "X-Forwarded-Proto", "X-Forwarded-Host", "Forwarded",
                  "X-Real-Ip")


# Old addresses and their new homes (UI reorg, A-IA). GET only, 303 while the layout settles, query string kept.
REDIRECTS = {"/queue": "/applications", "/history": "/applications?tab=sent", "/applied": "/applications?tab=sent",
             "/rejected": "/discover?view=filtered", "/unconfirmed": "/discover?view=unconfirmed",
             "/devices": "/settings#devices", "/board": "/discover"}
# The pages that are one render(ctx) call each; their modules own their content (server.py does not change for them).
PAGES = {"/": pages_home, "/discover": pages_discover, "/applications": pages_applications, "/insights": pages_insights,
         "/profile": pages_profile, "/settings": pages_settings, "/needs": pages_needs}


def redirect_target(path: str, query: str) -> str | None:
    """Where an old address goes now, with its query string kept (and merged with the target's own)."""
    if path == "/" and "view=roles" in (query or ""):
        target = "/discover"
        query = "&".join(p for p in query.split("&") if p != "view=roles")
    else:
        target = REDIRECTS.get(path.rstrip("/") or "/") if path != "/" else None
        if target is None:
            return None
    base, _, frag = target.partition("#")
    if query:
        base += ("&" if "?" in base else "?") + query
    return base + (f"#{frag}" if frag else "")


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
    prober: object = None  # tries a pasted careers link (checks.probe_link by default); tests swap in a fake
    previewer: object = None  # tests a new company's link (checks.preview_company by default); tests swap in a fake
    probes: dict = field(default_factory=dict)  # test id -> {"state", "ok", "found", "at"}; pruned after an hour
    probe_slots: object = field(default_factory=lambda: threading.BoundedSemaphore(2))  # at most 2 link tests at once

    links: object = field(default_factory=link_add.LinkRunner)  # "Add jobs by link" batches
    link_reader: object = None  # (http) -> reader; tests swap in a fake so nothing touches the network

    bulk: object = field(default_factory=bulk_add.BulkRunner)  # the Suggestions bulk-add jobs; tests swap in a faster one

    static: object = None  # staticfiles.Snapshot, read once at start

    def __post_init__(self):
        self.static = staticfiles.Snapshot()
        staticfiles.CURRENT = self.static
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

    def _body(self, limit: int = MAX_BODY) -> bytes:
        try:
            n = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            n = 0
        return self.rfile.read(min(max(n, 0), limit))

    def _json_body(self, limit: int = MAX_BODY) -> dict:
        try:
            v = json.loads(self._body(limit).decode() or "{}")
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
                if urlsplit(self.path).path.startswith("/api/"):  # the page's script shows this sentence next to the button
                    return self._json(500, {"ok": False, "message": "The app hit a problem. Nothing was changed. Try again."})
                self._send(500, views.error_page("Something went wrong", "The app hit a problem. Try again in a moment.", back=True))
            except Exception:  # noqa: BLE001
                pass

    def _route(self, method: str) -> None:
        path = urlsplit(self.path).path
        if not self._host_ok():
            return self._send(421, views.error_page("Wrong address", "Open the app at its own address.", back=False))
        if method == "POST" and not self._origin_ok():
            log.warning("refused cross-site POST %s: origin=%r host=%r x-forwarded-host=%r", path,
                        self.headers.get("Origin"), self.headers.get("Host"), self.headers.get("X-Forwarded-Host"))
            return self._send(403, views.error_page("That was not sent from this app", "Open the app itself and try again."))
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
                return self._json(401, {"ok": False, "error": "not paired", "message": "This device is no longer signed in. Pair it again."})
            return self._redirect("/pair") if method == "GET" else self._send(
                401, views.error_page("This device is not paired yet", "Pair it first on the pairing page.", back=False, pair=True))
        cookie = auth.cookie_header(self._token(), secure=self._secure())  # sliding 30-day expiry
        if method == "POST":
            sent = self.headers.get("X-CSRF-Token") or ""
            if not sent or not auth.hmac.compare_digest(sent, dev.csrf):
                return self._json(403, {"ok": False, "error": "bad CSRF token", "message": "This page is out of date. Reload it and try again."}, cookie) if api else self._send(
                    403, views.error_page("Please reload the page", "This page is out of date. Reload it and try again."), cookie=cookie)
        self.dev, self.cookie = dev, cookie
        if method == "GET":
            return self._get(path)
        return self._post(path)

    # ------------------------------------------------------------ static and pairing

    def _static(self, name: str) -> None:
        hit = self.app.static.get(name)  # from memory: the files as they were when the app started
        if hit is None:
            return self._send(404, views.error_page("Not found", "No such file."))
        self._send(200, hit[0], hit[1])

    def _pair(self, method: str) -> None:
        app = self.app
        if method == "GET":
            return self._send(200, views.pair_page(local=self._is_local()))
        if app.limiter.locked():
            app.audit.write("", "pair_locked")
            return self._send(429, views.pair_page(f"Too many wrong codes. Try again in {app.limiter.seconds_left() // 60 + 1} minutes.", local=self._is_local()))
        form = parse_qs(self._body().decode(errors="replace"))
        code = (form.get("code") or [""])[0]
        if not app.pairing.consume(code):
            app.limiter.fail()
            app.audit.write("", "pair_fail")
            return self._send(403, views.pair_page("That code is wrong or has expired.", local=self._is_local()))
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

        where = redirect_target(path, urlsplit(self.path).query)
        if where is not None:
            return self._send(303, "", extra={"Location": where}, cookie=self.cookie)

        if path == "/api/queue":
            db = app.db()
            try:
                rows = board.queue_rows(db, app.worker)
            finally:
                db.close()
            return self._json(200, {"rows": rows}, self.cookie)
        if path == "/api/needs":
            db = app.db()
            try:
                return self._json(200, {"rows": self._needs(db)}, self.cookie)
            finally:
                db.close()
        if path == "/api/status":
            db = app.db()
            try:
                by_ref = {board.job_ref(j): v for j, v in board.status_map(db).items()}
            finally:
                db.close()
            return self._json(200, {"status": {r: [s, m] for r, (s, m) in by_ref.items()}}, self.cookie)
        if path == "/api/checks/test-link":
            q = parse_qs(urlsplit(self.path).query)
            res = app.probes.get((q.get("id") or [""])[0])
            return self._json(200 if res else 404, res or {"error": "no such test"}, self.cookie)
        if path == "/api/companies/preview-status":
            q = parse_qs(urlsplit(self.path).query)
            res = app.probes.get((q.get("id") or [""])[0])
            return self._json(200 if res else 404, res or {"message": "That test is gone. Check the link again."}, self.cookie)
        if path == "/api/links/status":
            q = parse_qs(urlsplit(self.path).query)
            res = app.links.status((q.get("id") or [""])[0])  # type: ignore[attr-defined]
            return self._json(200, res or {"state": "none"}, self.cookie)
        if path == "/api/suggestions/bulk-status":
            q = parse_qs(urlsplit(self.path).query)
            res = app.bulk.status((q.get("id") or [""])[0])  # type: ignore[attr-defined]
            return self._json(200, res or {"state": "none"}, self.cookie)
        if path == "/api/checks/status":
            db = app.db()
            try:
                return self._json(200, self._checks_json(board.checks_view(db, app.data_dir)), self.cookie)
            finally:
                db.close()
        db = app.db()
        try:
            try:
                db.retire_closed()  # closed postings never show as work for the owner (A-closed)
            except Exception:  # noqa: BLE001 - a busy database must not break the page
                pass
            needs = self._needs(db)
            ch = board.checks_view(db, app.data_dir)
            nc = board.needs_counts(needs, ch)
            cn = board.counts(db, nc["total"])  # applications waiting on you + companies needing a new link
            cn["needs_apps"], cn["needs_cos"] = nc["apps"], nc["companies"]
            try:  # email asks count in the Needs badge so it equals the Needs you hero number
                cn["needs_email"] = len(mail_apply.email_rows(db))
                cn["needs"] += cn["needs_email"]
            except Exception:  # noqa: BLE001
                cn["needs_email"] = 0
            cn["worker"] = worker
            cn["checks"] = ch
            try:
                cn["suggestions"] = len(db.lead_suggestions())  # shown on the Add-company entry only, never on Needs you
            except Exception:  # noqa: BLE001
                cn["suggestions"] = 0
            mod = PAGES.get(path)
            if mod is not None:
                out = mod.render(PageCtx(app=app, db=db, dev=dev, csrf=csrf, counts=cn, needs=needs, path=path,
                                         raw_query=urlsplit(self.path).query or "", local=self._is_local()))
                return page(out[1], out[0]) if isinstance(out, tuple) else page(out)
            if path == "/companies/add":
                q = {k: v[0] for k, v in parse_qs(urlsplit(self.path).query).items()}
                return page(pages_add.add_page(q.get("name", ""), q.get("url", ""), csrf=csrf, counts=cn))
            if path == "/suggestions":
                return page(pages_add.suggestions_page(db.lead_suggestions(), csrf=csrf, counts=cn))
            if path == "/review":
                return page(views.review_page(board.review_rows(db, app.worker), csrf=csrf, counts=cn))
            m = re.fullmatch(r"/live/([0-9a-f]{8})", path)
            if m:
                st = board.resolve_ref(db, m.group(1))
                if st is None:
                    return page(views.error_page("Not found", "No such job."), 404)
                jid = st.job.job_id
                row = next((w for w in handoff.list_waiting(app.data_dir) if w["id"] == jid), None)
                live = app.worker is not None and app.worker.can_interact(jid)  # type: ignore[attr-defined]
                company = self._company_name(db, st)
                key, msg = board.status_map(db).get(jid, (board.NEW, ""))
                # a hand-off row with no page behind it (the app was restarted) is not a live page; only a hand-off
                # that no pick of the web app owns (a command-line run) keeps the old way
                if row is not None and not live and db.get_selection(jid) is None and not board.needs_reopen(key, app.worker, jid):
                    live = True
                lost = not live and board.needs_reopen(key, app.worker, jid)
                if not live and not st.is_open and key != "submitted":  # A107: a closed posting is not started again
                    return page(views.live_page(m.group(1), plain.clean_company(company), st.job.title, "", False, csrf=csrf, counts=cn,
                                                closed=True))
                if lost:
                    kind = board.lost_kind(db, jid, key)
                    return page(views.live_page(m.group(1), plain.clean_company(company), st.job.title,
                                                review.NO_FORM_LINE if kind == "noform" else board.lost_line(key, msg), False,
                                                csrf=csrf, counts=cn, lost=True, kind=kind, url=self._posting_url(st)))
                if row is None and not live:
                    if key in board.HANDOFF_STATES:  # viewing only: say what it is, offer nothing that cannot work
                        return page(views.live_page(m.group(1), plain.clean_company(company), st.job.title, board.lost_line(key, msg), False,
                                                    csrf=csrf, counts=cn, lost=True, viewonly=True))
                    return page(views.live_page(m.group(1), plain.clean_company(company), st.job.title, "", False, csrf=csrf, counts=cn))
                words = (plain.plain_reason(row["reason"], company, "", row["page_kind"], row.get("host", "")) if row
                         else (plain.fix_pronoun(self._sel_message(db, jid), company) or f"{plain.clean_company(company)} needs you"))
                fields = self._open_fields(jid) if row else []
                return page(views.live_page(m.group(1), plain.clean_company(company), st.job.title, words, True, csrf=csrf, counts=cn,
                                            needs_kind=row["reason"] if row else "", host=row.get("host", "") if row else "",
                                            fields=fields, progress=answers_mod.progress(handoff.load_steps(jid, app.data_dir))))
            m = re.fullmatch(r"/api/needs/([0-9a-f]{8})/state", path)
            if m:  # what a sign-in step waits for now (the page polls this after "Save login")
                st = board.resolve_ref(db, m.group(1))
                if st is None:
                    return self._json(404, {"error": "no such job"}, self.cookie)
                w = next((x for x in self._live_waiting(db) if x["id"] == st.job.job_id), None)
                key, _ = board.status_map(db).get(st.job.job_id, (board.NEW, ""))
                noform = board.needs_reopen(key, app.worker, st.job.job_id) and board.lost_kind(db, st.job.job_id, key) == "noform"
                return self._json(200, {"waiting": w is not None, "kind": w["reason"] if w else "", "status": key, "noform": noform}, self.cookie)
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
                reopen = board.needs_reopen(key, app.worker, st.job.job_id)
                return self._json(200, {"status": key, "label": board.label(key), "message": plain.scrub(msg, 300),
                                        "reopen": reopen, "closed": not st.is_open,
                                        "line": board.lost_line(key, plain.scrub(msg, 300)) if reopen else ""}, self.cookie)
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

    @staticmethod
    def _checks_json(ch: dict) -> dict:
        run = ch.get("running")
        return {"state": ch["state"], "unread": ch["unread"], "retry_n": ch["retry_n"], "link_n": ch["link_n"],
                "running": bool(run), "starting": bool(run and run["starting"]),
                "stopping": bool(run and run["stopping"]), "source": run["source"] if run else "",
                "done": run["done"] if run else 0, "total": run["total"] if run else 0, "new": run["new"] if run else 0,
                "battery": ch.get("battery")}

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

    def _live_waiting(self, db: Database) -> list[dict]:
        """Hand-off rows that still have a page behind them. A row left by an app that was restarted (a pick of the
        web app that the running worker has no page for) is not one (A110)."""
        worker = self.app.worker
        out = []
        for w in handoff.list_waiting(self.app.data_dir):
            if worker is not None and db.get_selection(w["id"]) is not None and not worker.can_interact(w["id"]):  # type: ignore[attr-defined]
                continue
            out.append(w)
        return out

    def _open_fields(self, job_id: str) -> list[dict]:
        """The open questions of a waiting hand-off, as the app shows them (no selectors)."""
        worker = self.app.worker
        hand = worker.waiting.get(job_id) if worker is not None else None  # type: ignore[attr-defined]
        return answers_mod.public_fields(list(getattr(hand, "fields", None) or [])) if hand is not None else []

    @staticmethod
    def _posting_url(st) -> str:
        from .. import dashboard
        return dashboard.safe_url(st.job.url) if st is not None and st.job.url else ""

    def _needs(self, db: Database) -> list[dict]:
        """Jobs waiting on a human step: live hand-offs, picks marked needs_you, and parked queue rows. Plain words only."""
        seen: dict[str, dict] = {}
        worker = self.app.worker

        def add(job_id: str, text: str, **extra) -> None:
            st = db.get_job(job_id)
            if st is None or job_id in seen or not st.is_open:  # a closed posting is never work for the owner
                return
            extra.setdefault("progress", answers_mod.progress(handoff.load_steps(job_id, self.app.data_dir)))
            seen[job_id] = {"ref": board.job_ref(job_id), "company": plain.clean_company(self._company_name(db, st)),
                            "title": st.job.title, "text": text, **extra}
            if st.job.source == "manual_link":  # the card says so and shows the advisory notes
                la = db.link_adds().get(job_id) or {}
                seen[job_id].update(by_link=True, link_warns=la.get("warnings", []))

        for w in self._live_waiting(db):
            hst = db.get_job(w["id"])
            hname = (self._company_name(db, hst) if hst else "") or w["company"]
            fields = self._open_fields(w["id"])
            words = plain.plain_reason(w["reason"], hname, "", w["page_kind"], w.get("host", ""))
            if fields:
                words = f"{len(fields)} question{'' if len(fields) == 1 else 's'} only you can answer"
            add(w["id"], words, waiting=True, reason=w["reason"], waited=w["minutes_waiting"], expires=w["minutes_left"],
                needs_kind=w["reason"], host=w.get("host", ""), fields=fields,
                progress=answers_mod.progress(handoff.load_steps(w["id"], self.app.data_dir)))
        for r in db.list_selections(["needs_you", "interrupted"]):
            st = db.get_job(r["job_id"])
            name = self._company_name(db, st) if st else ""
            lost = board.needs_reopen(r["status"], worker, r["job_id"]) or (r["status"] == "interrupted" and worker is None)
            text = (board.lost_line(r["status"], r["message"]) if lost
                    else plain.fix_pronoun(plain.scrub(r["message"], 160), name) or f"{plain.clean_company(name)} needs you")
            kind = board.lost_kind(db, r["job_id"], r["status"]) if lost else ""
            add(r["job_id"], review.NO_FORM_LINE if kind == "noform" else text, waited=self._minutes_since(r["updated_at"]),
                **({"lost": True, "kind": kind, "url": self._posting_url(st)} if lost else {}))
        for q in db.list_queue(["needs_human"]):
            st = db.get_job(q["job_id"])
            name = self._company_name(db, st) if st else ""
            sel = db.get_selection(q["job_id"])
            if sel is not None and sel["status"] not in ("needs_you", "interrupted"):
                continue  # the pick has moved on (filling, review, skipped...): the pick's status is the truth
            lost = board.needs_reopen("needs_human", worker, q["job_id"])
            kind = board.lost_kind(db, q["job_id"], "needs_human") if lost else ""
            words = review.NO_FORM_LINE if kind == "noform" else board.lost_line("needs_human")
            add(q["job_id"], words if lost else plain.plain_reason(q["reason"] or "", name, q["detail"] or ""),
                reason=q["reason"] or "", waited=self._minutes_since(q["updated_at"]), **({"lost": True, "kind": kind, "url": self._posting_url(st)} if lost else {}))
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
        if res.get("hidden"):
            return self._json(503, {"error": "hidden"}, self.cookie)
        return self._json(503, {"error": "busy"}, self.cookie)

    def _review_page(self, db: Database, ref: str, counts: dict) -> None:
        app = self.app
        st = board.resolve_ref(db, ref)
        if st is None:
            return self._send(404, views.error_page("Not found", "No such job."), cookie=self.cookie)
        jid = st.job.job_id
        key, msg = board.status_map(db).get(jid, (board.NEW, ""))
        parked = app.worker is not None and app.worker.has_parked(jid)  # type: ignore[attr-defined]
        if not st.is_open and key != "submitted":  # a closed posting is never shown for review
            return self._send(404, views.error_page("Nothing to review", "This posting has closed."), cookie=self.cookie)
        if key not in ("ready_to_review", "submitted", "held", "skipped", "failed") and not (key in ("needs_you", "filling") and parked):
            return self._send(404, views.error_page("Nothing to review", "This job is not waiting for review."), cookie=self.cookie)
        company = self._company_name(db, st)
        view = review.load_view(app.settings, st, company)
        html = views.review_detail_page(ref, plain.clean_company(company), st.job.title, view, status=key,
                                        message=plain.scrub(msg, 300), can_act=app.worker is not None and key in ("ready_to_review", "needs_you"),
                                        reopen=board.needs_reopen(key, app.worker, jid),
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
        body = self._json_body(MAX_LINK_BODY if path == "/api/links/add" else MAX_BODY)
        refs = [r for r in body.get("refs", []) if isinstance(r, str)][:500] if isinstance(body.get("refs"), list) else []
        db = app.db()
        try:
            if path in ("/api/select", "/api/start"):
                force = [r for r in body.get("force", []) if isinstance(r, str)][:500] if isinstance(body.get("force"), list) else []
                accepted, refused = board.select_refs(db, app.settings, app.criteria(), refs, force)
                for r in accepted:
                    app.audit.write(dev.id, "select_forced" if r in force else "select", r)
                out = {"accepted": accepted, "refused": refused}
                if path == "/api/start":
                    app.audit.write(dev.id, "start", f"{len(accepted)}")
                    if app.worker is not None:
                        app.worker.start_batch()  # type: ignore[attr-defined]
                    else:
                        out["note"] = "viewing only: the worker is off, so nothing will run"
                return self._json(200, out, self.cookie)
            if path == "/api/links/add":
                return self._links_post(path, body)
            if path.startswith("/api/checks/"):
                return self._checks_post(db, path, body)
            if path in ("/api/hide", "/api/unhide"):  # a lasting Hide, keyed by job id (never touches picks)
                done, refused = board.hide_refs(db, refs, hide=path == "/api/hide")
                for r in done:
                    app.audit.write(dev.id, path[5:], r)
                return self._json(200, {"done": done, "refused": refused}, self.cookie)
            if path == "/api/unselect":
                done, refused = board.unselect_refs(db, refs)
                for r in done:
                    app.audit.write(dev.id, "unselect", r)
                return self._json(200, {"cancelled": done, "refused": refused}, self.cookie)
            m = re.fullmatch(r"/api/applied/([0-9a-f]{8})/stage", path)
            if m:
                status, out = outcomes.handle_stage_post(db, m.group(1), body, followup_days=app.settings.web.followup_days)
                if out.get("ok"):
                    app.audit.write(dev.id, "stage", m.group(1))
                return self._json(status, out, self.cookie)
            m = re.fullmatch(r"/api/mail/([A-Za-z0-9_.\-]{1,100})/(confirm|not-this|undo)", path)
            if m:
                fn = {"confirm": lambda: mail_apply.confirm(db, m.group(1), followup_days=app.settings.web.followup_days),
                      "not-this": lambda: mail_apply.dismiss(db, m.group(1)), "undo": lambda: mail_apply.undo(db, m.group(1))}[m.group(2)]
                out = fn()
                if out.get("ok"):
                    app.audit.write(dev.id, {"confirm": "mail_confirm", "not-this": "mail_not", "undo": "mail_undo"}[m.group(2)], m.group(1))
                return self._json(200 if out.get("ok") else 409, out, self.cookie)
            if path == "/api/mail/sync":
                ok, msg = mail_apply.start_sync(app.db)
                if ok:
                    app.audit.write(dev.id, "mail_sync", "start")
                return self._json(200 if ok else 409, {"ok": ok, "message": msg}, self.cookie)
            if path in ("/api/rescue", "/api/rescue/undo"):
                ref = body.get("ref") if isinstance(body.get("ref"), str) else ""
                fn = pages_rejected.rescue_post if path == "/api/rescue" else pages_rejected.undo_post
                status, out = fn(db, app.criteria(), ref)
                if out.get("ok"):
                    app.audit.write(dev.id, "rescue" if path == "/api/rescue" else "rescue_undo", ref)
                return self._json(status, out, self.cookie)
            if path in ("/api/rules/add", "/api/rules/undo"):
                undo = path.endswith("undo")
                status, out = pages_rejected.rule_post(
                    db, app.settings.path(app.settings.paths.criteria), body.get("word"), undo=undo,
                    open_db=app.db, load_criteria=app.criteria)
                if out.get("ok"):
                    app.audit.write(dev.id, "rule_undo" if undo else "rule_add", out.get("word", ""))
                return self._json(status, out, self.cookie)
            if path == "/api/suggestions/dismiss":
                key = body.get("key") if isinstance(body.get("key"), str) else ""
                if not any(x["name_key"] == key for x in db.lead_suggestions()):
                    return self._json(404, {"ok": False, "message": "That suggestion is already gone. Reload the page."}, self.cookie)
                db.dismiss_lead(key)
                app.audit.write(dev.id, "lead_dismiss", key[:40])
                return self._json(200, {"ok": True}, self.cookie)
            if path in ("/api/suggestions/bulk-add", "/api/suggestions/bulk-undo"):
                return self._bulk_post(db, path, body)
            if path in ("/api/companies/preview", "/api/companies/add"):
                return self._company_post(db, path, body)
            if path == "/api/devices/revoke-all":
                n = auth.revoke_all_devices(app.data_dir, dev.id)
                return self._json(200, {"ok": True, "revoked": n, "go": "/pair"}, auth.clear_cookie_header(secure=self._secure()))
            m = re.fullmatch(r"/api/live/([0-9a-f]{8})/(click|type|key)", path)
            if m:
                return self._live_post(db, m.group(1), m.group(2), body)
            m = re.fullmatch(r"/api/review/([0-9a-f]{8})/(submit|hold|skip|recheck|reopen)", path)
            if m:
                return self._review_post(db, m.group(1), m.group(2), body)
            m = re.fullmatch(r"/api/needs/([0-9a-f]{8})/(answers|heartbeat)", path)
            if m:
                return self._answers_post(db, m.group(1), m.group(2), body)
            m = re.fullmatch(r"/api/needs/([0-9a-f]{8})/(save-login|create-account)", path)
            if m:
                return self._account_post(db, m.group(1), m.group(2), body)
            m = re.fullmatch(r"/api/needs/([0-9a-f]{8})/(form-link|dismiss|undismiss)", path)
            if m:
                return self._noform_post(db, m.group(1), m.group(2), body)
            m = re.fullmatch(r"/api/needs/([0-9a-f]{8})/applied", path)
            if m:  # "Mark as applied": the owner applied by hand on the posting. Records it; submits nothing.
                st = board.resolve_ref(db, m.group(1))
                if st is None:
                    return self._json(404, {"ok": False, "message": "That job is not there anymore. Reload the page."}, self.cookie)
                jid = st.job.job_id
                key = board.status_map(db).get(jid, (board.NEW, ""))[0]
                if key not in board.HANDOFF_STATES:
                    return self._json(409, {"ok": False, "message": "This job is not waiting for you anymore. Reload the page."}, self.cookie)
                from .. import tracker
                from ..models import QueueStatus
                tracker.mark_applied(db, jid, notes="marked applied by hand from Needs you", source="web")
                if db.get_queue(jid) is not None:
                    db.set_queue(jid, QueueStatus.SKIPPED, detail="you applied by hand")
                if db.get_selection(jid) is not None:
                    db.set_selection(jid, "submitted", "You applied by hand")
                app.audit.write(dev.id, "marked_applied", m.group(1))
                return self._json(200, {"ok": True, "message": "Marked as applied. It is in your Applied list."}, self.cookie)
            m = re.fullmatch(r"/api/roles/([0-9a-f]{8})/applied", path)
            if m:  # Discover's "Mark as applied": the owner applied outside the tool. Records it; submits nothing.
                st = board.resolve_ref(db, m.group(1))
                if st is None:
                    return self._json(404, {"ok": False, "message": "That job is not there anymore. Reload the page."}, self.cookie)
                jid = st.job.job_id
                from .. import tracker
                existing = db.get_application(jid)
                if existing is not None and existing.status.value != "draft":
                    return self._json(200, {"ok": True, "message": "Already in your Sent list."}, self.cookie)
                sel = db.get_selection(jid)
                if sel is not None and sel["status"] not in ("submitted", "skipped", "failed", "cancelled"):
                    # a pick in flight belongs to the worker: never change it under its feet
                    return self._json(409, {"ok": False, "message": "This role is in progress. Finish or skip it in Applications first."}, self.cookie)
                tracker.mark_applied(db, jid, notes="marked applied by hand from Discover", source="manual",
                                     followup_days=app.settings.web.followup_days)
                app.audit.write(dev.id, "marked_applied", m.group(1))
                return self._json(200, {"ok": True, "message": "Marked as applied. It is in Applications, Sent."}, self.cookie)
            if path == "/api/applications/add":  # "+ Add an application": one made outside the tool (manual capture)
                from .. import app_events
                args = {k: body.get(k) if isinstance(body.get(k), str) else "" for k in ("company", "title", "url", "date")}
                if len(args["company"]) > 120 or len(args["title"]) > 200 or len(args["url"]) > 500:
                    return self._json(400, {"ok": False, "message": "That is too long."}, self.cookie)
                if args["url"]:
                    from .. import dashboard
                    if not dashboard.safe_url(args["url"].strip()):
                        return self._json(400, {"ok": False, "message": "The posting link must start with http:// or https://."}, self.cookie)
                try:
                    a = app_events.add_manual_application(db, args["company"], args["title"], url=args["url"],
                                                          date_applied=args["date"] or None)
                except ValueError:
                    return self._json(400, {"ok": False, "message": "Type the company and the role. The date must look like 2026-12-27."}, self.cookie)
                app.audit.write(dev.id, "application_add", outcomes.app_ref(a.application_id))
                return self._json(200, {"ok": True, "message": "Added to Sent.", "ref": outcomes.app_ref(a.application_id)}, self.cookie)
            if path in ("/api/continue", "/api/skip"):
                ref = body.get("ref") if isinstance(body.get("ref"), str) else ""
                st = board.resolve_ref(db, ref)
                if st is None:
                    return self._json(404, {"ok": False, "message": "That job is not there anymore. Reload the page."}, self.cookie)
                if not any(w["id"] == st.job.job_id for w in self._live_waiting(db)):
                    worker = app.worker
                    if worker is not None and worker.has_parked(st.job.job_id):  # type: ignore[attr-defined]
                        if path == "/api/continue":  # the page is already parked: the next step is the review
                            app.audit.write(dev.id, "continue", ref)
                            return self._json(200, {"ok": True, "message": "Opening the review.", "go": f"/review/{ref}"}, self.cookie)
                        return self._review_post(db, ref, "skip", {})
                    if board.needs_reopen(board.status_map(db).get(st.job.job_id, (board.NEW, ""))[0], worker, st.job.job_id):
                        if path == "/api/skip":
                            return self._review_post(db, ref, "skip", {})
                        return self._json(409, {"ok": False, "reopen": True, "message": review.LOST_LINE}, self.cookie)
                    return self._json(409, {"ok": False, "message": "This job is not waiting at a step right now."}, self.cookie)
                if path == "/api/continue":
                    handoff.signal_resume(st.job.job_id, app.data_dir)
                else:
                    handoff.signal_skip(st.job.job_id, app.data_dir)
                app.audit.write(dev.id, path.rsplit("/", 1)[1], ref)
                return self._json(200, {"ok": True, "message": "Sent."}, self.cookie)
        finally:
            db.close()
        self._json(404, {"ok": False, "error": "no such endpoint", "message": "The app does not know that action. Reload the page."}, self.cookie)

    def _checks_post(self, db: Database, path: str, body: dict) -> None:
        app, dev = self.app, self.dev
        if path == "/api/checks/stop":
            ok, msg = checks.stop_running(app.data_dir)
            app.audit.write(dev.id, "check_stop", "ok" if ok else "refused")
            return self._json(200 if ok else 409, {"ok": ok, "message": msg}, self.cookie)
        if path == "/api/checks/start":
            mode = body.get("mode")
            if mode not in ("quick", "daily", "retry", "resume", "full"):
                return self._json(400, {"ok": False, "message": "unknown kind of check"}, self.cookie)
            ids = None
            if mode == "resume":
                if not checks.unreached_ids(db):
                    return self._json(409, {"ok": False, "message": "Every company was reached."}, self.cookie)
            elif mode == "retry":
                cooling = checks.cooling_ids(db)
                asked = body.get("ids")
                if isinstance(asked, list):
                    ids = [i for i in dict.fromkeys(asked) if isinstance(i, str) and db.get_company(i)][:2000]
                    if not ids:
                        return self._json(400, {"ok": False, "message": "That company is not there anymore. Reload the page."}, self.cookie)
                    waiting = [cooling[i] for i in ids if i in cooling]
                    ids = [i for i in ids if i not in cooling]
                    if not ids:
                        return self._json(409, {"ok": False, "message": f"Busy site. Retry after {waiting[0]}."}, self.cookie)
                elif not checks.retry_ids(db):
                    msg = f"Nothing to retry yet. Retry after {min(cooling.values())}." if cooling else "Nothing to retry."
                    return self._json(409, {"ok": False, "message": msg}, self.cookie)
            ok, msg = checks.start_check(app.settings, mode, ids)
            if ok:  # email sync rides along once per check; silent when email is not set up
                mail_apply.start_sync(app.db)
            app.audit.write(dev.id, "check_start", mode + (f":{len(ids)}" if ids else ""))
            return self._json(200 if ok else 409, {"ok": ok, "message": msg}, self.cookie)
        if path == "/api/checks/exit":
            cid = body.get("company_id") if isinstance(body.get("company_id"), str) else ""
            action = body.get("action") if isinstance(body.get("action"), str) else ""
            ok, msg = checks.exit_company(db, app.settings, cid, action)
            if ok:
                app.audit.write(dev.id, "check_exit", f"{action}:{cid}")
            return self._json(200 if ok else 400, {"ok": ok, "message": msg}, self.cookie)
        if path == "/api/checks/test-link":
            cid = body.get("company_id") if isinstance(body.get("company_id"), str) else ""
            url = checks.clean_url(body.get("url") if isinstance(body.get("url"), str) else "")
            if url is None or db.get_company(cid) is None or not checks.resolves_public(url):
                return self._json(400, {"ok": False, "message": "That does not look like a web address."}, self.cookie)
            checks.prune_probes(app.probes)
            if not app.probe_slots.acquire(blocking=False):  # type: ignore[attr-defined]
                return self._json(429, {"ok": False, "message": "Two links are already being tested. Wait a moment and try again."},
                                  self.cookie)
            tid = checks.secrets.token_hex(6)
            app.probes[tid] = {"state": "running", "at": time.time()}
            settings, data_dir = app.settings, app.data_dir
            prober = app.prober or checks.probe_link

            def work() -> None:
                res: dict = {}
                try:
                    pdb = Database(data_dir / "jobs.db")
                    try:
                        res = prober(pdb, settings, cid, url)
                    finally:
                        pdb.close()
                except Exception:  # noqa: BLE001 - a failed test is just "could not read"
                    res = {}
                finally:
                    app.probe_slots.release()  # type: ignore[attr-defined]
                app.probes[tid] = {"state": "done", "ok": bool(res.get("ok")), "found": int(res.get("found", 0)), "at": time.time()}

            try:
                threading.Thread(target=work, name="link-test", daemon=True).start()
            except Exception:  # noqa: BLE001
                app.probe_slots.release()  # type: ignore[attr-defined]
                app.probes.pop(tid, None)
                return self._json(500, {"ok": False, "message": "Could not start the test."}, self.cookie)
            return self._json(200, {"ok": True, "id": tid}, self.cookie)
        if path == "/api/checks/fix-link":
            cid = body.get("company_id") if isinstance(body.get("company_id"), str) else ""
            url = body.get("url") if isinstance(body.get("url"), str) else ""
            ok, msg, sheet = checks.fix_link(db, app.settings, cid, url)
            if not ok:
                return self._json(400, {"ok": False, "message": msg}, self.cookie)
            app.audit.write(dev.id, "check_fixlink", cid)
            started, _ = checks.start_check(app.settings, "retry", [cid])
            note = "Saved. Checking it now." if started else "Saved. It will be checked in the next check."
            if not sheet:  # an .xlsx (or a sheet without that row) cannot be edited here
                note = checks.SHEET_NOTE + (" Checking it now." if started else " It will be checked in the next check.")
            return self._json(200, {"ok": True, "message": note, "started": started, "sheet": sheet}, self.cookie)
        return self._json(404, {"ok": False, "error": "no such endpoint", "message": "The app does not know that action. Reload the page."}, self.cookie)

    def _links_post(self, path: str, body: dict) -> None:
        """Add jobs by link: parse the pasted lines or the CSV text, then add them in the background (the worker is never started)."""
        app, dev = self.app, self.dev
        text, csv_text = body.get("text"), body.get("csv")
        try:
            if isinstance(csv_text, str) and csv_text.strip():
                rows = link_add.parse_csv(csv_text)
            elif isinstance(text, str) and text.strip():
                rows = link_add.parse_lines(text)
            else:
                raise link_add.InputError("Paste at least one link, or choose a CSV file.")
        except link_add.InputError as e:
            return self._json(400, {"ok": False, "message": str(e)}, self.cookie)
        if not rows:
            return self._json(400, {"ok": False, "message": "That file has no rows under its header."}, self.cookie)
        make = app.link_reader or link_add.default_reader_factory(app.settings)  # type: ignore[attr-defined]
        try:
            jid = app.links.start(app.settings, app.db, app.criteria(), make, rows)  # type: ignore[attr-defined]
        except link_add.Busy:
            return self._json(409, {"ok": False, "message": "Links are already being added. Wait for that to finish."}, self.cookie)
        app.audit.write(dev.id, "links_add", str(len(rows)))
        return self._json(200, {"ok": True, "id": jid, "total": len(rows)}, self.cookie)

    def _bulk_post(self, db: Database, path: str, body: dict) -> None:
        """Bulk add from Suggestions: start a background batch (returns its id at once), or undo the last one."""
        app, dev = self.app, self.dev
        if path == "/api/suggestions/bulk-undo":
            jid = body.get("id") if isinstance(body.get("id"), str) else ""
            status, out = app.bulk.undo(db, app.settings, jid)  # type: ignore[attr-defined]
            if out.get("ok"):
                app.audit.write(dev.id, "company_add_bulk_undo", str(out.get("removed", 0)))
            return self._json(status, out, self.cookie)
        keys = body.get("keys")
        if not isinstance(keys, list) or not keys or not all(isinstance(k, str) for k in keys):
            return self._json(400, {"ok": False, "message": "Pick at least one company first."}, self.cookie)
        if len(keys) > bulk_add.MAX_KEYS:
            return self._json(400, {"ok": False, "message": f"Add at most {bulk_add.MAX_KEYS} companies at a time."}, self.cookie)
        want = list(dict.fromkeys(keys))
        have = {x["name_key"]: x for x in db.lead_suggestions()}
        picked = [have[k] for k in want if k in have]  # the name and link come from the saved suggestion, never from the page
        if not picked:
            return self._json(404, {"ok": False, "message": "Those suggestions are already gone. Reload the page."}, self.cookie)
        try:
            jid = app.bulk.start(app.settings, app.db, app.criteria(), app.previewer or checks.preview_company, picked)  # type: ignore[attr-defined]
        except bulk_add.Busy:
            return self._json(409, {"ok": False, "message": "A batch is already running. Wait for it to finish."}, self.cookie)
        app.audit.write(dev.id, "company_add_bulk", str(len(picked)))
        return self._json(200, {"ok": True, "id": jid, "total": len(picked)}, self.cookie)

    def _company_post(self, db: Database, path: str, body: dict) -> None:
        """Test a new company's link, then save it. Saving needs a finished, successful test of the same name and link."""
        app, dev = self.app, self.dev
        name = checks.clean_name(body.get("name"))
        url = checks.clean_url(body.get("url") if isinstance(body.get("url"), str) else "")
        if name is None:
            return self._json(400, {"ok": False, "message": f"Type the company name (2 to {checks.ADD_NAME_MAX} characters)."}, self.cookie)
        if url is None or not checks.resolves_public(url):
            return self._json(400, {"ok": False, "message": "That does not look like a web address. Paste a link that starts with http:// or https://."},
                              self.cookie)
        if path == "/api/companies/add":
            # Take the test token first (pop is atomic): of two simultaneous saves only one gets the result.
            res = app.probes.pop(body.get("test") if isinstance(body.get("test"), str) else "", None)
            if not (res and res.get("state") == "done" and res.get("ok") and res.get("name") == name and res.get("url") == url):
                return self._json(409, {"ok": False, "message": "Check the link first, then save."}, self.cookie)
            ok, msg, cid, sheet = checks.add_company(db, app.settings, name, url)
            if not ok:
                return self._json(409, {"ok": False, "message": msg}, self.cookie)
            try:
                from ..sheets.dedupe import name_key
                db.dismiss_lead(name_key(name))  # it is a tracked company now: drop it from Suggestions
            except Exception:  # noqa: BLE001 - never fails a save
                pass
            app.audit.write(dev.id, "company_add", cid)
            started, _ = checks.start_check(app.settings, "retry", [cid])
            note = "Saved. Checking it now." if started else "Saved. It will be checked in the next check."
            if not sheet:
                note = checks.SHEET_NOTE.replace("or the next import will undo this.", "so it stays there.") + (
                    " Checking it now." if started else " It will be checked in the next check.")
            return self._json(200, {"ok": True, "message": note, "started": started, "sheet": sheet}, self.cookie)
        dup = checks.find_duplicate(db, app.settings, name, url)
        if dup:
            return self._json(200, {"ok": False, "state": "done", "duplicate": dup["kind"], "message": checks.duplicate_message(dup)}, self.cookie)
        checks.prune_probes(app.probes)
        if not app.probe_slots.acquire(blocking=False):  # type: ignore[attr-defined]
            return self._json(429, {"ok": False, "message": "Two links are already being tested. Wait a moment and try again."}, self.cookie)
        tid = checks.secrets.token_hex(6)
        app.probes[tid] = {"state": "running", "at": time.time()}
        settings, data_dir, crit = app.settings, app.data_dir, app.criteria()
        previewer = app.previewer or checks.preview_company

        def work() -> None:
            res: dict = {}
            try:
                pdb = Database(data_dir / "jobs.db")
                try:
                    res = previewer(pdb, settings, crit, name, url)
                finally:
                    pdb.close()
            except Exception:  # noqa: BLE001
                res = {}
            finally:
                app.probe_slots.release()  # type: ignore[attr-defined]
            app.probes[tid] = {"state": "done", "ok": bool(res.get("ok")), "found": int(res.get("found", 0)),
                               "passing": int(res.get("passing", 0)), "samples": [str(x) for x in res.get("samples", [])][:3],
                               "message": str(res.get("message") or "The app could not read that page. Check the link and try again."),
                               "name": name, "url": url, "at": time.time()}

        try:
            threading.Thread(target=work, name="company-test", daemon=True).start()
        except Exception:  # noqa: BLE001
            app.probe_slots.release()  # type: ignore[attr-defined]
            app.probes.pop(tid, None)
            return self._json(500, {"ok": False, "message": "Could not start the test. Try again."}, self.cookie)
        return self._json(200, {"ok": True, "id": tid}, self.cookie)

    def _noform_post(self, db: Database, ref: str, action: str, body: dict) -> None:
        """The ways out of "No form found" (A114). form-link: save the owner's link to the application form for this
        one job and start it again from there. dismiss: the existing skip path. undismiss: put a dismissed one back.
        Nothing here submits anything. The audit line carries the ref only, never the link."""
        app, dev, worker = self.app, self.dev, self.app.worker
        st = board.resolve_ref(db, ref)
        if st is None:
            return self._json(404, {"ok": False, "message": "That job is not there anymore. Reload the page."}, self.cookie)
        jid = st.job.job_id
        key, _ = board.status_map(db).get(jid, (board.NEW, ""))
        if action == "undismiss":
            q = db.get_queue(jid)
            if q is None or q["status"] != "skipped" or q["detail"] != "skipped from the web app" or not st.is_open:
                return self._json(409, {"ok": False, "message": "That cannot be undone now. Reload the page."}, self.cookie)
            db.set_queue(jid, "needs_human", reason="no_form", detail="I can't find the application form.")
            if db.get_selection(jid) is not None:
                db.set_selection(jid, "needs_you", review.NO_FORM_LINE)
            app.audit.write(dev.id, "dismiss_undo", ref)
            return self._json(200, {"ok": True, "message": "Back in Needs you."}, self.cookie)
        if key not in board.HANDOFF_STATES:
            return self._json(409, {"ok": False, "message": "This job is not waiting for you anymore. Reload the page."}, self.cookie)
        if worker is None:
            return self._json(503, {"ok": False, "message": "The app is in viewing-only mode, so nothing can be started from here."}, self.cookie)
        if action == "dismiss":
            res = worker.request("skip", jid, wait=4.0)  # type: ignore[attr-defined]
            if not res.get("ok"):
                return self._json(409, {"ok": False, "message": plain.scrub(res.get("message", ""), 300) or "Could not dismiss it."}, self.cookie)
            app.audit.write(dev.id, "dismiss", ref)
            return self._json(200, {"ok": True, "message": "Dismissed."}, self.cookie)
        link = body.get("url")
        url, why = formlink.check(link if isinstance(link, str) else "", st.job, db.get_company(st.job.company_id))
        if url is None:
            return self._json(400, {"ok": False, "message": why}, self.cookie)
        db.set_apply_override(jid, url)
        app.audit.write(dev.id, "form_link", ref)
        res = worker.request("reopen", jid, wait=4.0)  # type: ignore[attr-defined]
        if not res.get("ok"):
            return self._json(409, {"ok": False, "message": "Your link is saved. " + plain.scrub(res.get("message", ""), 240)}, self.cookie)
        return self._json(200, {"ok": True, "message": "Trying again from your link…"}, self.cookie)

    def _answers_post(self, db: Database, ref: str, action: str, body: dict) -> None:
        """answers: the owner's answers to the open questions of a waiting job (A116). They are checked against the
        questions the page really has, remembered if asked, and given to the browser flow, which fills them into the
        page and goes on. heartbeat: the owner is on the hand-off page, so the wait is kept open."""
        app, dev = self.app, self.dev
        st = board.resolve_ref(db, ref)
        if st is None:
            return self._json(404, {"ok": False, "message": "That job is not there anymore. Reload the page."}, self.cookie)
        jid = st.job.job_id
        worker = app.worker
        if action == "heartbeat":
            alive = handoff.heartbeat(jid, app.data_dir, minutes=app.settings.handoff.wait_minutes)
            return self._json(200, {"ok": True, "waiting": alive}, self.cookie)
        hand = worker.waiting.get(jid) if worker is not None else None  # type: ignore[attr-defined]
        if hand is None or not any(w["id"] == jid for w in self._live_waiting(db)):
            return self._json(409, {"ok": False, "message": "This job is not waiting for answers right now. Reload the page."}, self.cookie)
        fields = list(getattr(hand, "fields", None) or [])
        if not fields:
            return self._json(409, {"ok": False, "message": "There is nothing to answer here. Use Continue."}, self.cookie)
        clean, keep, err = answers_mod.validate(fields, body)
        if err:
            return self._json(400, {"ok": False, "message": err}, self.cookie)
        saved = 0
        try:
            saved = answers_mod.remember(app.settings, self._company_name(db, st), jid, fields, clean, keep)
        except Exception as e:  # noqa: BLE001 - a bank that cannot be written never loses the answers
            log.warning("answers: could not remember: %s", type(e).__name__)
        hand.answers = clean
        handoff.signal_resume(jid, app.data_dir)
        app.audit.write(dev.id, "answers", ref)  # the job only, never the answers
        return self._json(200, {"ok": True, "n": len(clean), "remembered": saved, "message": "Sent. Filling them in."}, self.cookie)

    def _account_post(self, db: Database, ref: str, action: str, body: dict) -> None:
        """Keychain sign-in steps of a waiting job (A112). save-login: {email, password} for the host the job waits at.
        create-account: {confirm: true} to "Create an account on <host>?". The host comes from the waiting job, never
        from the request. The password is never logged, audited or echoed back."""
        st = board.resolve_ref(db, ref)
        if st is None:
            return self._json(404, {"ok": False, "message": "That job is not there anymore. Reload the page."}, self.cookie)
        jid = st.job.job_id
        if not any(w["id"] == jid for w in self._live_waiting(db)):
            return self._json(409, {"ok": False, "message": "This job is not waiting for a sign-in right now."}, self.cookie)
        try:
            if action == "save-login":
                email, pw = body.get("email"), body.get("password")
                if not isinstance(email, str) or not isinstance(pw, str):
                    return self._json(400, {"ok": False, "message": "Enter the email and the password."}, self.cookie)
                host = handoff.save_login(jid, email, pw, self.app.data_dir)
            else:
                if body.get("confirm") is not True:
                    return self._json(400, {"ok": False, "message": "Confirm to create the account."}, self.cookie)
                host = handoff.allow_account(jid, self.app.data_dir)
        except handoff.HandoffError as e:
            return self._json(409, {"ok": False, "message": str(e)}, self.cookie)
        self.app.audit.write(self.dev.id, "save_login" if action == "save-login" else "create_account", ref)
        return self._json(200, {"ok": True, "host": host, "message": "Saved. Signing in." if action == "save-login" else "Going ahead."}, self.cookie)

    def _live_post(self, db: Database, ref: str, kind: str, body: dict) -> None:
        app, dev, worker = self.app, self.dev, self.app.worker
        st = board.resolve_ref(db, ref)
        if st is None:
            return self._json(404, {"ok": False, "message": "That job is not there anymore. Reload the page."}, self.cookie)
        jid = st.job.job_id
        if worker is None or not worker.can_interact(jid):  # type: ignore[attr-defined]
            return self._json(409, {"ok": False, "message": "This job is not waiting at a step right now."}, self.cookie)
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
            return self._json(404, {"ok": False, "message": "That job is not there anymore. Reload the page."}, self.cookie)
        jid = st.job.job_id
        if worker is None:
            return self._json(503, {"ok": False, "message": "The app is in viewing-only mode, so nothing can be sent from here."}, self.cookie)
        key, _ = board.status_map(db).get(jid, (board.NEW, ""))
        parked = worker.has_parked(jid)  # type: ignore[attr-defined]
        lost = board.needs_reopen(key, worker, jid) and key in board.HANDOFF_STATES
        if lost and action in ("reopen", "skip"):
            pass  # a hand-off with no page: Resume (the worker refuses a closed posting in words), or Skip it (A110)
        elif not (key == "ready_to_review" or (key == "needs_you" and parked) or (action not in ("submit", "recheck") and key == "held")):
            if action == "submit":
                app.audit.write(dev.id, "submit_refused", ref + ":not_waiting")
            return self._json(409, {"ok": False, "message": "This job is not waiting for review anymore. Reload the page."}, self.cookie)
        ack = False
        if action == "submit" and not parked:  # nothing is open behind this review: refuse here, say what to do, log it honestly
            app.audit.write(dev.id, "submit_refused", ref + ":not_open")
            return self._json(409, {"ok": False, "reopen": True, "message": review.NOT_OPEN}, self.cookie)
        if action == "submit":
            if body.get("confirm") != "submit":  # exactly the word the owner typed; the sheet sends it verbatim
                return self._json(400, {"ok": False, "message": "Type the word submit to confirm."}, self.cookie)
            ack = body.get("ack") is True
            company = self._company_name(db, st)
            empty = review.read_state(review.packet_folder(app.settings, st, company)).get("required_empty") or []
            if empty and not ack:
                return self._json(409, {"ok": False, "message": "Required fields are still empty. Fill them in the live view and tick the box, or hold this job."}, self.cookie)
        if action != "submit":  # a submit is logged only once the worker has let it through (below)
            app.audit.write(dev.id, action, ref + (":ack" if ack else ""))
        extra: dict = {}
        if action == "submit":
            raw = body.get("acks")
            extra = {"ack": ack, "acks": [x for x in raw if isinstance(x, str)][:200] if isinstance(raw, list) else [],
                     "plan": body.get("plan") if isinstance(body.get("plan"), str) else ""}
        res = worker.request(action, jid, wait=4.0, **extra)  # type: ignore[attr-defined]
        if action == "submit":
            took = bool(res.get("ok")) or bool(res.get("busy"))  # busy = queued, it will still run
            app.audit.write(dev.id, "submit" if took else "submit_refused", ref + (":ack" if ack else "") + ("" if took else ":reopen" if res.get("reopen") else ":refused"))
        if res.get("busy"):  # queued behind another step: it will run, and the page shows the outcome
            return self._json(202, {"ok": True, "queued": True, "message": "Queued. The Mac will do it as soon as it is free."}, self.cookie)
        return self._json(200 if res.get("ok") else 409, {"ok": bool(res.get("ok")), "message": plain.scrub(res.get("message", ""), 300),
                                                          "status": res.get("status", ""), **({"reopen": True} if res.get("reopen") else {})}, self.cookie)
