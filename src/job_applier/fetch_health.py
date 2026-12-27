"""Fetch health: which companies read 0 jobs although they should have some. MAINTENANCE information only.

Pure, read-only analysis of the ``fetch_runs`` history (no network, no writes). It exists because an empty board that
is "believed" after the suspect-zero limit, or a site that never produced a job, is otherwise invisible: the owner
missed real postings that way. The result feeds ``./run health``, the run summary record and the log, and the board
repair candidate selection. It is never shown to the owner: no banner, digest or notification reads it, and
bot-blocked sites (learned silently, see ``Database.learn_bot_blocked``) only appear in the neutral
``learned: browser`` system bucket.

States (first match wins), over the reads of a company, newest last. A *read* is a run that reached the board:
``ok`` runs, plus suspect-zero runs (recorded not-ok, but the board answered with 0). Offline runs are ignored.
  failing    the last FAIL_RUNS non-offline runs all failed (errors, not empty boards)
  went_quiet the board had jobs in an earlier read (history max > 0) and the last QUIET_RUNS reads were all 0
             (this includes runs 'believed' after the suspect-zero limit)
  never_read at least NEVER_RUNS non-offline runs, and not one of them ever read a job
  thin       a big board shrank: the last THIN_RUNS reads all stay below THIN_RATIO of the history max (max >=
             THIN_MIN_MAX); or a browser-rendered site of a large employer reads only 1..BROWSER_THIN_MAX jobs
  unchecked  no run at all yet
  ok         anything else
``expected`` = the company should have jobs: history max > 0, size Large/Enterprise/Established, or priority P1.
"""

from __future__ import annotations

import json
import sqlite3
from collections import Counter
from dataclasses import asdict, dataclass

from .db import SUSPECT_ZERO
from .models import FETCH_MODE_KEY, LinkStatus
from .netcheck import is_outage_error

FAIL_RUNS = 3
QUIET_RUNS = 3
NEVER_RUNS = 5
THIN_RUNS = 3
THIN_RATIO = 0.2
THIN_MIN_MAX = 20
BROWSER_THIN_MAX = 5
HISTORY = 60  # runs looked at per company

WENT_QUIET, NEVER_READ, THIN, FAILING, UNCHECKED, OK = "went_quiet", "never_read", "thin", "failing", "unchecked", "ok"
STATES = (WENT_QUIET, NEVER_READ, THIN, FAILING, UNCHECKED, OK)
WORST_FIRST = (WENT_QUIET, NEVER_READ, THIN, FAILING, UNCHECKED, OK)
PROBLEM_STATES = (WENT_QUIET, NEVER_READ, THIN)  # the ones about reading too little (failing has its own reporting)
LEARNED_BROWSER = "learned: browser"
_LARGE_SIZES = ("large", "enterprise", "established")


@dataclass
class CompanyHealth:
    company_id: str
    name: str
    system: str
    state: str
    expected: bool
    large: bool
    priority: str
    size: str
    runs: int
    history_max: int
    last_reads: list[int]  # newest last, at most THIN_RUNS..QUIET_RUNS worth


def is_large(size: str) -> bool:
    s = (size or "").strip().lower()
    return any(s.startswith(k) for k in _LARGE_SIZES)


def system_of(ats_type: str, config: dict, link_status: str = "") -> str:
    """Job system label: the ATS, the vendor host for 'other' sites (rmkcdn.successfactors.com -> successfactors),
    or 'learned: browser' for a site learned to refuse plain HTTP."""
    if link_status == LinkStatus.BOT_BLOCKED.value:
        return LEARNED_BROWSER
    t = (ats_type or "unknown").lower()
    host = str(config.get("host") or "").strip().lower()
    if t in ("other_ats", "unknown", "none") and host:
        labels = [x for x in host.split(".") if x]
        return labels[-2] if len(labels) >= 2 else host
    if str(config.get(FETCH_MODE_KEY, "")) == "browser" and t in ("other_ats", "unknown", "none"):
        return "browser"
    return t


def _reads_and_failures(rows: list[sqlite3.Row]) -> tuple[list[int], list[bool], int]:
    """rows oldest first -> (reads, per-run failed flags, number of non-offline runs)."""
    reads: list[int] = []
    failed: list[bool] = []
    n = 0
    for r in rows:
        err = str(r["error"] or "")
        if is_outage_error(err):
            continue
        n += 1
        if r["ok"]:
            reads.append(int(r["job_count"]))
            failed.append(False)
        elif err.startswith(SUSPECT_ZERO):
            reads.append(0)
            failed.append(False)
        else:
            failed.append(True)
    return reads, failed, n


