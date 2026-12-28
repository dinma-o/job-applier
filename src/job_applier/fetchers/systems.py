"""The large-employer job systems with their own fetcher (A117): which AtsType each is, and how to recognise it.

Each module exports ``config_from_url(url)`` (the URL alone names the system and its board) and
``detect_config(html, final_url)`` (a careers page on a company's own domain that runs the system). Both are pure and
never touch the network. ``discovery.detect`` asks ``from_url`` when classifying a link (Add company, validate) and
``boards.detect`` asks both when the repair step reads a careers page, so a company is moved to the system's own JSON
endpoint by the normal repair path instead of being rendered in the browser.
"""

from __future__ import annotations

import importlib
import logging

from ..models import AtsType

log = logging.getLogger(__name__)

# (AtsType, module under job_applier.fetchers). Order matters only when two systems claim one page.
SYSTEMS: tuple[tuple[AtsType, str], ...] = (
    (AtsType.EIGHTFOLD, "eightfold"),
    (AtsType.ORACLE_HCM, "oracle_hcm"),
    (AtsType.PHENOM, "phenom"),
    (AtsType.ULTIPRO, "ultipro"),
    (AtsType.SUCCESSFACTORS, "successfactors"),
    (AtsType.DAYFORCE, "dayforce"),
    (AtsType.COLLAGE, "collage"),
    (AtsType.AMAZON, "amazon"),
)
TYPES: frozenset[AtsType] = frozenset(t for t, _ in SYSTEMS)


def _module(name: str):
    try:
        return importlib.import_module(f"{__package__}.{name}")
    except ImportError:
        return None


def _call(fn_name: str, *args) -> list[tuple[AtsType, dict]]:
    out: list[tuple[AtsType, dict]] = []
    for ats, name in SYSTEMS:
        mod = _module(name)
        fn = getattr(mod, fn_name, None) if mod else None
        if fn is None:
            continue
        try:
            cfg = fn(*args)
        except Exception as e:  # noqa: BLE001 - a detector bug must never stop classification
            log.warning("%s.%s failed: %s", name, fn_name, type(e).__name__)
            continue
        if isinstance(cfg, dict):  # {} is a real config (Amazon needs no keys); None = not this system
            out.append((ats, {str(k): str(v) for k, v in cfg.items()}))
    return out


def from_url(url: str) -> tuple[AtsType, dict] | None:
    """The first system whose own URL pattern matches ``url``, with its config."""
    hits = _call("config_from_url", url)
    return hits[0] if hits else None


def from_page(html_text: str, final_url: str) -> list[tuple[AtsType, dict]]:
    """Every system a careers page shows it runs (URL first, then the page's own markers)."""
    hits = _call("config_from_url", final_url) if final_url else []
    if html_text:
        hits += _call("detect_config", html_text, final_url)
    seen, out = set(), []
    for ats, cfg in hits:
        key = (ats, tuple(sorted(cfg.items())))
        if key not in seen:
            seen.add(key)
            out.append((ats, cfg))
    return out
