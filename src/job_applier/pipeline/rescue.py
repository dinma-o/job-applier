"""Rejected-role audit and one-tap Rescue (no model, no network).

* ``rejected_groups`` re-judges the open rejected roles of a time window with the CURRENT rules and groups them by
  reason code and matched phrase. It reads only.
* ``rescue`` is the only write: it moves one rejected role to PASSED_FILTER with a ``forced: rescued by you`` reason
  and records a ``rescues`` row. A rescued job is skipped by every later re-judge (``is_rescued``), and is held only
  to the NON-title rules: years, student-only, description exclude, location and age still apply, and a description is
  still required to tailor. Rescue cannot be used to get round those.
* ``suggest_rule_changes`` reads the rescues and proposes ``criteria.toml`` edits. It only suggests; it never writes.

There is no "rejected at" column, so a window is by ``first_seen`` (roles that arrived in the window and are rejected
now) or, with ``by="last_seen"``, roles the last fetch still saw.
"""

from __future__ import annotations

import random
import re
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timezone

from ..db import Database
from ..models import Criteria, Stage
from ..textutil import clean_title
from .filter import evaluate, explain, reason_code, reason_phrase, REJECT_LABELS, relaxed_criteria, reject_label

RESCUE_PREFIX = "forced: rescued by you"
# Rejections the owner can override: the title judgments. Years, Canada, student-only, description exclude, age and
# remote type are rules a rescue does not lift.
RESCUABLE_CODES = frozenset({"TITLE_NOT_INCLUDED", "TITLE_EXCLUDED", "NOT_TECHNICAL"})


def is_rescued(db: Database, job_id: str) -> bool:
    """True when the owner rescued this job. Refilter, re-ingest and the late-stage guards must leave it alone."""
    return db.conn.execute("SELECT 1 FROM rescues WHERE job_id = ?", (job_id,)).fetchone() is not None


def rescued_reason(code: str) -> str:
    return f"{RESCUE_PREFIX} (was {code or 'rejected'})"


# ---- the audit ---------------------------------------------------------------------------------------------------


@dataclass
class RejectedRole:
    job_id: str
    company_id: str
    company: str
    title: str
    url: str
    location: str
    first_seen: str
    code: str  # code under the current rules
    phrase: str  # the word or wording that decided
    stored_code: str  # code stored in the database
    stale: bool  # stored code differs from the current one: refilter has not been re-run since the rules changed
    rescuable: bool


@dataclass
class RejectedGroup:
    code: str
    label: str
    roles: list[RejectedRole] = field(default_factory=list)

    @property
    def count(self) -> int:
        return len(self.roles)

    @property
    def phrases(self) -> list[tuple[str, int]]:
        """(matched phrase, roles) most common first; '' (no phrase) is left out."""
        c = Counter(r.phrase for r in self.roles if r.phrase)
        return sorted(c.items(), key=lambda kv: (-kv[1], kv[0].lower()))


@dataclass
class RejectedReport:
    groups: list[RejectedGroup] = field(default_factory=list)
    total: int = 0
    stale: int = 0  # rejected roles whose stored code is out of date
    now_pass: list[RejectedRole] = field(default_factory=list)  # stored as rejected but the current rules let them in


def _in_window(ts: str, since: datetime | None, until: datetime | None) -> bool:
    try:
        d = datetime.fromisoformat((ts or "").strip())
    except ValueError:
        return since is None  # an unreadable time only counts in an open-ended window
    if d.tzinfo is None:
        d = d.replace(tzinfo=timezone.utc)
    return (since is None or d >= since) and (until is None or d < until)


