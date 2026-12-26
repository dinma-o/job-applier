"""Bulk add from the Suggestions page: test every suggested company's link, then save the good ones in one go.

The rules are the single Add-company rules: the link is cleaned and checked for private addresses (checks.clean_url,
checks.resolves_public), it is tested by checks.preview_company (or the injected previewer), duplicates are skipped, and
only a test that succeeded is saved. The saving is checks.add_companies_bulk: one locked, atomic sheet append with one
backup. Nothing here runs by itself: the owner starts a batch from the page, and the importer never calls this module.
"""

from __future__ import annotations

import logging
import secrets
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import urlsplit

from . import checks

log = logging.getLogger(__name__)

MAX_KEYS = 200
WORKERS = 3  # tests running at once (3 to 4)
HOST_GAP = 1.5  # seconds between two tests that start on the same host
UNDO_SECONDS = 600
KEEP_JOBS = 5


class Busy(Exception):
    """A batch is already running."""


def board_link(apply_url: str) -> str:
    """The careers or board link for a suggestion: the board root when the apply link is on a known ATS (Greenhouse, Lever,
    Ashby, Workday tenant, SmartRecruiters, Workable), else the apply link as it is. '' when it is not a usable link."""
    from .discovery.detect import detect_from_url
    from .models import AtsType

    clean = checks.clean_url(apply_url or "")
    if not clean:
        return ""
    try:
        ats, cfg = detect_from_url(clean)
        parts = urlsplit(clean)
        host, segs = (parts.hostname or "").lower(), [s for s in parts.path.split("/") if s]
        root = ""
        token = str(cfg.get("token") or "")
        if ats == AtsType.GREENHOUSE and token:
            root = f"https://boards.greenhouse.io/{token}"
        elif ats == AtsType.LEVER and token:
            root = f"https://{host if host.endswith('.lever.co') and host.startswith('jobs.') else 'jobs.lever.co'}/{token}"
        elif ats == AtsType.ASHBY and token:
            root = f"https://jobs.ashbyhq.com/{token}"
        elif ats == AtsType.SMARTRECRUITERS and token:
            root = f"https://jobs.smartrecruiters.com/{token}"
        elif ats == AtsType.WORKABLE and token:
            root = f"https://apply.workable.com/{token}"
        elif host.endswith((".myworkdayjobs.com", ".myworkdaysite.com")):
            cut = next((i for i, s in enumerate(segs) if s.lower() in ("job", "jobs", "details")), len(segs))
            if cut:
                root = f"https://{host}/" + "/".join(segs[:cut])
        if root and detect_from_url(root)[0] == ats and checks.clean_url(root):
            return checks.clean_url(root) or clean
    except Exception as e:  # noqa: BLE001 - fall back to the link as given
        log.info("board link not derived: %s", type(e).__name__)
    return clean


class _Pacer:
    """At most one test start per host every ``gap`` seconds."""

    def __init__(self, gap: float):
        self.gap, self._next, self._lock = gap, {}, threading.Lock()

    def wait(self, host: str) -> None:
        if self.gap <= 0 or not host:
            return
        with self._lock:
            now = time.monotonic()
            start = max(now, self._next.get(host, 0.0))
            self._next[host] = start + self.gap
        if start > now:
            time.sleep(start - now)


