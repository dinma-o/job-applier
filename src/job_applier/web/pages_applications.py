"""Applications /applications (UI reorg, A-IA): In progress (the old /queue list, default) and Sent (?tab=sent, the
old /history). apps.js polls /applications?fragment=1 for the In progress body."""

from __future__ import annotations

from . import board, outcomes, pages_apps, views
from .pagectx import PageCtx


def render(ctx: PageCtx):
    db, app, q = ctx.db, ctx.app, ctx.query
    if q.get("tab") == "sent":
        hist = outcomes.list_applications(db)
        outcomes.sent_files(db, app.settings, hist)
        return views.layout("History", outcomes.applied_fragment(hist, stage=q.get("stage", ""), q=q.get("q", "")[:80]),
                            csrf=ctx.csrf, counts=ctx.counts, scripts=("ui.js", "applied.js"), active="/history", page="history")
    qrows = board.queue_rows(db, app.worker)
    apps_rows = outcomes.list_applications(db)
    if q.get("fragment") == "1":
        return pages_apps.body(qrows, ctx.needs, apps_rows)
    return pages_apps.queue_page(qrows, ctx.needs, apps_rows, csrf=ctx.csrf, worker=ctx.worker, counts=ctx.counts)
