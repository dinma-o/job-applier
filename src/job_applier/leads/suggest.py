"""Turn parsed lead rows into company suggestions, and the run that stores them.

Writes only lead_suggestions (through Database accessors). It never touches Companies.csv or the companies table:
the owner taps Add on the suggestions page, which runs the normal add-company flow.
"""

from __future__ import annotations

import logging
import re
from datetime import datetime, timedelta, timezone
from typing import Callable
from urllib.parse import urlsplit

from .. import checks, manual_only
from ..models import Job
from ..pipeline import filter as F
from ..sheets.dedupe import board_key, name_key
from . import parse, sources

log = logging.getLogger(__name__)

META_LAST_FETCH = "leads_last_fetch"
WEEKLY_DAYS = 7
SAMPLE_ROLES = 3

_KNOWN_ATS = ("greenhouse", "lever", "ashby", "workday", "smartrecruiters", "workable")


def _good_url(raw: str) -> str:
    """The apply link when it is a plain public http(s) address (checks.clean_url); '' otherwise."""
    if not (raw or "").lower().startswith(("http://", "https://")):
        return ""
    return checks.clean_url(raw) or ""


def _row_job(row: dict) -> Job:
    return Job(job_id="lead", company_id="lead", source="lead", source_job_id="lead", title=row["role"],
               location=row["location"])


# Common Canadian names and their acronyms: every spelling in a row is one company.
_ALIAS_GROUPS = {
    "rbc": ["rbc", "royal bank of canada", "rbc royal bank", "royal bank"],
    "bmo": ["bmo", "bank of montreal", "bmo financial group", "bmo financial", "bmo harris"],
    "td": ["td", "td bank", "td bank group", "toronto dominion", "toronto-dominion bank", "td securities"],
    "cibc": ["cibc", "canadian imperial bank of commerce", "cibc capital markets"],
    "scotiabank": ["scotiabank", "bank of nova scotia", "the bank of nova scotia", "bns", "scotia bank"],
    "nbc": ["nbc", "national bank", "national bank of canada", "banque nationale", "banque nationale du canada"],
    "desjardins": ["desjardins", "desjardins group", "groupe desjardins", "mouvement desjardins", "desjardins insurance"],
    "manulife": ["manulife", "manulife financial", "manufacturers life", "the manufacturers life insurance company",
                 "manulife investment management"],
}
_ALIAS = {name_key(v): g for g, vs in _ALIAS_GROUPS.items() for v in vs}


def name_variants(name: str) -> set[str]:
    """Canonical name keys for one company name: the whole name, the part inside parentheses, the part before them,
    each side of ' / ' or ' | ', and the acronym group (RBC = Royal Bank of Canada)."""
    raw = name or ""
    parts = {raw}
    parts.update(re.findall(r"\(([^)]*)\)", raw))
    parts.add(re.sub(r"\([^)]*\)", " ", raw))
    for p in list(parts):
        parts.update(re.split(r"\s+[/|]\s+|\s+-\s+", p))
    out: set[str] = set()
    for p in parts:
        k = name_key(p)
        if not k:
            continue
        out.add(_ALIAS.get(k, k))
        first = k.split()[0]
        if first in _ALIAS_GROUPS:  # "BMO Global Asset Management"
            out.add(first)
    return out


def _compact(s: str) -> str:
    return re.sub(r"[^a-z0-9]", "", (s or "").lower())


def board_slug(url: str) -> str:
    """The company-ish token of an ATS apply link (Workday tenant, Greenhouse/Lever/Ashby slug), compacted."""
    k, is_ats = board_key(url)
    if not is_ats:
        return ""
    return _compact(k.split(":", 1)[1].split("/")[0].split(".")[0])


def _domain_label(url: str) -> str:
    host = (urlsplit(url).hostname or "").lower() if url else ""
    labels = host.split(".")
    return labels[-2] if len(labels) >= 2 else ""


def known_keys(db, settings) -> tuple[set[str], set[str]]:
    """(name keys, board keys) of every company already tracked (active or not), removed or manual-only.
    Board keys are full ATS keys plus bare tokens: ATS slugs and tenants from ats_config, the company's own domain
    name (jobs.rbc.com gives 'rbc'), and its name variants, all compacted."""
    names: set[str] = set()
    boards: set[str] = set()
    for c in db.list_companies(active_only=False):
        names |= name_variants(c.name)
        boards |= {_compact(v) for v in name_variants(c.name)}
        for u in (c.careers_url, c.resolved_url):
            if u:
                k, is_ats = board_key(u)
                if is_ats:
                    boards.add(k)
                    boards.add(board_slug(u))
                else:
                    boards.add(_compact(_domain_label(u)))
        for v in (c.ats_config or {}).values():
            v = str(v)
            boards.add(_compact(v.split(".")[0]) if "." in v else _compact(v))
    for rows in (manual_only.load_manual_only(settings.path(settings.paths.manual_only)),
                 manual_only.load_removed(settings.path(settings.paths.removed_companies))):
        for r in rows:
            names |= name_variants(r["company"])
    names.discard("")
    boards.discard("")
    return names, boards