class BulkRunner:
    def __init__(self, workers: int = WORKERS, host_gap: float = HOST_GAP, undo_seconds: int = UNDO_SECONDS):
        self.workers, self.host_gap, self.undo_seconds = max(1, min(4, workers)), host_gap, undo_seconds
        self.jobs: dict[str, dict] = {}
        self.latest = ""
        self._lock = threading.Lock()

    # ------------------------------------------------------------------ start
    def start(self, settings, open_db, criteria, previewer, suggestions: list[dict]) -> str:
        with self._lock:
            if any(j["state"] != "done" for j in self.jobs.values()):
                raise Busy()
            jid = secrets.token_hex(6)
            job = {"id": jid, "state": "running", "total": len(suggestions), "tested": 0, "ok": 0, "unreadable": 0,
                   "duplicate": 0, "added": 0, "results": {}, "undo_until": 0.0, "undo": [], "undone": False,
                   "sheet": True, "names": {s["name_key"]: s["name"] for s in suggestions}}
            self.jobs[jid] = job
            self.latest = jid
            old = [k for k in self.jobs if k != jid]
            while len(self.jobs) > KEEP_JOBS and old:
                self.jobs.pop(old.pop(0), None)
        threading.Thread(target=self._run, args=(job, settings, open_db, criteria, previewer, suggestions),
                         name="bulk-add", daemon=True).start()
        return jid

    def _bump(self, job: dict, field: str) -> None:
        with self._lock:
            job["tested"] += 1
            job[field] += 1

    def _test_one(self, job, settings, open_db, criteria, previewer, pacer, s) -> tuple[str, str]:
        """(outcome, link) where outcome is ok | unreadable | duplicate."""
        key, name = s["name_key"], s["name"]
        outcome, link = "unreadable", ""
        try:
            link = board_link(s.get("apply_url") or "")
            nm = checks.clean_name(name)
            if link and nm and checks.resolves_public(link):
                db = open_db()
                try:
                    dup = checks.find_duplicate(db, settings, nm, link)
                    if dup:
                        outcome = "duplicate"
                    else:
                        pacer.wait((urlsplit(link).hostname or "").lower())
                        res = previewer(db, settings, criteria, nm, link) or {}
                        if res.get("duplicate"):
                            outcome = "duplicate"
                        elif res.get("ok"):
                            outcome = "ok"
                finally:
                    db.close()
        except Exception as e:  # noqa: BLE001 - one bad company never stops the batch
            log.info("bulk test failed: %s", type(e).__name__)
            outcome = "unreadable"
        self._bump(job, {"ok": "ok", "duplicate": "duplicate"}.get(outcome, "unreadable"))
        return outcome, link

    def _run(self, job, settings, open_db, criteria, previewer, suggestions) -> None:
        try:
            pacer = _Pacer(self.host_gap)
            with ThreadPoolExecutor(max_workers=self.workers, thread_name_prefix="bulk-test") as pool:
                futs = [(s, pool.submit(self._test_one, job, settings, open_db, criteria, previewer, pacer, s)) for s in suggestions]
            tested = [(s, *f.result()) for s, f in futs]
            to_add = [(s["name_key"], s["name"], link) for s, outcome, link in tested if outcome == "ok"]
            db = open_db()
            try:
                saved = {r["key"]: r for r in checks.add_companies_bulk(db, settings, to_add)} if to_add else {}
                results, undo = {}, []
                for s, outcome, link in tested:
                    key = s["name_key"]
                    if outcome == "ok":
                        r = saved.get(key) or {}
                        outcome = "added" if r.get("ok") else ("duplicate" if r.get("duplicate") else "unreadable")
                        if outcome == "added":
                            undo.append((key, r["cid"], r["name"], r["url"]))
                            if r.get("sheet") is False:
                                job["sheet"] = False
                    results[key] = outcome
                    if outcome in ("added", "duplicate"):
                        db.dismiss_lead(key)
            finally:
                db.close()
            with self._lock:
                job.update(results=results, undo=undo, added=len(undo),
                           duplicate=sum(v == "duplicate" for v in results.values()),
                           unreadable=sum(v == "unreadable" for v in results.values()),
                           undo_until=time.time() + self.undo_seconds)
        except Exception as e:  # noqa: BLE001
            log.warning("bulk add stopped: %s", type(e).__name__)
            with self._lock:
                job["error"] = "The app hit a problem part-way. Nothing half-saved: reload and check the list."
        finally:
            with self._lock:
                job["state"] = "done"

    # ------------------------------------------------------------------ read
    def status(self, jid: str = "") -> dict | None:
        with self._lock:
            job = self.jobs.get(jid or self.latest)
            if job is None:
                return None
            left = max(0, int(job["undo_until"] - time.time())) if job["state"] == "done" and not job["undone"] else 0
            out = {k: job[k] for k in ("id", "state", "total", "tested", "ok", "unreadable", "duplicate", "added", "sheet")}
            out.update(results=dict(job["results"]) if job["state"] == "done" else {}, undo_left=left if job["undo"] else 0,
                       undone=job["undone"], error=job.get("error", ""))
            return out

    # ------------------------------------------------------------------ undo
    def undo(self, db, settings, jid: str) -> tuple[int, dict]:
        with self._lock:
            job = self.jobs.get(jid)
            if job is None or job["state"] != "done" or not job["undo"]:
                return 404, {"ok": False, "message": "There is nothing to undo."}
            if job["undone"]:
                return 409, {"ok": False, "message": "That batch was already undone."}
            if time.time() > job["undo_until"]:
                return 409, {"ok": False, "message": "The 10 minutes to undo this batch are over. Remove companies from your sheet instead."}
            job["undone"] = True
            items = list(job["undo"])
        res = checks.remove_added_companies(db, settings, [(cid, n, u) for _k, cid, n, u in items])
        for key, cid, _n, _u in items:
            if db.get_company(cid) is None:  # really removed: its suggestion comes back
                db.undismiss_lead(key)
        n = res["removed"]
        msg = f"Removed {n} {'company' if n == 1 else 'companies'} and brought {'it' if n == 1 else 'them'} back to Suggestions."
        if res["kept"]:
            msg += f" {res['kept']} could not be removed because they were already checked."
        return 200, {"ok": True, "message": msg, **res}