def classify(reads: list[int], failed: list[bool], n_runs: int, *, browser: bool, large: bool) -> tuple[str, int]:
    """(state, history max) from one company's run history (pure; see the module docstring)."""
    hmax = max(reads, default=0)
    if n_runs == 0:
        return UNCHECKED, 0
    if len(failed) >= FAIL_RUNS and all(failed[-FAIL_RUNS:]):
        return FAILING, hmax
    if hmax > 0 and len(reads) >= QUIET_RUNS and not any(reads[-QUIET_RUNS:]):
        return WENT_QUIET, hmax
    if hmax == 0 and n_runs >= NEVER_RUNS and reads:
        return NEVER_READ, 0
    if hmax >= THIN_MIN_MAX and len(reads) >= THIN_RUNS and all(0 < x < hmax * THIN_RATIO for x in reads[-THIN_RUNS:]):
        return THIN, hmax
    if browser and large and reads and 0 < reads[-1] <= BROWSER_THIN_MAX:
        return THIN, hmax
    return OK, hmax


def analyse(db) -> list[CompanyHealth]:
    """One verdict per active company, from stored data only."""
    out: list[CompanyHealth] = []
    for c in db.list_companies(active_only=True):
        rows = db.conn.execute(
            "SELECT ok, job_count, error FROM (SELECT id, ok, job_count, error FROM fetch_runs WHERE company_id = ? "
            "ORDER BY id DESC LIMIT ?) ORDER BY id", (c.company_id, HISTORY)).fetchall()
        reads, failed, n = _reads_and_failures(rows)
        browser = str((c.ats_config or {}).get(FETCH_MODE_KEY, "")) == "browser"
        large = is_large(c.size)
        state, hmax = classify(reads, failed, n, browser=browser, large=large)
        expected = hmax > 0 or large or c.priority.strip().upper() == "P1"
        out.append(CompanyHealth(c.company_id, c.name, system_of(c.ats_type.value, c.ats_config or {}, c.link_status.value),
                                 state, expected, large, c.priority, c.size, n, hmax, reads[-QUIET_RUNS:]))
    return out


def counts(items: list[CompanyHealth]) -> dict[str, int]:
    c = Counter(i.state for i in items)
    return {s: c.get(s, 0) for s in STATES}


def by_system(items: list[CompanyHealth]) -> dict[str, dict[str, int]]:
    """{system: {state: n}}, systems ordered by how many problem companies they have (worst first)."""
    table: dict[str, Counter] = {}
    for i in items:
        table.setdefault(i.system, Counter())[i.state] += 1
    order = sorted(table, key=lambda s: (-sum(table[s].get(x, 0) for x in PROBLEM_STATES), s))
    return {s: {st: table[s].get(st, 0) for st in STATES if table[s].get(st, 0)} for s in order}


def flagged_ids(items: list[CompanyHealth]) -> set[str]:
    """Companies that should have jobs but read none (went_quiet, or never_read of a large employer)."""
    return {i.company_id for i in items if i.state == WENT_QUIET or (i.state == NEVER_READ and i.large)}


def summary(items: list[CompanyHealth]) -> dict:
    """Small dict for the run summary record: counts only, no names beyond a short list of ids."""
    return {"counts": counts(items), "expected_empty": sum(1 for i in items if i.state in (WENT_QUIET, NEVER_READ) and i.expected)}


def health_for_db(db) -> dict:
    try:
        return summary(analyse(db))
    except Exception:  # noqa: BLE001 - maintenance info must never break a run
        return {}


def format_report(items: list[CompanyHealth], *, verbose: bool = False) -> str:
    lines = ["Fetch health (maintenance; from stored data, no network)", ""]
    total = counts(items)
    lines.append("Totals: " + ", ".join(f"{s} {total[s]}" for s in WORST_FIRST))
    lines.append("")
    lines.append("By job system (problem states first):")
    for system, st in by_system(items).items():
        parts = [f"{n} {s}" for s in WORST_FIRST if (n := st.get(s, 0))]
        lines.append(f"  {system}: " + ", ".join(parts))
    if verbose:
        for s in PROBLEM_STATES:
            rows = [i for i in items if i.state == s]
            if rows:
                lines += ["", f"{s} ({len(rows)}):"]
                for i in sorted(rows, key=lambda i: (not i.expected, i.system, i.name.lower())):
                    lines.append(f"  {i.company_id} [{i.system}] max {i.history_max}, last {i.last_reads}, "
                                 f"{i.size or '-'} {i.priority or '-'}{'' if i.expected else ' (not expected)'}")
    return "\n".join(lines)


def to_json(items: list[CompanyHealth]) -> str:
    return json.dumps({"counts": counts(items), "by_system": by_system(items), "companies": [asdict(i) for i in items]},
                      indent=2)
