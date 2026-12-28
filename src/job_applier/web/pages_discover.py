"""Discover /discover (UI reorg, A-IA): every open role worth seeing, in fit order. Views: Open (default), Maybe, Hidden,
Filtered out (?view=filtered, the old /rejected), Location unconfirmed (?view=unconfirmed, the old /unconfirmed)."""

from __future__ import annotations

from .. import manual_only
from . import board, outcomes, pages_board, pages_rejected, views
from .pagectx import PageCtx


def board_data(ctx: PageCtx, *, overview: bool = True) -> dict:
    """The Board's rows and panels (shared by Discover and, for now, Home)."""
    app, db = ctx.app, ctx.db
    crit = app.criteria()
    gu = app.settings.ingest.enrich_giveup_attempts
    rows, d = board.board_rows(db, crit, scorer=board.profile_scorer(app.settings), giveup_attempts=gu)
    adds = db.link_adds()  # the advisory notes of the jobs added by link
    if adds:
        for r in rows + d.get("maybe_rows", []) + d.get("hidden_rows", []):
            r["linkwarns"] = (adds.get(r["job_id"]) or {}).get("warnings", [])
    if not overview:  # Discover only lists roles: skip the Home-only numbers
        return {"rows": rows, "d": d, "crit": crit, "giveup": gu}
    try:
        s = app.settings
        manual_n = len(manual_only.load_manual_only(s.path(s.paths.manual_only)))
    except Exception:  # noqa: BLE001
        manual_n = None
    ov = board.overview(db, rows, d, manual_n)
    return {"rows": rows, "d": d, "crit": crit, "giveup": gu, "ov": ov}


def board_page(ctx: PageCtx, active: str) -> str:
    """The pre-reorg Board, unchanged (list, bands, details pane, pick bar, This week)."""
    app, db = ctx.app, ctx.db
    cn = ctx.counts
    cn["followups_due"] = sum(1 for r in outcomes.list_applications(db) if r["due"])
    b = board_data(ctx)
    qrows = board.queue_rows(db, app.worker)
    return views.board_page(b["rows"], b["d"], csrf=ctx.csrf, worker=ctx.worker, counts=cn, week=board.week_panel(db, b["d"]),
                            progress=board.progress_counts(qrows), ov=b["ov"], needs=ctx.needs,
                            tl=board.timeline(db, new_n=b["ov"].get("new")),
                            max_years=getattr(b["crit"], "max_required_years", 0),
                            name=getattr(app.settings.web, "greeting_name", ""), giveup_attempts=b["giveup"], active=active)


def discover_page(ctx: PageCtx) -> str:
    """The new Discover list: bands, filters, details pane and pick bar (pages_board.discover). No Home parts."""
    b = board_data(ctx, overview=False)
    view = {"picked": "selected"}.get(ctx.query.get("view", ""), ctx.query.get("view", ""))
    return pages_board.discover(b["rows"], b["d"], csrf=ctx.csrf, worker=ctx.worker, counts=ctx.counts,
                                max_years=getattr(b["crit"], "max_required_years", 0), giveup_attempts=b["giveup"],
                                filtered=pages_rejected.default_count(ctx.db, ctx.app.criteria()), view=view if view in pages_board.VIEWS else "all", needs=ctx.needs)


def render(ctx: PageCtx):
    view = ctx.query.get("view", "")
    if view == "filtered":
        return pages_rejected.page(ctx.db, ctx.app.criteria(), ctx.query, csrf=ctx.csrf, counts=ctx.counts)
    if view == "unconfirmed":
        from .. import dashboard
        return views.unconfirmed_page(dashboard.counted_roles(ctx.db, ctx.app.criteria()), csrf=ctx.csrf, counts=ctx.counts,
                                      filtered=pages_rejected.default_count(ctx.db, ctx.app.criteria()))
    return discover_page(ctx)
