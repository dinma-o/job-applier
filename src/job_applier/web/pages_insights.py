"""Insights /insights (UI reorg, A-IA): what to do differently this week. Filled by the Insights chunk."""

from __future__ import annotations

from . import views
from .pagectx import PageCtx


def render(ctx: PageCtx):
    body = '<h1 class="ph">Insights</h1><p class="mut">Skills, activity and outcomes will show here.</p>'
    return views.layout("Insights", body, csrf=ctx.csrf, active="/insights", counts=ctx.counts, page="insights")