def build_suggestions(rows: list[dict], criteria, *, known_names: set[str], known_boards: set[str],
                      dismissed: set[str], source: str) -> list[dict]:
    """Group the acceptable Canada rows by company. Rows that fail any check are dropped, never fixed up."""
    groups: dict[str, dict] = {}
    for row in rows:
        if row.get("closed") or not row.get("role") or not row.get("location"):
            continue
        key = name_key(row["company"])
        if not key or key in dismissed or (name_variants(row["company"]) | {key}) & known_names:
            continue
        url = _good_url(row.get("apply_url", ""))
        if not url:
            continue
        bkey, is_ats = board_key(url)
        if is_ats and (bkey in known_boards or board_slug(url) in known_boards):
            continue
        job = _row_job(row)
        if F.location_status(job, criteria) != "ok" or not F._title_gate(job.title, criteria) \
                or F.title_block(job, criteria):
            continue
        g = groups.setdefault(key, {"name_key": key, "name": row["company"], "roles": [], "url": url,
                                    "ats": bkey.split(":", 1)[0] if is_ats and bkey.split(":", 1)[0] in _KNOWN_ATS else ""})
        g["roles"].append({"role": row["role"], "location": row["location"]})
    out = []
    for g in groups.values():
        n = len(g["roles"])
        first = g["roles"][0]
        g["reason"] = (f"{n} Canada role{'s' if n != 1 else ''}, e.g. '{first['role']}, {first['location']}'")[:300]
        g["role_count"] = n
        g["sample"] = g["roles"][:SAMPLE_ROLES]
        g["source"] = source
        out.append(g)
    return out


def fetch_leads(db, settings, criteria, *, fetch: Callable[[str], str] | None = None, now: datetime | None = None) -> dict:
    """Read every configured source once (the only network step), then replace the open suggestions.
    Does nothing, and makes no request, unless ``[leads] enabled = true``. If no source gave a single usable row the
    old suggestions are kept. Returns counts for display."""
    res = {"enabled": bool(settings.leads.enabled), "sources": 0, "read": 0, "rows": 0, "suggested": 0}
    if not settings.leads.enabled:
        return res
    names, boards = known_keys(db, settings)
    dismissed = db.dismissed_leads()
    merged: dict[str, dict] = {}
    for url in list(settings.leads.sources)[:10]:
        res["sources"] += 1
        text = sources.fetch_source(url, fetch=fetch)
        if text is None:
            continue
        res["read"] += 1
        rows = parse.parse_leads(text)
        res["rows"] += len(rows)
        if not rows:
            log.warning("leads: a source gave no rows (format changed?)")
            continue
        for s in build_suggestions(rows, criteria, known_names=names, known_boards=boards, dismissed=dismissed,
                                   source=sources.source_label(url)):
            if s["name_key"] in merged:
                merged[s["name_key"]]["role_count"] += s["role_count"]
            else:
                merged[s["name_key"]] = s
    if res["rows"]:
        db.clear_lead_suggestions()
        for s in merged.values():
            db.upsert_lead_suggestion(s["name_key"], s["name"], reason=s["reason"], ats=s["ats"], apply_url=s["url"],
                                      source=s["source"], role_count=s["role_count"], sample=s["sample"])
        res["suggested"] = len(merged)
    if res["read"] > 0:  # when every source failed, do not pretend a fetch happened
        db.set_meta(META_LAST_FETCH, (now or datetime.now(timezone.utc)).replace(microsecond=0).isoformat())
    return res


def weekly_due(db, settings, now: datetime | None = None) -> bool:
    if not (settings.leads.enabled and settings.leads.weekly and settings.leads.sources):
        return False
    now = now or datetime.now(timezone.utc)
    try:
        last = datetime.fromisoformat(db.get_meta(META_LAST_FETCH))
        if last.tzinfo is None:
            last = last.replace(tzinfo=timezone.utc)
        return now - last >= timedelta(days=WEEKLY_DAYS)
    except ValueError:
        return True


def weekly_run(db, settings, criteria_loader, *, fetch=None, now: datetime | None = None) -> str:
    """The daily command's hook. Never raises: returns a one-line note ('' when nothing was due)."""
    try:
        if not weekly_due(db, settings, now):
            return ""
        r = fetch_leads(db, settings, criteria_loader(), fetch=fetch, now=now)
        return f"Lead lists: read {r['read']} of {r['sources']} sources, {r['suggested']} suggestions."
    except Exception as e:  # noqa: BLE001 - must never break the daily check
        log.warning("leads: weekly run skipped (%s)", type(e).__name__)
        return ""
