"""Needs you /needs (unchanged URL and wording; UI reorg groups it). Filled by the Needs-you chunk."""

from __future__ import annotations

from . import views
from .pagectx import PageCtx


def render(ctx: PageCtx):
    return views.needs_page(ctx.needs, csrf=ctx.csrf, counts=ctx.counts)
