"""Shared helpers for the web app tests: a temp data dir, a real server on an ephemeral 127.0.0.1 port, a tiny client."""

from __future__ import annotations

import http.client
import json
import tempfile
import unittest
from pathlib import Path
from urllib.parse import urlencode

from job_applier.config import PaceSettings, Settings
from job_applier.db import Database
from job_applier.models import Company, Criteria, Job, Stage
from job_applier.web import server

CRIT = Criteria(title_include=["engineer"], title_exclude=["senior"])


class WebBase(unittest.TestCase):
    criteria = CRIT
    worker = None

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.settings = Settings(root=self.root, pace=PaceSettings(mode="selected"))
        self.data = self.settings.data_dir
        self.db = Database(self.data / "jobs.db")
        self.addCleanup(self.db.close)
        self.db.upsert_company(Company(company_id="acme", name="Acme"))
        self.n = 0
        self.app = server.App(self.settings, self.data, worker=self.worker, criteria_loader=lambda s: self.criteria)
        self.srv = server.make_server(self.app, "127.0.0.1", 0)
        self.port = self.srv.server_address[1]
        self.thread = server.serve_in_thread(self.srv)
        self.addCleanup(self.stop)

    def stop(self):
        self.srv.shutdown()
        self.srv.server_close()
        self.thread.join(5)

    def add_job(self, title="Software Engineer", stage=Stage.PASSED_FILTER, desc="Build things.", location="Toronto, ON"):
        self.n += 1
        j = Job(Job.make_id("acme", "greenhouse", str(self.n)), "acme", "greenhouse", str(self.n), title,
                location=location, description_text=desc, url=f"https://example.com/j{self.n}")
        self.db.upsert_seen_jobs([j])
        self.db.conn.execute("UPDATE jobs SET stage=? WHERE job_id=?", (stage.value, j.job_id))
        self.db.conn.commit()
        return j

    def request(self, method, path, *, headers=None, body=None, cookie=None, json_body=None, csrf=None, form=None):
        h = {"Host": f"127.0.0.1:{self.port}"}
        h.update(headers or {})
        if cookie:
            h["Cookie"] = f"ja_session={cookie}"
        data = None
        if json_body is not None:
            data = json.dumps(json_body).encode()
            h["Content-Type"] = "application/json"
        elif form is not None:
            data = urlencode(form).encode()
            h["Content-Type"] = "application/x-www-form-urlencoded"
        elif body is not None:
            data = body
        if csrf:
            h["X-CSRF-Token"] = csrf
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        try:
            c.putrequest(method, path, skip_host=True, skip_accept_encoding=True)
            for k, v in h.items():
                c.putheader(k, v)
            c.putheader("Content-Length", str(len(data or b"")))
            c.endheaders(data)
            r = c.getresponse()
            return r.status, {k.lower(): v for k, v in r.getheaders()}, r.read()
        finally:
            c.close()

    def pair(self, headers=None):
        """Pair a device; returns (token, csrf)."""
        from job_applier.web import auth
        code = self.app.pairing.new_code()
        st, hd, _ = self.request("POST", "/pair", form={"code": code}, headers=headers)
        assert st == 303, st
        token = hd["set-cookie"].split(";")[0].split("=", 1)[1]
        return token, auth.csrf_for(token)

    def api(self, path, body, token, csrf):
        st, _, data = self.request("POST", path, json_body=body, cookie=token, csrf=csrf)
        return st, json.loads(data)


# ---------------------------------------------------------------- fakes for the live view and review tests

import threading  # noqa: E402
import time  # noqa: E402
from types import SimpleNamespace  # noqa: E402


class FakePage:
    """Records every call with the name of the thread that made it (it must be the worker thread)."""

    def __init__(self, size=(400, 300)):
        self.calls: list[tuple] = []
        self.threads: set[str] = set()
        self.size = list(size)
        self.closed = False
        self.mouse = SimpleNamespace(click=lambda x, y: self._rec("click", x, y), wheel=lambda dx, dy: self._rec("wheel", dx, dy))
        self.keyboard = SimpleNamespace(type=lambda t: self._rec("type", t), press=lambda k: self._rec("press", k))

    def _rec(self, *call):
        self.threads.add(threading.current_thread().name)
        self.calls.append(call)

    def screenshot(self, **kw):
        self._rec("screenshot", kw.get("type"), kw.get("quality"))
        return b"\xff\xd8\xff fake jpeg"

    def evaluate(self, js):
        self._rec("evaluate")
        return self.size

    def go_back(self, timeout=0):
        self._rec("back")

    def close(self):
        self._rec("close")
        self.closed = True

    def is_closed(self):
        return self.closed


class FakeParked:
    def __init__(self, page=None, required_empty=()):
        self.page = page or FakePage()
        self.acc = SimpleNamespace(required_empty=list(required_empty), uploaded=[])
        self.keep = False


class FakeBackend:
    """Stands in for worker.RealBackend: scripted fill, recorded submit, no browser."""

    def __init__(self, script=None):
        self.script = script
        self.submitted: list[tuple[str, str]] = []
        self.empty: list[str] = []
        self.calls: list[str] = []

    def process(self, job_id, report, hooks):
        self.calls.append(job_id)
        return self.script(job_id, report, hooks)

    def required_blockers(self, labels):
        return list(labels)

    def required_empty(self, parked):
        return list(self.empty)

    def submit(self, job_id, parked):
        self.submitted.append((job_id, threading.current_thread().name))
        return "submitted", "Submitted to Acme"


def wait_for(cond, seconds=8.0):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if cond():
            return True
        time.sleep(0.02)
    return False
