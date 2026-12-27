"""Home / (UI reorg, A-IA): the morning glance. Until the Home chunk lands it shows the pre-reorg Board."""

from __future__ import annotations

from . import pages_discover
from .pagectx import PageCtx


def render(ctx: PageCtx):
    return pages_discover.board_page(ctx, "/")
