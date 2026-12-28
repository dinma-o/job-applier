"""Maps an ``AtsType`` to its (stateless) fetcher instance."""

from __future__ import annotations

from ..models import AtsType
from .ashby import AshbyFetcher
from .base import Fetcher
from .browser import BrowserFallbackFetcher
from .greenhouse import GreenhouseFetcher
from .lever import LeverFetcher
from .smartrecruiters import SmartRecruitersFetcher
from .workable import WorkableFetcher
from .workday import WorkdayFetcher

_FETCHERS: dict[AtsType, Fetcher] = {
    AtsType.GREENHOUSE: GreenhouseFetcher(),
    AtsType.LEVER: LeverFetcher(),
    AtsType.ASHBY: AshbyFetcher(),
    AtsType.WORKDAY: WorkdayFetcher(),
    # Everything without a public API: JSON-LD first, then a rendered page in headless Chromium. UNKNOWN
    # companies with a live careers link get the same treatment (a dead link is reported, not retried).
    **{t: BrowserFallbackFetcher(ats_type=t) for t in (
        AtsType.NONE, AtsType.OTHER_ATS, AtsType.UNKNOWN)},
    AtsType.SMARTRECRUITERS: SmartRecruitersFetcher(),  # public JSON APIs: no browser needed
    AtsType.WORKABLE: WorkableFetcher(),
}



def _system_fetchers() -> dict[AtsType, Fetcher]:
    """The large-employer systems' own fetchers (A117), one class per module in ``systems.SYSTEMS``."""
    import importlib

    from .systems import SYSTEMS

    out: dict[AtsType, Fetcher] = {}
    for ats, name in SYSTEMS:
        mod = importlib.import_module(f"{__package__}.{name}")
        cls = next(v for v in vars(mod).values()
                   if isinstance(v, type) and getattr(v, "ats_type", None) == ats and hasattr(v, "fetch"))
        out[ats] = cls()
    return out


_FETCHERS.update(_system_fetchers())

SUPPORTED: frozenset[AtsType] = frozenset(_FETCHERS)


def get_fetcher(ats_type: AtsType) -> Fetcher | None:
    return _FETCHERS.get(ats_type)
