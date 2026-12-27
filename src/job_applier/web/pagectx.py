"""What every page renderer gets (UI reorg, A-IA). server.py builds one PageCtx per GET and hands it to the page
module's render(ctx), so page modules never need to edit server.py. A renderer returns the HTML, or (status, HTML)."""

from __future__ import annotations

from dataclasses import dataclass, field
from urllib.parse import parse_qs

from ..db import Database


@dataclass
class PageCtx:
    app: object  # server.App: settings, data_dir, worker, devices, criteria()
    db: Database  # open for the request; the server closes it
    dev: object  # the paired device (id, csrf)
    csrf: str
    counts: dict  # nav counts (needs, review, queue, checks, suggestions...)
    needs: list[dict]  # server._needs(db): rows waiting on the owner
    path: str
    raw_query: str = ""
    local: bool = False  # the request comes from the Mac itself (Pair a phone is offered)
    extra: dict = field(default_factory=dict)  # server-side helpers a page may need (e.g. "live_waiting")

    @property
    def query(self) -> dict[str, str]:
        return {k: v[0] for k, v in parse_qs(self.raw_query).items()}

    @property
    def worker(self) -> bool:
        return getattr(self.app, "worker", None) is not None

    @property
    def settings(self):
        return self.app.settings  # type: ignore[attr-defined]
