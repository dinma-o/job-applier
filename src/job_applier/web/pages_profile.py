"""Profile /profile (UI reorg, A-IA): the facts that fill forms, read-only. Filled by the Profile chunk."""

from __future__ import annotations

from . import views
from .pagectx import PageCtx


def render(ctx: PageCtx):
    body = '<h1 class="ph">Profile</h1><p class="mut">Your profile will show here, read-only.</p>'
    return views.layout("Profile", body, csrf=ctx.csrf, active="/profile", counts=ctx.counts, page="profile")
