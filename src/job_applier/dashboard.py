"""Local daily dashboard: one self-contained HTML page (no JavaScript, no network).

Replaces the emailed digest as the 'morning coffee' view. Every value from the
database or a posting is untrusted: it is escaped with ``html.escape`` and links
are limited to http(s) (and file links to paths under the project). The page
never contains secrets, profile contents or full job descriptions.
"""

from __future__ import annotations

import hashlib
import os
import tempfile
from datetime import datetime, timedelta, timezone
from html import escape
from pathlib import Path
from urllib.parse import urlparse

from .db import SUSPECT_ZERO, Database
from .digest import _score_of
from .models import Stage, Tier
from .tracker import due_followups

MATCH_CAP = 25
FAILED_CAP = 10
WORTH_CAP = 5
STALE_HOURS = 36
BATCH_GAP = timedelta(hours=3)  # fetch runs further apart than this belong to different daily runs

REASON_TEXT = {
    "login": "sign in or create an account",
    "captcha": "CAPTCHA",
    "needs_input": "a required answer",
    "form_errors": "form error",
    "stuck": "stuck",
    "no_form": "could not find the application form",
    "closed": "posting is closed",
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


def _last_batch(db: Database) -> tuple[list, datetime | None, datetime | None]:
    """Fetch runs of the latest daily run: (rows, start, finish)."""
    rows = db.conn.execute(
        "SELECT company_id, started_at, finished_at, ok, job_count, error FROM fetch_runs ORDER BY id DESC LIMIT 5000"
    ).fetchall()
    batch, prev = [], None
    for r in rows:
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


def collect(db: Database, *, now: datetime | None = None, root: Path | None = None) -> dict:
    now = now or datetime.now(timezone.utc)
    names: dict[str, str] = {}

    def cname(cid: str) -> str:
        if cid not in names:
            c = db.get_company(cid)
            names[cid] = c.name if c else cid
        return names[cid]

    batch, start, finish = _last_batch(db)
    d: dict = {"now": now, "root": root, "last_run": finish, "run_start": start}

    # new matches
    matches = []
    if start is not None:
        since = start.isoformat()
        for s in db.list_jobs(stages=[Stage.SCORED, Stage.SHORTLISTED]):
            first = _parse(s.first_seen)
            if first is None or first < start or s.tier not in (Tier.FIT, Tier.STRETCH):
                continue
            score = _score_of(s)
            gaps = [r.requirement for r in score.assessment.requirements if r.status.value == "gap"][:2] if score else []
            matches.append({"tier": s.tier.value, "pct": s.match_pct or 0.0, "company": cname(s.job.company_id),
                            "title": s.job.title, "location": s.job.location,
                            "url": s.job.url or s.job.apply_url, "gaps": gaps})
    matches.sort(key=lambda m: (0 if m["tier"] == "fit" else 1, -m["pct"]))
    d["matches"] = matches

    # apply queue
    queue = {"needs_human": [], "ready_to_review": [], "held": [], "failed": []}
    counts: dict[str, int] = {}
    submitted_week = 0
    for q in db.list_queue():
        counts[q["status"]] = counts.get(q["status"], 0) + 1
        if q["status"] == "submitted":
            u = _parse(q["updated_at"])
            if u and now - u <= timedelta(days=7):
                submitted_week += 1
        if q["status"] in queue:
            st = db.get_job(q["job_id"])
            queue[q["status"]].append({
                "company": cname(st.job.company_id) if st else "unknown company",
                "title": st.job.title if st else q["job_id"],
                "ref": _ref(q["job_id"]), "reason": q["reason"],
                "url": (st.job.url or st.job.apply_url) if st else "",
                "packet": st.packet_path if st else "",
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

    # health
    latest: dict[str, object] = {}  # batch is newest first: the first row per company is its latest run
    for r in batch:
        latest.setdefault(r["company_id"], r)
    failed = sorted({cname(c) for c, r in latest.items() if not r["ok"]})
    d["fetch_ok"] = sum(1 for r in latest.values() if r["ok"])
    d["fetch_failed_names"] = failed
    d["fetch_problems"] = len(failed)
    d["canary"] = sorted({cname(c) for c, r in latest.items() if (r["error"] or "").startswith(SUSPECT_ZERO)})
    d["rate_limited"] = sum(1 for r in latest.values() if not r["ok"] and "rate limited" in (r["error"] or "").lower())
    d["new_jobs"] = (db.conn.execute("SELECT COUNT(*) FROM jobs WHERE first_seen >= ?", (start.isoformat(),)).fetchone()[0]
                     if start else 0)
    d["closed_jobs"] = (db.conn.execute("SELECT COUNT(*) FROM jobs WHERE is_open = 0 AND closed_at >= ?",
                                        (start.isoformat(),)).fetchone()[0] if start else 0)

    # worth a look: best-scoring open jobs nobody has queued or applied to yet
    queued = {q["job_id"] for q in db.list_queue()}
    applied = {a.job_id for a in apps}
    worth = []
    for st in db.list_jobs(stages=[Stage.SCORED, Stage.SHORTLISTED]):  # best match first
        if st.tier not in (Tier.FIT, Tier.STRETCH) or st.job.job_id in queued | applied:
            continue
        worth.append({"tier": st.tier.value, "pct": st.match_pct or 0.0, "company": cname(st.job.company_id),
                      "title": st.job.title, "location": st.job.location, "url": st.job.url or st.job.apply_url})
        if len(worth) == WORTH_CAP:
            break
    d["worth"] = worth
    d["no_link"] = db.conn.execute(
        "SELECT COUNT(*) FROM companies WHERE active = 1 AND (link_status = 'stale' OR (careers_url = '' AND resolved_url = ''))"
    ).fetchone()[0]
    d["no_description"] = db.conn.execute(
        "SELECT COUNT(*) FROM jobs WHERE is_open = 1 AND description_text = '' AND stage IN ('new', 'passed_filter')"
    ).fetchone()[0]
    d["stale"] = finish is None or now - finish > timedelta(hours=STALE_HOURS)
    try:  # job boards repaired in the last 24 hours, and how many companies still look broken (names and counts only)
        from .boards.repair import report_sections

        d["boards"] = report_sections(db, (now - timedelta(hours=24)).replace(microsecond=0).isoformat())
    except Exception:  # noqa: BLE001 - never break the dashboard
        d["boards"] = []
    return d


# ------------------------------------------------------------------------ render

CSS = """
:root{color-scheme:light dark;--bg:#faf8f5;--fg:#2b2622;--mut:#665e56;--card:#fff;--line:#e2dcd3;--acc:#1f5f8b;--bad:#a4281b;--fit:#1d6b3a;--str:#8a5a00}
@media (prefers-color-scheme:dark){:root{--bg:#1b1917;--fg:#ece7e1;--mut:#b2a99f;--card:#262321;--line:#3a3532;--acc:#7cb7e6;--bad:#ff8a7a;--fit:#7fd6a0;--str:#f0c36a}}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--fg);font:16px/1.5 -apple-system,BlinkMacSystemFont,"Segoe UI",Helvetica,Arial,sans-serif}
main{max-width:56rem;margin:0 auto;padding:1.5rem 1rem 3rem}
h1{font-size:1.6rem;margin:0 0 .25rem}h2{font-size:1.15rem;margin:0 0 .6rem}
.lede{color:var(--mut);margin:0 0 1.5rem;font-size:1.05rem}
section{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:1rem 1.1rem;margin:0 0 1rem}
ul{list-style:none;margin:0;padding:0}li{padding:.5rem 0;border-top:1px solid var(--line)}li:first-child{border-top:0}
a{color:var(--acc)}code{background:var(--bg);border:1px solid var(--line);border-radius:4px;padding:.05rem .35rem;font-size:.9em}
.mut{color:var(--mut)}.badge{display:inline-block;font-size:.75rem;font-weight:700;border:1px solid currentColor;border-radius:999px;padding:0 .5rem;margin-right:.4rem}
.fit{color:var(--fit)}.stretch{color:var(--str)}.red{color:var(--bad);font-weight:700}
dl{display:grid;grid-template-columns:max-content 1fr;gap:.25rem 1rem;margin:0}dt{color:var(--mut)}dd{margin:0}
@media (max-width:30rem){dl{grid-template-columns:1fr}}
@media print{body{background:#fff;color:#000}section{border-color:#999;break-inside:avoid}a{color:#000}}
"""


def _section(title: str, body: str, sid: str) -> str:
    return f'<section aria-labelledby="{sid}"><h2 id="{sid}">{escape(title)}</h2>{body}</section>'


def _reason(r: str) -> str:
    return REASON_TEXT.get(r, r.replace("_", " ") if r else "")


def render(d: dict) -> str:
    root: Path | None = d.get("root")
    now: datetime = d["now"]
    out: list[str] = []

    # summary
    if d.get("pace"):
        from .pipeline.tailor_queue import summary_text

        bits = [summary_text(d["pace"])]
        if d["matches"]:
            bits.append(f"{len(d['matches'])} scored FIT or STRETCH")
    else:
        bits = [f"{len(d['matches'])} new match{'es' if len(d['matches']) != 1 else ''}",
                f"{d['need_you']} application{'s' if d['need_you'] != 1 else ''} need{'s' if d['need_you'] == 1 else ''} you"]
    bits.append(f"last fetch finished {_hhmm(d['last_run'])}" if d["last_run"] else "no fetch has run yet")
    summary = ", ".join(bits)

    # needs you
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

    # new matches
    m = d["matches"]
    if m:
        rows = []
        for x in m[:MATCH_CAP]:
            gaps = f'<br><span class="mut">Gaps: {escape("; ".join(x["gaps"]))}</span>' if x["gaps"] else ""
            rows.append(
                f'<li><span class="badge {escape(x["tier"])}">{escape(x["tier"].upper())}</span>'
                f'<strong>{x["pct"]:.0%}</strong> {escape(x["company"])}, {_link(x["url"], x["title"])}'
                f'<span class="mut"> - {escape(x["location"] or "location n/a")}</span>{gaps}</li>')
        more = f'<p class="mut">+{len(m) - MATCH_CAP} more (run <code>./run list</code>)</p>' if len(m) > MATCH_CAP else ""
        out.append(_section("New matches since the last run", "<ul>" + "".join(rows) + "</ul>" + more, "matches"))

    # worth a look
    w = d["worth"]
    if w:
        rows = [f'<li><span class="badge {escape(x["tier"])}">{escape(x["tier"].upper())}</span>'
                f'<strong>{x["pct"]:.0%}</strong> {escape(x["company"])}, {_link(x["url"], x["title"])}'
                f'<span class="mut"> - {escape(x["location"] or "location n/a")}</span></li>' for x in w]
        out.append(_section("Worth a look", "<ul>" + "".join(rows) + "</ul>", "worth"))

    # reminders and events
    rem = [f'<li>{escape(r["company"])}, {escape(r["role"])}: {escape(r["action"])} '
           f'<span class="mut">(due {escape(r["date"])})</span></li>' for r in d["reminders"]]
    rem += [f'<li>{escape(str(e.get("when", "")))} {escape(str(e.get("kind", "")))}: '
            f'{escape(str(e.get("company", "")))} {escape(str(e.get("role", "")))}</li>' for e in d["events"]]
    if rem:
        out.append(_section("Reminders", "<ul>" + "".join(rem) + "</ul>", "reminders"))

    # applications
    qc, ac = d["queue_counts"], d["app_counts"]
    pairs = [(k.replace("_", " ").capitalize(), v) for k, v in ac.items()]
    pairs += [(f"Queue: {k.replace('_', ' ')}", v) for k, v in qc.items()]
    if pairs:
        pairs += [("Submitted this week", d["submitted_week"]), ("Awaiting response over 7 days", d["awaiting"])]
        body = "<dl>" + "".join(f"<dt>{escape(str(k))}</dt><dd>{v}</dd>" for k, v in pairs) + "</dl>"
        out.append(_section("Applications", body, "apps"))

    for i, (title, lines) in enumerate(d.get("boards") or []):
        out.append(_section(title, "<ul>" + "".join(f"<li>{escape(x)}</li>" for x in lines) + "</ul>", f"boards{i}"))

    # health
    last = d["last_run"]
    stale_cls = ' class="red"' if d["stale"] else ""
    last_txt = last.astimezone().strftime("%Y-%m-%d %H:%M") if last else "never"
    stale_note = " (more than 36 hours ago)" if d["stale"] and last else ""
    h = [("Last daily run", f'<span{stale_cls}>{escape(last_txt)}{stale_note}</span>'),
         ("Companies fetched ok", str(d["fetch_ok"])),
         ("Companies failed", str(d["fetch_problems"])),
         ("New jobs", str(d["new_jobs"])), ("Closed since the last run", str(d["closed_jobs"])),
         ("Companies with no working careers link", str(d["no_link"])),
         ("Jobs still lacking a description (cannot be scored)", str(d["no_description"]))]
    if d["rate_limited"]:
        h.append(("Rate limited (HTTP 429), retried next run", str(d["rate_limited"])))
    names = d["fetch_failed_names"]
    if names:
        shown = ", ".join(escape(n) for n in names[:FAILED_CAP])
        if len(names) > FAILED_CAP:
            shown += f" +{len(names) - FAILED_CAP} more"
        h.append(("Failed companies", shown))
    if d["canary"]:
        h.append(("Canary warnings (board suddenly empty)", ", ".join(escape(n) for n in d["canary"][:FAILED_CAP])))
    body = "<dl>" + "".join(f"<dt>{escape(k)}</dt><dd>{v}</dd>" for k, v in h) + "</dl>"
    out.append(_section("Health", body, "health"))

    date_txt = now.astimezone().strftime("%A %d %B %Y")
    return (
        '<!DOCTYPE html>\n<html lang="en"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width, initial-scale=1">'
        f"<title>Job dashboard {escape(date_txt)}</title><style>{CSS}</style></head><body><main>"
        f"<header><h1>{escape(date_txt)}</h1><p class=\"lede\">{escape(summary)}</p></header>"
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


def build_dashboard_html(db: Database, *, now: datetime | None = None, root: Path | None = None,
                         pace: dict | None = None) -> tuple[str, dict]:
    """``pace`` (pipeline.tailor_queue.counts) is given when the score no longer gates: the summary then says
    'passed rules / tailored today / waiting for you / paused' instead of counting FIT and STRETCH matches."""
    d = collect(db, now=now, root=root)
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
    pace = None
    if not settings.scoring.gate:
        try:
            from .config import load_criteria
            from .pipeline import tailor_queue

            try:
                criteria = load_criteria(settings)
            except Exception:  # noqa: BLE001 - counts then use the stage alone
                criteria = None
            pace = tailor_queue.counts(db, settings, criteria)
        except Exception:  # noqa: BLE001 - the dashboard must never fail
            pace = None
    html, d = build_dashboard_html(db, now=now, root=settings.root, pace=pace)
    path = write_dashboard(html, settings.data_dir / "dashboard" / "index.html")
    return path, summary_of(d)
