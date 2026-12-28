"""Applications /applications (UI reorg): one Board of progress through the tool (Picked, Filling, Needs you, Ready to
check, Sent, Closed) and a List view (the grouped In-progress list, then the Sent list that used to be History).
?tab=sent is the old History deep link: it opens the List. apps.js polls /applications?fragment=1 for the body."""

from __future__ import annotations

from datetime import date

from ..apply import handoff
from . import answers as answers_mod, board, outcomes, pages_addlink, pages_apps, views
from .pagectx import PageCtx


def _steps(ctx: PageCtx, rows: list[dict]) -> dict:
    """{ref: 'Application Questions, 3 of 4'} for the jobs being filled, from the saved step log."""
    out = {}
    for r in rows:
        if r["status"] in ("tailoring", "filling"):
            try:
                t = pages_apps.step_text(answers_mod.progress(handoff.load_steps(r["job_id"], ctx.app.data_dir)))
            except Exception:  # noqa: BLE001 - a missing log never breaks the page
                t = ""
            if t:
                out[r["ref"]] = t
    return out


def render(ctx: PageCtx):
    db, app, q = ctx.db, ctx.app, ctx.query
    qrows = board.queue_rows(db, app.worker)
    apps_rows = outcomes.list_applications(db)
    outcomes.attach_source(db, apps_rows)
    steps = _steps(ctx, qrows)
    if q.get("fragment") == "1":
        return pages_apps.body(qrows, ctx.needs, apps_rows, steps)
    outcomes.sent_files(db, app.settings, apps_rows)
    sent = outcomes.sent_section(apps_rows, stage=q.get("stage", ""), q=q.get("q", "")[:80])
    force = q.get("tab") == "sent" or bool(q.get("stage") or q.get("q"))
    return pages_apps.queue_page(qrows, ctx.needs, apps_rows, csrf=ctx.csrf, worker=ctx.worker, counts=ctx.counts, steps=steps,
                                 sent_html=sent, add_html=outcomes.add_toolbar(date.today().isoformat()) + pages_addlink.BUTTON + pages_addlink.PANEL,
                                 view="list" if force else "board", force=force)