def rejected_groups(db: Database, criteria: Criteria, *, since: datetime | None = None, until: datetime | None = None,
                    now: datetime | None = None, by: str = "first_seen") -> RejectedReport:
    """Open rejected roles in ``[since, until)`` re-judged with ``criteria`` and grouped by current reason code.

    Groups are largest first; roles inside a group are newest first, then company and title. A role whose stored
    code differs from the live one is flagged ``stale``; one the current rules now pass goes to ``now_pass`` instead
    of a group (it is only waiting for a refilter). Rescued jobs are no longer rejected, so they never appear."""
    now = now or datetime.now(timezone.utc)
    names: dict[str, str] = {}

    def company_name(cid: str) -> str:
        if cid not in names:
            c = db.get_company(cid)
            names[cid] = c.name if c else cid
        return names[cid]

    report = RejectedReport()
    groups: dict[str, RejectedGroup] = {}
    for st in db.list_jobs(stages=[Stage.FILTERED_OUT]):
        stamp = st.first_seen if by == "first_seen" else st.last_seen
        if not _in_window(stamp, since, until):
            continue
        stage, code, phrase = explain(st.job, criteria, now=now)
        role = RejectedRole(
            job_id=st.job.job_id, company_id=st.job.company_id, company=company_name(st.job.company_id),
            title=clean_title(st.job.title), url=st.job.url or st.job.apply_url, location=st.job.location,
            first_seen=st.first_seen, code=code, phrase=phrase, stored_code=st.filter_code or reason_code(st.filter_reason),
            stale=False, rescuable=code in RESCUABLE_CODES)
        role.stale = role.stored_code != code
        if stage != Stage.FILTERED_OUT:
            role.code = ""
            role.rescuable = False
            report.now_pass.append(role)
            continue
        report.total += 1
        report.stale += role.stale
        groups.setdefault(code, RejectedGroup(code, label_for(code)))
        groups[code].roles.append(role)
    for g in groups.values():
        g.roles.sort(key=lambda r: (_neg(r.first_seen), r.company.lower(), r.title.lower(), r.job_id))
    report.groups = sorted(groups.values(), key=lambda g: (-g.count, g.code))
    return report


_EXTRA_LABELS = {"TOO_OLD": "Too old", "DESC_EXCLUDED": "Excluded by the description", "REMOTE_NOT_ALLOWED": "Work type not allowed",
                 "YEARS_OVER": "Too many years asked"}


def label_for(code: str) -> str:
    """Plain-words heading for a reject code, including YEARS_OVER_N."""
    if code in REJECT_LABELS:
        return reject_label(code)
    if code in _EXTRA_LABELS:
        return _EXTRA_LABELS[code]
    m = re.fullmatch(r"YEARS_OVER_(\d+)", code or "")
    return f"Asks for more than {m.group(1)} years" if m else (code or "Other")


def _neg(text: str) -> tuple:
    return tuple(-ord(c) for c in text)


def sample(roles: list[RejectedRole], n: int, seed: str | int) -> list[RejectedRole]:
    """``n`` roles picked the same way every time for the same ``seed`` (e.g. today's date), whatever the input order."""
    ordered = sorted(roles, key=lambda r: r.job_id)
    return random.Random(str(seed)).sample(ordered, min(n, len(ordered)))


# ---- Rescue ------------------------------------------------------------------------------------------------------


@dataclass
class RescueResult:
    ok: bool
    message: str
    stage: Stage | None = None
    already: bool = False


def rescue(db: Database, job_id: str, note: str = "", *, criteria: Criteria | None = None,
           now: datetime | None = None) -> RescueResult:
    """Move a rejected role to PASSED_FILTER, record the rescue, and keep refilter from undoing it.

    Refused (nothing written) when the role is gone or closed, is not rejected, was rejected for a rule a rescue does
    not lift (years, Canada, student-only, description exclude, age), or would still fail those rules. Rescuing a
    rescued role does nothing and says so. With ``criteria`` the live reason is used; without it the stored one."""
    now = now or datetime.now(timezone.utc)
    st = db.get_job(job_id)
    if st is None:
        return RescueResult(False, "That role is gone.")
    if is_rescued(db, job_id):
        return RescueResult(True, "Already rescued.", st.stage, already=True)
    if not st.is_open:
        return RescueResult(False, "The posting is closed.", st.stage)
    if st.stage != Stage.FILTERED_OUT:
        return RescueResult(False, "That role is not rejected.", st.stage)
    if criteria is not None:
        _stage, code, phrase = explain(st.job, criteria, now=now)
    else:
        code, phrase = st.filter_code or reason_code(st.filter_reason), reason_phrase(st.filter_reason)
    if code not in RESCUABLE_CODES:
        return RescueResult(False, f"Rescue cannot lift this rule ({label_for(code)}).", st.stage)
    if criteria is not None:
        # Held to every non-title rule: it must still pass years, student-only, description, location and age.
        stage2, reason2 = evaluate(st.job, relaxed_criteria(criteria), now=now)
        if stage2 == Stage.FILTERED_OUT:
            return RescueResult(False, f"Rescue cannot help: {reason2}.", st.stage)
    db.add_rescue(job_id, code=code, phrase=phrase, note=note, title=st.job.title)  # first: refilter now skips it
    db.set_stage(job_id, Stage.PASSED_FILTER, filter_reason=rescued_reason(code))
    return RescueResult(True, "Rescued. It is on the Board now.", Stage.PASSED_FILTER)


