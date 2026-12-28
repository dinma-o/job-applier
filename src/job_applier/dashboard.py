"""Local daily dashboard: one self-contained HTML page (no network, no external resources; one small inline
script filters and sorts the counted-roles table).

Replaces the emailed digest as the 'morning coffee' view. Every value from the
database or a posting is untrusted: it is escaped with ``html.escape`` and links
are limited to http(s) (and file links to paths under the project). The page
never contains secrets, profile contents or full job descriptions.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
from datetime import datetime, timedelta, timezone
from html import escape
from pathlib import Path
from urllib.parse import parse_qsl, quote, urlencode, urlparse

from .db import SUSPECT_ZERO, Database
from .digest import _score_of
from .models import Criteria, Stage, Tier
from .netcheck import SKIPPED_NOTE, is_outage_error, read_run_status
from .pipeline.filter import (LEVEL_PENDING_PREFIX, TECH_PENDING_PREFIX, display_location, location_status, maybe_reason,
                              required_years, rule_block_cached, criteria_fingerprint, stretch_flags)
from .pipeline.rank import rank_roles
from .textutil import clean_title
from .tracker import due_followups

MATCH_CAP = 25
FAILED_CAP = 10
WORTH_CAP = 5
STALE_HOURS = 36
DEADLINE_DAYS = 7
AGGREGATORS = ("indeed.com", "linkedin.com", "glassdoor.com", "glassdoor.ca", "ziprecruiter.com", "simplyhired.com",
               "monster.com", "monster.ca", "workopolis.com", "jooble.org", "talent.com", "adzuna.com", "adzuna.ca",
               "careerbuilder.com", "jobbank.gc.ca", "jobboom.com", "neuvoo.com", "lensa.com", "builtin.com")
BATCH_GAP = timedelta(hours=3)  # fetch runs further apart than this belong to different daily runs

REASON_TEXT = {
    "login": "sign in or create an account",
    "captcha": "CAPTCHA",
    "needs_input": "a required answer",
    "form_errors": "form error",
    "stuck": "stuck",
    "no_form": "could not find the application form",
    "no_url": "no application link",
    "prepare_failed": "could not prepare the application",
    "browser_error": "browser error",
}


# ------------------------------------------------------------------ pure helpers


def notification_summary(new_matches: int, need_you: int, fetch_problems: int) -> str:
    """One line for the macOS notification, e.g. '5 new matches, 3 need you, 2 fetch problems'."""
    parts = []
    if new_matches:
        parts.append(f"{new_matches} new match{'es' if new_matches != 1 else ''}")
    if need_you:
        parts.append(f"{need_you} need{'s' if need_you == 1 else ''} you")
    if fetch_problems:
        parts.append(f"{fetch_problems} fetch problem{'s' if fetch_problems != 1 else ''}")
    return ", ".join(parts) if parts else "Nothing new today"


def safe_url(url: str) -> str:
    """Return the URL only if it is plain http(s); otherwise ''."""
    url = (url or "").strip()
    try:
        p = urlparse(url)
    except ValueError:
        return ""
    if p.scheme in ("http", "https") and p.netloc and not any(c in url for c in " \t\r\n<>\"'"):
        return url
    return ""


def _link(url: str, text: str) -> str:
    u = safe_url(url)
    if not u:
        return escape(text)
    return f'<a href="{escape(u, quote=True)}" rel="noopener noreferrer">{escape(text)}</a>'


def _file_link(path: str, root: Path | None, text: str) -> str:
    if not path or root is None:
        return ""
    try:
        p = Path(path)
        p = (p if p.is_absolute() else root / p).resolve()
        if not p.is_relative_to(root.resolve()):
            return ""
        return f'<a href="{escape(p.as_uri(), quote=True)}">{escape(text)}</a>'
    except (OSError, ValueError):
        return ""


def _ref(job_id: str) -> str:
    return hashlib.sha1(job_id.encode()).hexdigest()[:8]  # same as cli.job_ref


def _parse(ts: str) -> datetime | None:
    try:
        d = datetime.fromisoformat(ts)
    except (ValueError, TypeError):
        return None
    return d if d.tzinfo else d.replace(tzinfo=timezone.utc)


def _hhmm(d: datetime | None) -> str:
    return d.astimezone().strftime("%H:%M") if d else ""


# ------------------------------------------------------------------------- data


def _last_batch(db: Database, excluded: set[str] | frozenset[str] = frozenset()) -> tuple[list, datetime | None, datetime | None]:
    """Fetch runs of the latest daily run: (rows, start, finish). Runs that failed on a network outage, and runs of
    companies that are switched off or manual-only, are not part of the picture."""
    rows = db.conn.execute(
        "SELECT company_id, started_at, finished_at, ok, job_count, error FROM fetch_runs ORDER BY id DESC LIMIT 5000"
    ).fetchall()
    running = db.conn.execute("SELECT MIN(started_at) FROM fetch_run_summaries WHERE state = 'running'").fetchone()[0]
    running_at = _parse(running) if running else None  # a check in progress is not "the last run" yet
    batch, prev = [], None
    for r in rows:
        if running_at is not None and (_parse(r["started_at"]) or running_at) >= running_at:
            continue
        if r["company_id"] in excluded or (not r["ok"] and is_outage_error(r["error"])):
            continue
        s = _parse(r["started_at"])
        if s is None:
            continue
        if prev is not None and prev - s > BATCH_GAP:
            break
        batch.append(r)
        prev = s
    if not batch:
        return [], None, None
    starts = [_parse(r["started_at"]) for r in batch]
    ends = [_parse(r["finished_at"]) or _parse(r["started_at"]) for r in batch]
    return batch, min(starts), max(ends)


_WORD_SWAPS = ((re.compile(r"\bclosed\b", re.I), "removed"), (re.compile(r"\bfilled\b", re.I), "completed"),
               (re.compile(r"\bexpired\b", re.I), "lapsed"), (re.compile(r"\bclosing\b", re.I), "removing"))


def _plain(text: str) -> str:
    """Free text from a log or an error message: the page never talks about roles that are gone."""
    for rx, repl in _WORD_SWAPS:
        text = rx.sub(repl, text)
    return text


def _norm_url(url: str) -> str:
    u = safe_url(url)
    if not u:
        return ""
    p = urlparse(u)
    return f"{p.scheme.lower()}://{(p.hostname or '').lower()}{p.path.rstrip('/')}" + (f"?{p.query}" if p.query else "")


def _is_aggregator(url: str) -> bool:
    host = (urlparse(url).hostname or "").lower()
    return any(host == a or host.endswith("." + a) for a in AGGREGATORS)


def _posted_text(posted_at: str) -> str:
    m = re.match(r"\s*(\d{4}-\d{2}-\d{2})", posted_at or "")
    return m.group(1) if m else "date: n/a"


def _tier_rank(tier: Tier | None) -> int:
    return {Tier.FIT: 0, Tier.STRETCH: 1}.get(tier, 2) if tier else 3


def _job_link(job, company, shared: dict[str, int]) -> tuple[str, str]:
    """(url, kind) with kind 'direct' (the posting itself), 'general' (the company's careers page) or 'none'.
    Aggregator links and one URL shared by several postings (a list page) never count as a direct posting link."""
    careers = {_norm_url(company.careers_url), _norm_url(company.resolved_url)} - {""} if company else set()
    for cand in (job.url, job.apply_url):
        u = safe_url(cand)
        if not u or _is_aggregator(u):
            continue
        n = _norm_url(u)
        if n in careers or shared.get(n, 0) > 1:
            continue
        return u, "direct"
    if company:
        for cand in (company.resolved_url, company.careers_url):
            if (u := safe_url(cand)) and not _is_aggregator(u):
                return u, "general"
    return "", "none"


_TRACKING = re.compile(r"^(utm_.*|source|src|ref|referrer|referral|gh_src|lever-source|lever-origin|fbclid|gclid|"
                       r"mc_.*|trk|tracking.*|campaign|medium|origin|from|sid|cid)$", re.I)


def _dedupe_url(url: str) -> str:
    """A posting URL for duplicate detection: lower case, no fragment, no trailing slash, no tracking parameters
    (id-like parameters such as gh_jid stay: they are what tells two postings apart)."""
    u = safe_url(url)
    if not u:
        return ""
    p = urlparse(u)
    q = [(k.lower(), v) for k, v in parse_qsl(p.query, keep_blank_values=False) if not _TRACKING.match(k)]
    q.sort()
    return (f"{(p.hostname or '').lower()}{p.path.rstrip('/').lower()}" + (f"?{urlencode(q)}" if q else "")).lower()


def _loc_key(location: str) -> str:
    return " ".join((location or "").lower().split())


def _group_key(company) -> str:
    """Companies on one employer board (same ATS tenant) form one group for the title+location rule."""
    if company is None:
        return ""
    cfg = company.ats_config if isinstance(company.ats_config, dict) else {}
    host, tenant = cfg.get("host", ""), cfg.get("tenant", "") or cfg.get("slug", "")
    if host and tenant:
        return f"{host.lower()}|{str(tenant).lower()}"
    return company.company_id


def _hosts_url(company, url: str) -> bool:
    """True when the company's own board is where this posting URL lives (same host, and its site segment)."""
    if company is None or not url:
        return False
    host = (urlparse(url).hostname or "").lower()
    path = urlparse(url).path.lower()
    cfg = company.ats_config if isinstance(company.ats_config, dict) else {}
    for board in (company.resolved_url, company.careers_url):
        b = urlparse(board or "")
        if (b.hostname or "").lower() == host:
            segs = [x for x in b.path.lower().split("/") if x and not re.fullmatch(r"[a-z]{2}-[a-z]{2}", x)]
            if all(x in path for x in segs[:1]):
                return True
    site = str(cfg.get("site", "")).lower()
    return bool(site and cfg.get("host", "").lower() == host and f"/{site}/" in path + "/")


def _collapse_duplicates(roles: list[dict], companies: dict) -> list[dict]:
    """One row per posting. Roles are duplicates when they share a posting URL (only when that URL carries a
    single title: a list page shared by many postings never merges anything), or when they sit on the same
    employer board with the same title and the same non-empty location. The kept role prefers the company whose
    board hosts the URL, then the earliest first_seen; it gets ``also`` (other company names) and ``dupes``."""
    n = len(roles)
    parent = list(range(n))

    def find(i: int) -> int:
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    def union(i: int, j: int) -> None:
        parent[find(i)] = find(j)

    by_url: dict[str, list[int]] = {}
    for i, r in enumerate(roles):
        job = r["state"].job
        for cand in (job.url, job.apply_url):
            k = _dedupe_url(cand)
            if k and not _is_aggregator(safe_url(cand)):
                by_url.setdefault(k, []).append(i)
    for idxs in by_url.values():
        titles = {roles[i]["title"].lower() for i in idxs}
        if len(idxs) > 1 and len(titles) == 1:
            for i in idxs[1:]:
                union(idxs[0], i)
    by_tl: dict[tuple, list[int]] = {}
    for i, r in enumerate(roles):
        loc = _loc_key(r["location"])
        if loc:
            by_tl.setdefault((_group_key(companies.get(r["company_id"])), r["title"].lower(), loc), []).append(i)
    for idxs in by_tl.values():
        for i in idxs[1:]:
            union(idxs[0], i)
    groups: dict[int, list[int]] = {}
    for i in range(n):
        groups.setdefault(find(i), []).append(i)
    kept = []
    for idxs in groups.values():
        def pref(i: int):
            r = roles[i]
            job = r["state"].job
            co = companies.get(r["company_id"])
            hosted = any(_hosts_url(co, safe_url(u)) for u in (job.url, job.apply_url) if u)
            return (not (co is not None and co.active and hosted), r["state"].first_seen or "~", r["company"].lower(), job.job_id)
        idxs.sort(key=pref)
        best = roles[idxs[0]]
        others = [roles[i] for i in idxs[1:]]
        best["also"] = sorted({o["company"] for o in others if o["company_id"] != best["company_id"]}, key=str.lower)
        best["dupes"] = len(others)
        kept.append(best)
    kept.sort(key=lambda r: roles.index(r))
    return kept


def _company_names(db: Database):
    names: dict[str, str] = {}

    def cname(cid: str) -> str:
        if cid not in names:
            c = db.get_company(cid)
            names[cid] = c.name if c else cid
        return names[cid]

    return cname


def _last_summary(db: Database) -> dict | None:
    """The newest fetch summary of a full or scheduled run (a one-company repair fetch never replaces it)."""
    best = None
    for sc in ("all", "scheduled"):  # only runs that ended: one still running (or one that died) has no results to show
        r = _finished_summary(db, sc)
        if r and (best is None or r["id"] > best["id"]):
            best = r
    return best


def _finished_summary(db: Database, scope: str) -> dict | None:
    r = db.conn.execute("SELECT * FROM fetch_run_summaries WHERE scope = ? AND state IN ('done','stopped') "
                        "ORDER BY id DESC LIMIT 1", (scope,)).fetchone()
    if r is None:
        return None
    d = dict(r)
    try:
        d["detail"] = json.loads(d.pop("detail_json") or "{}")
    except ValueError:
        d["detail"] = {}
    return d


def _interrupted(db: Database, sm: dict | None) -> bool:
    """True when the newest full run died before it finished (state 'abandoned') and nothing finished since."""
    r = db.conn.execute("SELECT id, state FROM fetch_run_summaries WHERE scope IN ('all','scheduled') "
                        "AND state IN ('done','stopped','abandoned') ORDER BY id DESC LIMIT 1").fetchone()
    return bool(r and r["state"] == "abandoned" and (sm is None or r["id"] > sm["id"]))


def _run_note(db: Database, start: datetime | None) -> str:
    """'Last run skipped: no internet connection' when the latest daily run was skipped or stopped by an outage and no
    later fetch has finished."""
    raw = str(getattr(db, "path", ""))
    if not raw or raw == ":memory:":
        return ""
    st = read_run_status(Path(raw).parent)
    if st.get("state") not in ("skipped", "aborted"):
        return ""
    at = _parse(str(st.get("at", "")))
    if at is not None and start is not None and start > at:
        return ""  # a real fetch has started since
    return str(st.get("note") or SKIPPED_NOTE)


def _counted_roles(db: Database, criteria: Criteria, cname, now: datetime, start: datetime | None, *,
                   scorer=None, rank_weights: dict | None = None) -> dict:
    """Every open job in passed_filter / scored / shortlisted whose location is confirmed and whose years rule ran
    (it has a description). Plus the provisional jobs and the ones that cannot be counted yet."""
    states = db.list_jobs(stages=[Stage.PASSED_FILTER, Stage.SCORED, Stage.SHORTLISTED])  # open jobs only
    companies = {}
    for cid in {st.job.company_id for st in states}:
        companies[cid] = db.get_company(cid)
    # a job added by link (source manual_link) belongs to the owner's own list: it stays whatever its company or the rules say
    states = [st for st in states if st.job.source == "manual_link" or companies[st.job.company_id] is None
              or companies[st.job.company_id].active]
    titles_at: dict[str, dict[str, set]] = {}  # company -> url -> distinct cleaned titles (a list page has many)
    for st in states:
        n = _norm_url(st.job.url)
        if n:
            titles_at.setdefault(st.job.company_id, {}).setdefault(n, set()).add(clean_title(st.job.title).lower())
    shared = {cid: {u: len(t) for u, t in per.items()} for cid, per in titles_at.items()}
    roles, lacking, unconfirmed = [], 0, []
    today = now.astimezone(timezone.utc).date()
    rescued = db.rescued_ids()  # rescued from a title rejection: judged on the non-title rules only
    hidden = db.hidden_ids()

    criteria_key = criteria_fingerprint(criteria)

    def blocked(job) -> str:
        return rule_block_cached(job, criteria, rescued=job.job_id in rescued, criteria_key=criteria_key)

    def role_row(st, maybe: str) -> dict:
        job = st.job
        company = companies[job.company_id]
        url, kind = _job_link(job, company, shared.get(job.company_id, {}))
        req = required_years(job.title + "\n" + job.description_text)
        closes = ""
        if (c := re.match(r"\s*(\d{4}-\d{2}-\d{2})", job.closes_at or "")):
            closes = c.group(1)
        first = _parse(st.first_seen)
        return {
            "job_id": job.job_id, "company": cname(job.company_id), "company_id": job.company_id, "title": clean_title(job.title),
            "url": url, "link": kind, "location": display_location(job), "posted": _posted_text(job.posted_at),
            "years": req.display, "years_n": req.effective, "tier": st.tier.value if st.tier else "",
            "pct": st.match_pct if st.tier else None, "rank": _tier_rank(st.tier),
            "flags": stretch_flags(job), "closes": closes, "maybe": maybe,
            "new": bool(start and first and first >= start), "state": st,
            "rescued": job.job_id in rescued,
        }

    for st in states:
        job = st.job
        manual = job.source == "manual_link"
        status = "ok" if manual else location_status(job, criteria)
        if status == "provisional":
            unconfirmed.append(st)
            continue
        if status != "ok":
            continue
        if not job.description_text.strip() and not manual:
            lacking += 1  # the years rule never ran: not counted until the description loads
            continue
        if not manual and blocked(job):
            continue  # render-time guard: a stale stored stage never shows a job the title/years rule excludes
        roles.append(role_row(st, ""))
    roles = _collapse_duplicates(roles, companies)
    hidden_roles = [r for r in roles if r["job_id"] in hidden]  # the owner's Hide: out of the list and the counts
    priorities = {cid: (co.priority if co else "") for cid, co in companies.items()}
    roles = rank_roles(roles, hidden=hidden, now=now, scorer=scorer, priorities=priorities, weights=rank_weights)
    for r in roles:  # the owner marked this company (P1/P2 or A/B): the Board says "Marked company"
        r["marked"] = (priorities.get(r.get("company_id", ""), "") or "").strip().upper() in ("P1", "P2", "A", "B")
    # Scored tier first (when scoring is on), then the free rank score, then the rank module's own tie-break order.
    roles.sort(key=lambda r: (r["rank"], -(r["pct"] or 0)))
    provisional = db.list_jobs(stages=[Stage.PROVISIONAL])  # open jobs only
    for st in provisional:
        if st.filter_reason.startswith((TECH_PENDING_PREFIX, LEVEL_PENDING_PREFIX)):
            continue  # waiting for a description, not for a location: listed under Maybe, not under Location unconfirmed
        unconfirmed.append(st)
    # "Maybe": every provisional role (location not confirmed / waiting for the description) stays visible, never
    # counted. Passed-filter roles whose location is still a placeholder belong here too.
    maybe_states = [(st, maybe_reason(st.filter_reason) or "Location not confirmed yet") for st in provisional]
    maybe_states += [(st, "Location not confirmed yet") for st in unconfirmed if st.stage != Stage.PROVISIONAL]
    maybe, maybe_seen = [], set()
    for st, why in maybe_states:
        co = companies.get(st.job.company_id) or db.get_company(st.job.company_id)
        companies.setdefault(st.job.company_id, co)
        if st.job.job_id in maybe_seen or (co is not None and not co.active) or blocked(st.job):
            continue
        maybe_seen.add(st.job.job_id)
        maybe.append(role_row(st, why))
    maybe = _collapse_duplicates(maybe, companies)
    hidden_roles += [r for r in maybe if r["job_id"] in hidden]
    maybe = [r for r in maybe if r["job_id"] not in hidden]
    maybe.sort(key=lambda r: (r["company"].lower(), r["title"].lower()))
    seen: set[str] = set()
    pending = []
    for st in unconfirmed:
        if st.job.job_id in seen or st.job.job_id in hidden:
            continue
        seen.add(st.job.job_id)
        co = db.get_company(st.job.company_id)
        if co is not None and not co.active:
            continue
        pending.append({"company": cname(st.job.company_id), "title": clean_title(st.job.title),
                        "location": display_location(st.job).strip() or "location n/a", "url": st.job.url or st.job.apply_url})
    pending.sort(key=lambda r: (r["company"].lower(), r["title"].lower()))
    deadlines = []
    for r in roles:
        if r["closes"]:
            try:
                dd = datetime.strptime(r["closes"], "%Y-%m-%d").date()
            except ValueError:
                continue
            if today <= dd <= today + timedelta(days=DEADLINE_DAYS):
                deadlines.append(r)
    deadlines.sort(key=lambda r: (r["closes"], r["company"].lower()))
    link_counts = {k: sum(1 for r in roles if r["link"] == k) for k in ("direct", "general", "none")}
    hidden_roles.sort(key=lambda r: (r["company"].lower(), r["title"].lower()))
    return {"roles": roles, "hidden": hidden_roles, "maybe": maybe, "lacking": lacking, "unconfirmed": pending, "deadlines": deadlines,
            "link_counts": link_counts, "no_link_roles": [f'{r["company"]}: {r["title"]}' for r in roles if r["link"] == "none"]}


def counted_roles(db: Database, criteria: Criteria | None = None, *, now: datetime | None = None, scorer=None,
                  rank_weights: dict | None = None) -> dict:
    """Read-only: the dashboard's 'All counted live roles' data (keys roles, lacking, unconfirmed, ...), so the
    web board lists exactly the same jobs. Same rules as ``collect``."""
    now = now or datetime.now(timezone.utc)
    inactive = {r["company_id"] for r in db.conn.execute("SELECT company_id FROM companies WHERE active = 0")}
    _batch, start, _finish = _last_batch(db, inactive)
    return _counted_roles(db, criteria or Criteria(), _company_names(db), now, start, scorer=scorer,
                          rank_weights=rank_weights)


def collect(db: Database, *, now: datetime | None = None, root: Path | None = None,
            criteria: Criteria | None = None, manual_ids: set[str] | frozenset[str] = frozenset(),
            manual_rows: list[dict] | None = None) -> dict:
    now = now or datetime.now(timezone.utc)
    criteria = criteria or Criteria()
    cname = _company_names(db)
    inactive = {r["company_id"] for r in db.conn.execute("SELECT company_id FROM companies WHERE active = 0")}
    excluded = set(manual_ids) | inactive  # never counted as failed or as 'no working careers link'

    batch, start, finish = _last_batch(db, excluded)
    d: dict = {"now": now, "root": root, "last_run": finish, "run_start": start,
               "manual_only_n": len(manual_rows) if manual_rows is not None else 0}
    d["run_note"] = _run_note(db, start)
    d["company_check"] = _company_check(root)
    d.update({f"counted_{k}": v for k, v in _counted_roles(db, criteria, cname, now, start).items()})
    counted_ids = {r["job_id"] for r in d["counted_roles"]}
    d["counted"] = len(d["counted_roles"])
    d["new_counted"] = sum(1 for r in d["counted_roles"] if r["new"])

    # new matches (scored FIT / STRETCH among the counted roles)
    matches = []
    if start is not None:
        for r in d["counted_roles"]:
            s = r["state"]
            if r["tier"] not in ("fit", "stretch") or not r["new"] or s.stage not in (Stage.SCORED, Stage.SHORTLISTED):
                continue
            score = _score_of(s)
            gaps = [x.requirement for x in score.assessment.requirements if x.status.value == "gap"][:2] if score else []
            matches.append({"tier": r["tier"], "pct": r["pct"] or 0.0, "company": r["company"],
                            "title": r["title"], "location": r["location"],
                            "url": r["url"] or s.job.url or s.job.apply_url, "gaps": gaps})
    matches.sort(key=lambda m: (0 if m["tier"] == "fit" else 1, -m["pct"]))
    d["matches"] = matches

    # apply queue: rows for skipped, filtered-out or gone postings are not shown
    queue = {"needs_human": [], "ready_to_review": [], "held": [], "failed": []}
    counts: dict[str, int] = {}
    submitted_week = 0
    for q in db.list_queue():
        if q["status"] == "skipped":
            continue
        st = db.get_job(q["job_id"])
        if q["status"] != "submitted" and (st is None or not st.is_open or st.stage == Stage.FILTERED_OUT
                                          or q["reason"] == "closed"):
            continue
        counts[q["status"]] = counts.get(q["status"], 0) + 1
        if q["status"] == "submitted":
            u = _parse(q["updated_at"])
            if u and now - u <= timedelta(days=7):
                submitted_week += 1
        if q["status"] in queue:
            queue[q["status"]].append({
                "company": cname(st.job.company_id),
                "title": st.job.title,
                "ref": _ref(q["job_id"]), "reason": q["reason"],
                "url": st.job.url or st.job.apply_url,
                "packet": st.packet_path,
            })
    d["queue"], d["queue_counts"], d["submitted_week"] = queue, counts, submitted_week
    d["need_you"] = len(queue["needs_human"]) + len(queue["ready_to_review"]) + len(queue["held"])

    # applications and reminders
    apps = db.list_applications()
    by_status: dict[str, int] = {}
    awaiting = 0
    cutoff = (now - timedelta(days=7)).date().isoformat()
    for a in apps:
        by_status[a.status.value] = by_status.get(a.status.value, 0) + 1
        if a.status.value == "applied" and a.date_applied and a.date_applied <= cutoff:
            awaiting += 1
    d["app_counts"], d["awaiting"] = by_status, awaiting
    d["reminders"] = [{"company": a.company, "role": a.role, "action": a.next_action or "Follow up",
                       "date": a.next_action_date} for a in due_followups(db, now.date().isoformat())]
    d["events"], d["mail"] = _mail_events(db)

    # coverage
    latest: dict[str, object] = {}  # batch is newest first: the first row per company is its latest run
    for r in batch:
        latest.setdefault(r["company_id"], r)
    failed = [(cname(c), _plain(r["error"] or "no reason recorded")) for c, r in latest.items() if not r["ok"]]
    failed.sort()
    d["fetch_ok"] = sum(1 for r in latest.values() if r["ok"])
    d["fetch_failed"] = failed
    d["fetch_failed_names"] = [n for n, _ in failed]
    d["fetch_problems"] = len(failed)
    d["canary"] = sorted({cname(c) for c, r in latest.items() if (r["error"] or "").startswith(SUSPECT_ZERO)})
    d["rate_limited"] = sum(1 for r in latest.values() if not r["ok"] and "rate limited" in (r["error"] or "").lower())
    d["summary"] = None
    sm = _last_summary(db)
    d["interrupted"] = _interrupted(db, sm)
    if sm:
        det = sm["detail"]
        # failures caused by the network being down (older runs recorded them as failures) are not company failures
        outage_ids = [c for c, e in det.get("failed", []) if is_outage_error(str(e))]
        out_info = det.get("outage") or {}
        d["summary"] = {
            "active": sm["active"], "attempted": max(0, sm["attempted"] - len(outage_ids)), "ok": sm["ok"],
            "empty": sm["empty"],
            "outage": len(outage_ids) + int(out_info.get("failed", 0)) + int(out_info.get("not_attempted", 0)),
            "failed": [(cname(c), _plain(str(e))) for c, e in det.get("failed", [])
                       if c not in excluded and not is_outage_error(str(e))],
            "no_source": [(cname(c), _plain(str(w))) for c, w in det.get("no_source", []) if c not in excluded],
            "deferred": [cname(c) for c in det.get("deferred", []) if c not in excluded],
            "not_due": [(cname(c), _plain(str(w))) for c, w in det.get("not_due", []) if c not in excluded],
            "partial": [cname(c) for c in det.get("partial", []) if c not in excluded],
            "canary": [_plain(str(w)) for w in det.get("canary", [])],
            "unverified": det.get("unverified", 0), "scope": sm["scope"], "finished": sm["finished_at"],
        }
    d["no_link_companies"] = sorted(r["name"] for r in db.conn.execute(
        "SELECT name, company_id FROM companies WHERE active = 1 AND (link_status = 'stale' OR (careers_url = '' AND resolved_url = ''))")
        if r["company_id"] not in excluded)
    d["no_link"] = len(d["no_link_companies"])
    d["no_description"] = db.conn.execute(
        "SELECT COUNT(*) FROM jobs WHERE is_open = 1 AND description_text = '' "
        "AND stage IN ('new', 'passed_filter', 'provisional', 'scored', 'shortlisted')").fetchone()[0]

    # worth a look: best-scoring counted roles nobody has queued or applied to yet
    queued = {q["job_id"] for q in db.list_queue()}
    applied = {a.job_id for a in apps}
    worth = []
    for r in d["counted_roles"]:  # best match first
        s = r["state"]
        if r["tier"] not in ("fit", "stretch") or s.stage not in (Stage.SCORED, Stage.SHORTLISTED) \
                or r["job_id"] in queued | applied:
            continue
        worth.append({"tier": r["tier"], "pct": r["pct"] or 0.0, "company": r["company"], "title": r["title"],
                      "location": r["location"], "url": r["url"] or s.job.url or s.job.apply_url})
        if len(worth) == WORTH_CAP:
            break
    d["worth"] = worth
    d["stale"] = finish is None or now - finish > timedelta(hours=STALE_HOURS)
    try:  # job boards repaired in the last 24 hours, and how many companies still look broken (names and counts only)
        from .boards.repair import report_sections

        d["boards"] = report_sections(db, (now - timedelta(hours=24)).replace(microsecond=0).isoformat())
    except Exception:  # noqa: BLE001 - never break the dashboard
        d["boards"] = []
    for r in d["counted_roles"]:
        r.pop("state", None)
    return d


# ------------------------------------------------------------------------ render

CSS = """
:root{color-scheme:light dark;--bg:#faf8f5;--fg:#2b2622;--mut:#665e56;--card:#fff;--line:#e2dcd3;--acc:#1f5f8b;--bad:#a4281b;--fit:#1d6b3a;--str:#8a5a00}
@media (prefers-color-scheme:dark){:root{--bg:#1b1917;--fg:#ece7e1;--mut:#b2a99f;--card:#262321;--line:#3a3532;--acc:#7cb7e6;--bad:#ff8a7a;--fit:#7fd6a0;--str:#f0c36a}}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--fg);font:16px/1.5 -apple-system,BlinkMacSystemFont,"Segoe UI",Helvetica,Arial,sans-serif}
main{max-width:76rem;margin:0 auto;padding:1.5rem 1rem 3rem}
h1{font-size:1.6rem;margin:0 0 .25rem}h2{font-size:1.15rem;margin:0 0 .6rem}
.lede{color:var(--mut);margin:0 0 1.5rem;font-size:1.05rem}
section{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:1rem 1.1rem;margin:0 0 1rem}
ul{list-style:none;margin:0;padding:0}li{padding:.5rem 0;border-top:1px solid var(--line)}li:first-child{border-top:0}
a{color:var(--acc)}code{background:var(--bg);border:1px solid var(--line);border-radius:4px;padding:.05rem .35rem;font-size:.9em}
.mut{color:var(--mut)}.badge{display:inline-block;font-size:.75rem;font-weight:700;border:1px solid currentColor;border-radius:999px;padding:0 .5rem;margin-right:.4rem}
.fit{color:var(--fit)}.stretch{color:var(--str)}.red{color:var(--bad);font-weight:700}
dl{display:grid;grid-template-columns:max-content 1fr;gap:.25rem 1rem;margin:0}dt{color:var(--mut)}dd{margin:0}
.tablewrap{overflow-x:auto}table{border-collapse:collapse;width:100%;font-size:.92rem}
th,td{text-align:left;padding:.35rem .5rem;border-top:1px solid var(--line);vertical-align:top}
th{cursor:pointer;white-space:nowrap;color:var(--mut)}tr[hidden]{display:none}
input[type=search]{font:inherit;padding:.3rem .5rem;margin:0 0 .6rem;width:100%;max-width:24rem;background:var(--bg);color:var(--fg);border:1px solid var(--line);border-radius:6px}
details{margin:.4rem 0}summary{cursor:pointer;color:var(--acc)}
@media (max-width:30rem){dl{grid-template-columns:1fr}}
@media print{body{background:#fff;color:#000}section{border-color:#999;break-inside:avoid}a{color:#000}}
"""

# Inline, no external resources: filter box and sortable columns for the counted-roles table. Text only (textContent).
SCRIPT = """
(function(){
var t=document.getElementById('roles');if(!t||!t.tBodies.length)return;
var tb=t.tBodies[0],rows=Array.prototype.slice.call(tb.rows),box=document.getElementById('rolefilter'),
cnt=document.getElementById('rolecount'),dir={};
function show(){var q=box.value.toLowerCase(),n=0;rows.forEach(function(r){var m=r.textContent.toLowerCase().indexOf(q)>=0;r.hidden=!m;if(m)n++;});
cnt.textContent='Showing '+n+' of '+rows.length+' roles';}
function key(r,i){var c=r.cells[i];return c.getAttribute('data-v')||c.textContent;}
function sortBy(i){dir[i]=!dir[i];var s=dir[i]?1:-1;
rows.sort(function(a,b){var x=key(a,i),y=key(b,i),nx=parseFloat(x),ny=parseFloat(y);
if(!isNaN(nx)&&!isNaN(ny)&&String(nx)===x.trim()&&String(ny)===y.trim())return (nx-ny)*s;
return x.toLowerCase().localeCompare(y.toLowerCase())*s;});
rows.forEach(function(r){tb.appendChild(r);});}
Array.prototype.forEach.call(t.tHead.rows[0].cells,function(th,i){th.tabIndex=0;
th.addEventListener('click',function(){sortBy(i);});
th.addEventListener('keydown',function(e){if(e.key==='Enter'){sortBy(i);}});});
box.addEventListener('input',show);show();
})();
"""


def _section(title: str, body: str, sid: str) -> str:
    return f'<section aria-labelledby="{sid}"><h2 id="{sid}">{escape(title)}</h2>{body}</section>'


def _reason(r: str) -> str:
    return REASON_TEXT.get(r, r.replace("_", " ") if r else "")


def _names(items: list[str], cap: int = FAILED_CAP) -> str:
    """Names inline up to ``cap`` and the full list in a collapsible block (nothing is dropped)."""
    shown = ", ".join(escape(n) for n in items[:cap])
    if len(items) <= cap:
        return shown
    return (f'{shown} +{len(items) - cap} more<details><summary>all {len(items)}</summary>'
            f'{", ".join(escape(n) for n in items)}</details>')


def _roles_table(roles: list[dict]) -> str:
    head = ("Company", "Title", "Location", "Posted", "Experience", "Tier / score", "Flags", "Deadline")
    rows = []
    for r in roles:
        label = r["title"] if r["link"] != "general" else f'{r["title"]} (careers page)'
        tier = (f'<span class="badge {escape(r["tier"])}">{escape(r["tier"].upper())}</span>{r["pct"]:.0%}'
                if r["tier"] else '<span class="mut">not scored</span>')
        order = f'{r["rank"]}{1000 - (r["pct"] or 0) * 100:08.2f}'
        rows.append(
            f'<tr><td>{escape(r["company"])}</td><td>{_link(r["url"], label)}</td>'
            f'<td>{escape(r["location"] or "location n/a")}</td>'
            f'<td data-v="{escape(r["posted"] if r["posted"][0].isdigit() else "")}">{escape(r["posted"])}</td>'
            f'<td data-v="{r["years_n"]}">{escape(r["years"])}</td>'
            f'<td data-v="{order}">{tier}</td>'
            f'<td>{escape("; ".join(r["flags"])) if r["flags"] else ""}</td>'
            f'<td data-v="{escape(r["closes"])}">{escape(r["closes"] or "no deadline shown")}</td></tr>')
    return ('<p class="mut" id="rolecount"></p>'
            '<input type="search" id="rolefilter" placeholder="Filter by company, title, location..." '
            'aria-label="Filter roles">'
            '<div class="tablewrap"><table id="roles"><thead><tr>'
            + "".join(f"<th scope=\"col\">{escape(h)}</th>" for h in head)
            + "</tr></thead><tbody>" + "".join(rows) + "</tbody></table></div>"
            f"<script>{SCRIPT}</script>")


def _company_check(root: Path | None) -> tuple[int, int] | None:
    if root is None:
        return None
    from .sheets.dedupe import summary_counts

    return summary_counts(Path(root) / "data" / "company_check.csv")


def _coverage(d: dict) -> str:
    last = d["last_run"]
    stale_cls = ' class="red"' if d["stale"] else ""
    last_txt = last.astimezone().strftime("%Y-%m-%d %H:%M") if last else "never"
    stale_note = " (more than 36 hours ago)" if d["stale"] and last else ""
    lc = d["counted_link_counts"]
    total = d["counted"]
    h: list[tuple[str, str]] = [("Last daily run", f'<span{stale_cls}>{escape(last_txt)}{stale_note}</span>')]
    h.append(("Link coverage",
              f'{lc["direct"]} of {total} counted live roles have a direct company posting link, '
              f'{lc["general"]} have a general careers page link instead, {lc["none"]} have no link'))
    if d["counted_no_link_roles"]:
        h.append(("Roles with no link", _names(d["counted_no_link_roles"])))
    sm = d["summary"]
    if d.get("interrupted"):
        h.append(("Last check", "The last check stopped early and didn't finish; the companies it did not reach are listed as not checked"))
    if sm:
        h.append(("Companies checked ok",
                  f'{sm["ok"]} of {sm["attempted"]} attempted ({sm["active"]} active; {sm["empty"]} returned no roles)'))
        failed = [f"{n}: {w}" for n, w in sm["failed"]]
    else:
        h.append(("Companies checked ok", str(d["fetch_ok"])))
        failed = [f"{n}: {w}" for n, w in d["fetch_failed"]]
    h.append(("Companies failed", f"{len(failed)}" + (f" ({_names(failed)})" if failed else "")))
    if sm and sm.get("outage"):
        h.append(("Not checked: no internet connection",
                  f'{sm["outage"]} companies; this is not counted as a failure and nothing was changed for them'))
    if sm:
        if sm["no_source"]:
            h.append(("Not checked: no fetchable source", _names([f"{n}: {w}" for n, w in sm["no_source"]])))
        if sm["deferred"]:
            h.append(("Not checked: ran out of time", _names(sm["deferred"])))
        if sm["not_due"]:
            h.append(("Not checked: not due on the schedule", f'{len(sm["not_due"])} companies'))
        if sm["partial"]:
            h.append(("Incomplete lists (no role removed)", _names(sm["partial"])))
    h.append(("Companies with no working careers link",
              f'{d["no_link"]}' + (f' ({_names(d["no_link_companies"])})' if d["no_link_companies"] else "")))
    h.append(("Jobs lacking a description (not counted until it loads)", str(d["no_description"])))
    cc = d.get("company_check")
    if cc and (cc[0] or cc[1]):
        h.append(("Company list", f"{cc[0]} duplicate groups, {cc[1]} shared-link warnings"))
    canary = (sm["canary"] if sm else []) or ([f"{n}: board suddenly empty" for n in d["canary"]])
    if canary:
        h.append(("Canary warnings", _names(canary)))
    if d["rate_limited"]:
        h.append(("Rate limited (HTTP 429), retried next run", str(d["rate_limited"])))
    return "<dl>" + "".join(f"<dt>{escape(k)}</dt><dd>{v}</dd>" for k, v in h) + "</dl>"


def render(d: dict) -> str:
    root: Path | None = d.get("root")
    now: datetime = d["now"]
    out: list[str] = []

    # 1. summary line
    bits = [f"{d['counted']} counted live role{'s' if d['counted'] != 1 else ''}",
            f"{d['new_counted']} new since the last run"]
    if d.get("pace"):
        from .pipeline.tailor_queue import summary_text

        bits.append(summary_text(d["pace"]))
        if d["matches"]:
            bits.append(f"{len(d['matches'])} scored FIT or STRETCH")
    else:
        bits.append(f"{len(d['matches'])} new match{'es' if len(d['matches']) != 1 else ''}")
        bits.append(f"{d['need_you']} application{'s' if d['need_you'] != 1 else ''} need{'s' if d['need_you'] == 1 else ''} you")
    bits.append(f"last fetch finished {_hhmm(d['last_run'])}" if d["last_run"] else "no fetch has run yet")
    summary = ", ".join(bits)
    if d.get("pace") and d.get("need_you"):
        summary += f", {d['need_you']} application{'s' if d['need_you'] != 1 else ''} need{'s' if d['need_you'] == 1 else ''} you"

    # 2. needs you
    items = []
    cmd = "<code>./run review</code>"
    for key, label in (("needs_human", "Needs you"), ("ready_to_review", "Ready to review"), ("held", "Held")):
        for j in d["queue"][key]:
            why = _reason(j["reason"]) if key == "needs_human" else label.lower()
            extra = " ".join(x for x in (_file_link(j["packet"], root, "packet"),) if x)
            items.append(
                f'<li><strong>{escape(j["company"])}</strong>, {_link(j["url"], j["title"])} '
                f'<span class="mut">(ref {escape(j["ref"])})</span><br>'
                f'<span class="mut">{escape(label)}{": " + escape(why) if key == "needs_human" and why else ""}.</span> '
                f'Run {cmd} {extra}</li>')
    for j in d["queue"]["failed"]:
        items.append(f'<li><strong>{escape(j["company"])}</strong>, {_link(j["url"], j["title"])} '
                     f'<span class="mut">(ref {escape(j["ref"])})</span><br>'
                     f'<span class="mut">Failed: {escape(_reason(j["reason"]) or "unknown reason")}.</span></li>')
    if items:
        out.append(_section("Needs you now", "<ul>" + "".join(items) + "</ul>", "needs"))

    # 3. new matches
    m = d["matches"]
    if m:
        rows = []
        for x in m[:MATCH_CAP]:
            gaps = f'<br><span class="mut">Gaps: {escape("; ".join(x["gaps"]))}</span>' if x["gaps"] else ""
            rows.append(
                f'<li><span class="badge {escape(x["tier"])}">{escape(x["tier"].upper())}</span>'
                f'<strong>{x["pct"]:.0%}</strong> {escape(x["company"])}, {_link(x["url"], x["title"])}'
                f'<span class="mut"> - {escape(x["location"] or "location n/a")}</span>{gaps}</li>')
        more = f'<p class="mut">+{len(m) - MATCH_CAP} more (all of them are in the list below)</p>' if len(m) > MATCH_CAP else ""
        out.append(_section("New matches since the last run", "<ul>" + "".join(rows) + "</ul>" + more, "matches"))

    w = d["worth"]
    if w:
        rows = [f'<li><span class="badge {escape(x["tier"])}">{escape(x["tier"].upper())}</span>'
                f'<strong>{x["pct"]:.0%}</strong> {escape(x["company"])}, {_link(x["url"], x["title"])}'
                f'<span class="mut"> - {escape(x["location"] or "location n/a")}</span></li>' for x in w]
        out.append(_section("Worth a look", "<ul>" + "".join(rows) + "</ul>", "worth"))

    # 4. all counted live roles
    if d["counted_roles"]:
        body = _roles_table(d["counted_roles"])
    else:
        body = '<p class="mut">No role is counted yet.</p>'
    out.append(_section(f"All counted live roles ({d['counted']})", body, "counted"))

    # 5. deadlines
    dl = d["counted_deadlines"]
    if dl:
        body = "<ul>" + "".join(
            f'<li><strong>{escape(r["closes"])}</strong> {escape(r["company"])}, {_link(r["url"], r["title"])}</li>'
            for r in dl) + "</ul>"
    else:
        known = sum(1 for r in d["counted_roles"] if r["closes"])
        body = (f'<p class="mut">No deadline shown for any role in the next {DEADLINE_DAYS} days '
                f'({known} of {d["counted"]} counted roles show a deadline at all).</p>')
    out.append(_section(f"Deadlines in the next {DEADLINE_DAYS} days", body, "deadlines"))

    # 6. location unconfirmed
    pend = d["counted_unconfirmed"]
    if pend:
        body = ('<p class="mut">Stored, but not counted and never applied to until the posting names a Canadian location.</p><ul>'
                + "".join(f'<li>{escape(p["company"])}, {_link(p["url"], p["title"])} '
                          f'<span class="mut">- {escape(p["location"])}</span></li>' for p in pend) + "</ul>")
    else:
        body = '<p class="mut">None.</p>'
    out.append(_section(f"Location unconfirmed — not counted ({len(pend)})", body, "unconfirmed"))

    # 6b. maybe (provisional roles that must never disappear)
    mb = [p for p in d["counted_maybe"] if p["maybe"] != "Location not confirmed yet"]  # those sit in section 6
    if mb:
        body = ('<p class="mut">Not counted yet, but not dropped: they wait for the description.</p><ul>'
                + "".join(f'<li>{escape(p["company"])}, {_link(p["url"], p["title"])} '
                          f'<span class="mut">- {escape(p["maybe"])}</span></li>' for p in mb) + "</ul>")
    else:
        body = '<p class="mut">None.</p>'
    out.append(_section(f"Maybe, waiting for the description — not counted ({len(mb)})", body, "maybe"))

    # 7. applications, reminders
    qc, ac = d["queue_counts"], d["app_counts"]
    pairs = [(k.replace("_", " ").capitalize(), v) for k, v in ac.items()]
    pairs += [(f"Queue: {k.replace('_', ' ')}", v) for k, v in qc.items()]
    if pairs:
        pairs += [("Submitted this week", d["submitted_week"]), ("Awaiting response over 7 days", d["awaiting"])]
        body = "<dl>" + "".join(f"<dt>{escape(str(k))}</dt><dd>{v}</dd>" for k, v in pairs) + "</dl>"
        out.append(_section("Applications", body, "apps"))
    rem = [f'<li>{escape(r["company"])}, {escape(r["role"])}: {escape(r["action"])} '
           f'<span class="mut">(due {escape(r["date"])})</span></li>' for r in d["reminders"]]
    rem += [f'<li>{escape(str(e.get("when", "")))} {escape(str(e.get("kind", "")))}: '
            f'{escape(str(e.get("company", "")))} {escape(str(e.get("role", "")))}</li>' for e in d["events"]]
    if rem:
        out.append(_section("Reminders", "<ul>" + "".join(rem) + "</ul>", "reminders"))

    for i, (title, lines) in enumerate(d.get("boards") or []):
        out.append(_section(title, "<ul>" + "".join(f"<li>{escape(_plain(x))}</li>" for x in lines) + "</ul>", f"boards{i}"))

    # 8. coverage
    manual = ""
    if d.get("manual_only_n"):
        manual = (f'<p><a href="manual-only.html">Manual-only companies ({d["manual_only_n"]}): '
                  'no job board, apply by email or contact page</a></p>')
    out.append(_section("Coverage", manual + _coverage(d), "coverage"))

    date_txt = now.astimezone().strftime("%A %d %B %Y")
    stale = ' <span class="red">Last fetch is more than 36 hours old.</span>' if d["stale"] and d["last_run"] else ""
    if d.get("run_note"):
        stale += f' <span class="red">{escape(d["run_note"])}.</span>'
    return (
        '<!DOCTYPE html>\n<html lang="en"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width, initial-scale=1">'
        f"<title>Job dashboard {escape(date_txt)}</title><style>{CSS}</style></head><body><main>"
        f"<header><h1>{escape(date_txt)}</h1><p class=\"lede\">{escape(summary)}.{stale}</p></header>"
        + "".join(out) + "</main></body></html>\n"
    )


def _mail_events(db: Database) -> tuple[list[dict], dict | None]:
    """Upcoming assessments, interviews and rejections from the Gmail tracker; empty if it was never synced."""
    try:
        has = db.conn.execute("SELECT 1 FROM sqlite_master WHERE name='mail_events'").fetchone()
        if not has:
            return [], None
        from .mailtrack import sync as mail

        m = mail.summary(db.conn)
    except Exception:  # noqa: BLE001 - the tracker must never break the dashboard
        return [], None
    events: list[dict] = []
    for r in m["assessments"]:
        events.append({"when": r.get("deadline", ""), "kind": "assessment due", "company": r.get("company", ""),
                       "role": r.get("role", "")})
    for r in m["interviews"][:10]:
        events.append({"when": r.get("received", "")[:10], "kind": "interview", "company": r.get("company", ""),
                       "role": r.get("role", "")})
    for r in m["rejections"][:5]:
        events.append({"when": r.get("received", "")[:10], "kind": "rejection", "company": r.get("company", ""),
                       "role": r.get("role", "")})
    return events, {"awaiting": len(m["awaiting"]), "unmatched": len(m["unmatched"]), "last_sync": m["last_sync"]}


_EMAIL_RE = re.compile(r"^[A-Za-z0-9._%+\-']+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}$")


def _emails(text: str) -> str:
    """Each address in the cell as a mailto link; anything that is not a plain address stays text. No other scheme."""
    out = []
    for tok in re.split(r"[\s;,]+", (text or "").strip()):
        if not tok:
            continue
        if _EMAIL_RE.match(tok):
            out.append(f'<a href="mailto:{escape(quote(tok, safe="@+"), quote=True)}">{escape(tok)}</a>')
        else:
            out.append(escape(tok))
    return ", ".join(out)


def _bare(url: str) -> str:
    """A bare domain such as 'acme.example/contact' becomes https://...; anything with another scheme is left alone."""
    url = (url or "").strip()
    return "https://" + url if url and "://" not in url and ":" not in url and re.match(r"^[\w-]+(\.[\w-]+)+(/\S*)?$", url) else url


def render_manual_only(rows: list[dict], removed: list[dict] | None = None, *, now: datetime | None = None) -> str:
    """The static page for companies that hire by email or contact page only (no job board), plus the short list of
    companies taken off the sheet. Everything is escaped; links are http(s) and mailto only; no external resources."""
    now = now or datetime.now(timezone.utc)
    body = []
    if rows:
        trs = "".join(
            f'<tr><td>{escape(r.get("company", ""))}</td><td>{escape(r.get("location_note", ""))}</td>'
            f'<td>{_link(_bare(r.get("website_or_contact_page", "")), r.get("website_or_contact_page", "") or "")}</td>'
            f'<td>{_emails(r.get("email", ""))}</td><td>{escape(r.get("note", ""))}</td></tr>' for r in rows)
        body.append('<div class="tablewrap"><table><thead><tr>'
                    + "".join(f'<th scope="col">{h}</th>' for h in ("Company", "Location", "Website or contact page", "Email", "Note"))
                    + f"</tr></thead><tbody>{trs}</tbody></table></div>")
    else:
        body.append('<p class="mut">No manual-only companies are listed.</p>')
    out = [_section(f"Manual-only companies ({len(rows)})",
                    '<p class="mut">No job board: apply by email or through the contact page. Nothing is fetched for these.</p>'
                    + "".join(body), "manual")]
    if removed:
        trs = "".join(f'<tr><td>{escape(r.get("company", ""))}</td><td>{escape(r.get("reason", ""))}</td></tr>' for r in removed)
        out.append(_section("Removed from the list",
                            '<div class="tablewrap"><table><thead><tr><th scope="col">Company</th><th scope="col">Reason</th>'
                            f"</tr></thead><tbody>{trs}</tbody></table></div>", "removed"))
    date_txt = now.astimezone().strftime("%A %d %B %Y")
    return ('<!DOCTYPE html>\n<html lang="en"><head><meta charset="utf-8">'
            '<meta name="viewport" content="width=device-width, initial-scale=1">'
            f"<title>Manual-only companies {escape(date_txt)}</title><style>{CSS}</style></head><body><main>"
            '<header><h1>Manual-only companies</h1><p class="lede"><a href="index.html">Back to the dashboard</a></p></header>'
            + "".join(out) + "</main></body></html>\n")


def build_dashboard_html(db: Database, *, now: datetime | None = None, root: Path | None = None,
                         pace: dict | None = None, criteria: Criteria | None = None,
                         manual_ids: set[str] | frozenset[str] = frozenset(),
                         manual_rows: list[dict] | None = None) -> tuple[str, dict]:
    """``pace`` (pipeline.tailor_queue.counts) is given when the score no longer gates: the summary then says
    'passed rules / tailored today / waiting for you / paused' instead of counting FIT and STRETCH matches."""
    d = collect(db, now=now, root=root, criteria=criteria, manual_ids=manual_ids, manual_rows=manual_rows)
    d["pace"] = pace
    return render(d), d


def summary_of(d: dict) -> str:
    if d.get("pace"):
        from .pipeline.tailor_queue import summary_text

        extra = f", {d['fetch_problems']} fetch problem{'s' if d['fetch_problems'] != 1 else ''}" if d["fetch_problems"] else ""
        return summary_text(d["pace"]) + extra
    return notification_summary(len(d["matches"]), d["need_you"], d["fetch_problems"])


def write_dashboard(html: str, path: Path) -> Path:
    """Atomic write (temp file in the same folder, then rename), mode 0600."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".dashboard-", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(html)
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    return path


def generate(db: Database, settings, *, now: datetime | None = None) -> tuple[Path, str]:
    """Build and write data/dashboard/index.html; return (path, one-line summary)."""
    from .config import load_criteria

    try:
        criteria = load_criteria(settings)
    except Exception:  # noqa: BLE001 - counts then use no location restriction
        criteria = None
    pace = None
    if not settings.scoring.gate:
        try:
            from .pipeline import tailor_queue

            pace = tailor_queue.counts(db, settings, criteria)
        except Exception:  # noqa: BLE001 - the dashboard must never fail
            pace = None
    from . import manual_only

    try:
        manual_rows = manual_only.load_manual_only(settings.path(settings.paths.manual_only))
        removed_rows = manual_only.load_removed(settings.path(settings.paths.removed_companies))
    except Exception:  # noqa: BLE001 - the dashboard must never fail
        manual_rows, removed_rows = [], []
    html, d = build_dashboard_html(db, now=now, root=settings.root, pace=pace, criteria=criteria,
                                   manual_ids=manual_only.ids_of(manual_rows), manual_rows=manual_rows)
    folder = settings.data_dir / "dashboard"
    path = write_dashboard(html, folder / "index.html")
    if manual_rows or removed_rows:
        write_dashboard(render_manual_only(manual_rows, removed_rows, now=now), folder / "manual-only.html")
    return path, summary_of(d)
