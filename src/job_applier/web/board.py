"""Board data and selection actions, shared by the pages and the API (read-only except the selections table)."""

from __future__ import annotations

import hashlib

from .. import dashboard
from ..config import Settings
from ..db import SELECTION_ACTIVE, Database
from ..models import JobState
from ..pipeline import tailor_queue

REF_LEN = 8
NEW = "new"
# a job in one of these states can be picked (again); everything else is already on its way
PICKABLE = frozenset({NEW, "failed", "cancelled", "skipped", "needs_you"})
LABELS = {"selected": "selected", "tailoring": "tailoring", "filling": "filling", "needs_you": "needs you",
          "needs_human": "needs you", "ready_to_review": "ready to review", "submitted": "submitted",
          "held": "held", "skipped": "skipped", "failed": "failed", "cancelled": NEW, NEW: NEW}


def job_ref(job_id: str) -> str:
    """The same short handle the CLI prints (`./run list`)."""
    return hashlib.sha1(job_id.encode()).hexdigest()[:REF_LEN]


def status_map(db: Database) -> dict[str, tuple[str, str]]:
    """job_id -> (status key, message): picks first, then the apply queue, then recorded applications."""
    out: dict[str, tuple[str, str]] = {}
    for r in db.conn.execute("SELECT job_id FROM applications WHERE status != 'draft' AND status != 'withdrawn'"):
        out[r["job_id"]] = ("submitted", "")
    for q in db.list_queue():
        out[q["job_id"]] = (q["status"], q["detail"] or q["reason"] or "")
    for s in db.list_selections():
        if s["status"] == "cancelled":
            continue
        out[s["job_id"]] = (s["status"], s["message"])
    return out


def label(status: str) -> str:
    return LABELS.get(status, status.replace("_", " "))


def board_rows(db: Database, criteria) -> tuple[list[dict], dict]:
    """The dashboard's counted live roles plus a status each. Returns (rows, the raw dashboard dict)."""
    d = dashboard.counted_roles(db, criteria)
    status = status_map(db)
    rows = []
    for r in d["roles"]:
        key, msg = status.get(r["job_id"], (NEW, ""))
        rows.append({"ref": job_ref(r["job_id"]), "job_id": r["job_id"], "company": r["company"], "title": r["title"],
                     "location": r["location"], "posted": r["posted"], "years": r["years"], "years_n": r["years_n"],
                     "tier": r["tier"], "pct": r["pct"], "url": r["url"], "flags": list(r["flags"] or []),
                     "new": bool(r["new"]), "iso": (r["state"].job.posted_at or "")[:10], "status": key, "message": msg,
                     "pickable": key in PICKABLE})
    return rows, d


def resolve_ref(db: Database, ref: str) -> JobState | None:
    ref = (ref or "").strip()
    if len(ref) != REF_LEN:
        return None
    for s in db.list_jobs(open_only=False):
        if job_ref(s.job.job_id) == ref:
            return s
    return None


def select_refs(db: Database, settings: Settings, criteria, refs: list[str]) -> tuple[list[str], list[dict]]:
    """Pick jobs. Returns (accepted refs, refused [{ref, message}]). The rule filter and seniority gate apply now."""
    by_ref = {job_ref(s.job.job_id): s for s in db.list_jobs(open_only=False)}
    status = status_map(db)
    max_years = getattr(criteria, "max_required_years", 0)
    accepted, refused = [], []
    for ref in dict.fromkeys(refs):
        state = by_ref.get(ref)
        if state is None:
            refused.append({"ref": ref, "message": "no such job"})
            continue
        cur = status.get(state.job.job_id, (NEW, ""))[0]
        if cur not in PICKABLE:
            refused.append({"ref": ref, "message": f"already {label(cur)}"})
            continue
        why = tailor_queue.selection_refusal(db, state, criteria, max_years)
        if why:
            refused.append({"ref": ref, "message": why})
            continue
        db.select_job(state.job.job_id)
        accepted.append(ref)
    return accepted, refused


def unselect_refs(db: Database, refs: list[str]) -> tuple[list[str], list[dict]]:
    """Cancel picks the worker has not started. A job already being worked on is refused."""
    by_ref = {job_ref(s.job.job_id): s for s in db.list_jobs(open_only=False)}
    done, refused = [], []
    for ref in dict.fromkeys(refs):
        state = by_ref.get(ref)
        row = db.get_selection(state.job.job_id) if state else None
        if row is None:
            refused.append({"ref": ref, "message": "not selected"})
        elif row["status"] in SELECTION_ACTIVE:
            refused.append({"ref": ref, "message": "already started"})
        elif row["status"] == "selected":
            db.set_selection(state.job.job_id, "cancelled", "cancelled by you")
            done.append(ref)
        else:
            refused.append({"ref": ref, "message": f"already {label(row['status'])}"})
    return done, refused


def queue_rows(db: Database) -> list[dict]:
    """Every pick with its job, newest activity last in the worker's order (oldest pick first)."""
    out = []
    names: dict[str, str] = {}
    for r in db.list_selections():
        if r["status"] == "cancelled":
            continue
        st = db.get_job(r["job_id"])
        cid = st.job.company_id if st else ""
        if cid not in names:
            c = db.get_company(cid) if cid else None
            names[cid] = c.name if c else cid
        out.append({"ref": job_ref(r["job_id"]), "job_id": r["job_id"], "company": names[cid],
                    "title": st.job.title if st else r["job_id"], "status": r["status"], "message": r["message"],
                    "updated": r["updated_at"]})
    return out


STEPS = ("selected", "tailoring", "filling", "needs_you", "ready_to_review", "submitted")
REASON_WORDS = {"login": "Sign in to {c}", "captcha": "Captcha on {c}", "verify": "Verify your email for {c}",
                "needs_input": "Questions only you can answer ({c})", "consent": "Consent boxes to tick at {c}"}


def reason_text(reason: str, company: str) -> str:
    return REASON_WORDS.get(reason, "{c} needs you").format(c=company)


def counts(db: Database, needs: int) -> dict:
    review = {r["job_id"] for r in db.list_selections(["ready_to_review"])} | \
             {r["job_id"] for r in db.list_queue(["ready_to_review"])}
    return {"needs": needs, "review": len(review)}


def review_rows(db: Database) -> list[dict]:
    ids = [r["job_id"] for r in db.list_queue(["ready_to_review"])]
    ids += [r["job_id"] for r in db.list_selections(["ready_to_review"]) if r["job_id"] not in ids]
    out = []
    for jid in ids:
        st = db.get_job(jid)
        if st is None:
            continue
        c = db.get_company(st.job.company_id)
        out.append({"ref": job_ref(jid), "company": c.name if c else st.job.company_id, "title": st.job.title})
    return out