# ---- suggestions from repeated rescues ---------------------------------------------------------------------------

_STOP = frozenset("""a an and the of for in at to with on or new grad graduate graduates intern interns internship co-op coop
junior entry level i ii 1 2 3 2025 2026 2027 2028 canada toronto ottawa montreal vancouver remote hybrid full time part
temp contract summer fall winter spring program team""".split())


@dataclass
class Suggestion:
    kind: str  # add_include | narrow_exclude | relax_technical
    term: str
    count: int
    titles: list[str]
    text: str  # plain sentence for the owner
    plain: str = ""  # the same idea in everyday words for the Rejected page ("" when the owner cannot act on it there)


def _tokens(title: str) -> list[str]:
    return [t for t in re.findall(r"[a-z0-9+#.]+", clean_title(title).lower()) if t]


def _phrases(title: str) -> set[str]:
    toks = _tokens(title)
    out = set()
    for i, t in enumerate(toks):
        if t not in _STOP and len(t) > 2:
            out.add(t)
        if i + 1 < len(toks) and not (toks[i] in _STOP or toks[i + 1] in _STOP):
            out.add(f"{t} {toks[i + 1]}")
    return out


def suggest_rule_changes(db: Database, criteria: Criteria | None = None, *, min_count: int = 2) -> list[Suggestion]:
    """Proposals for ``config/criteria.toml`` from rescues that repeat (``min_count`` or more). Reads only: nothing is
    written anywhere. Output is for the owner to review; each ``text`` is a plain sentence.

    * TITLE_NOT_INCLUDED rescues: a word or two-word phrase shared by several rescued titles, not already listed, is
      proposed for title_include and title_weak (weak, so the description must still show technical evidence).
    * TITLE_EXCLUDED rescues: the same excluded word rescued again and again is proposed for narrowing.
    * NOT_TECHNICAL rescues: the same title word judged not technical is proposed for title_strong or removal from
      nontech_family."""
    rows = db.list_rescues()
    out: list[Suggestion] = []
    known = {t.lower() for t in (criteria.title_include + criteria.title_weak + criteria.title_strong)} if criteria else set()

    inc = [r for r in rows if r["code"] == "TITLE_NOT_INCLUDED"]
    seen: dict[str, list[str]] = {}
    for r in inc:
        for p in _phrases(r["title"]):
            seen.setdefault(p, []).append(r["title"])
    cands = {p: ts for p, ts in seen.items() if len(set(ts)) >= min_count and p not in known}
    # Keep the longest phrase when a word and a phrase containing it cover the same rescues.
    for p in sorted(cands, key=lambda x: (-len(x.split()), x)):
        if any(p != q and p in q.split() and set(cands[q]) >= set(cands[p]) for q in cands):
            continue
        titles = sorted(set(cands[p]))
        out.append(Suggestion("add_include", p, len(titles), titles[:3],
                              f"You rescued {len(titles)} titles containing '{p}'. Consider adding '{p}' to title_include "
                              f"and title_weak (weak: the description must still show technical evidence).",
                              plain=f"You've rescued {len(titles)} roles with '{p}' in the title. "
                                    "Let these through when the job description is technical?"))
    for kind, code in (("narrow_exclude", "TITLE_EXCLUDED"), ("relax_technical", "NOT_TECHNICAL")):
        by_phrase: dict[str, list[str]] = {}
        for r in rows:
            if r["code"] == code and r["phrase"]:
                by_phrase.setdefault(r["phrase"].lower(), []).append(r["title"])
        for phrase, titles in sorted(by_phrase.items()):
            if len(titles) < min_count:
                continue
            if kind == "narrow_exclude":
                text = (f"You rescued {len(titles)} titles excluded by '{phrase}'. Consider narrowing or removing "
                        f"'{phrase}' in title_exclude.")
            elif criteria is not None and phrase in {t.lower() for t in criteria.nontech_family}:
                text = (f"You rescued {len(titles)} titles rejected as the non-technical family '{phrase}'. "
                        f"Consider removing '{phrase}' from nontech_family.")
            else:
                text = (f"You rescued {len(titles)} titles rejected as not technical on '{phrase}'. Consider moving "
                        f"'{phrase}' to title_strong, or lowering evidence_min.")
            out.append(Suggestion(kind, phrase, len(titles), sorted(set(titles))[:3], text))
    out.sort(key=lambda s: (-s.count, s.kind, s.term))
    return out
