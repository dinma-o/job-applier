"""One row per company: duplicate and wrong-link check for the company sheet.

Two keys are compared across rows:

* name key: lowercase, parenthesised text and punctuation dropped, stop words (canada, inc, ltd, ...) dropped.
  Every Company name and every 'Also Known As' alias maps to its row. Two rows whose keys collide are a
  *duplicate group* (blocks import).
* board key: for ATS hosts the key includes the tenant/slug, so two companies on one platform never collide;
  for company-owned sites it is the host without www./careers./jobs.. Two rows on one ATS board are
  *same_board* (a warning; silent when Link Notes marks an intentional parent board). Two rows on one
  company-owned host are a *shared_link* warning (probable wrong link; never blocks).

Pure functions on plain rows; the sheet is read here with its raw headers (sync.py drops 'Also Known As').
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from . import csvio, xlsx
from .safety import unescape_cell

STOP_WORDS = frozenset({
    "canada", "canadian", "inc", "ltd", "limited", "corp", "corporation", "co", "company", "technologies",
    "technology", "group", "the", "of", "llc", "lp", "plc", "holdings",
})

# Hosts that carry many unrelated pages/tenants without a slug in the host: never a shared-link warning.
ALLOWED_SHARED_HOSTS = frozenset({"canada.ca", "jobs.gc.ca", "gc.ca", "emploisfp-psjobs.cfp-psc.gc.ca", "gov.on.ca",
                                  "ontario.ca", "alberta.ca", "gov.bc.ca", "gov.mb.ca", "gov.sk.ca", "gov.ns.ca",
                                  "quebec.ca", "gnb.ca", "gov.nl.ca"})
_STRIP_PREFIXES = ("www.", "careers.", "career.", "jobs.")
_LOCALE = re.compile(r"^[a-z]{2}([-_][a-z]{2})?$", re.I)
_PARENT = re.compile(r"parent\b[^.|;]{0,60}\bboard|parent[- ]board", re.I)


def name_key(name: str) -> str:
    s = re.sub(r"\([^)]*\)", " ", name.lower())
    s = re.sub(r"[^a-z0-9]+", " ", s)
    return " ".join(w for w in s.split() if w not in STOP_WORDS)


def split_aliases(text: str) -> list[str]:
    return [a.strip() for a in re.split(r"[;\n]", text or "") if a.strip()]


def _segments(path: str) -> list[str]:
    return [p for p in path.split("/") if p]


def _after_locale(segs: list[str]) -> list[str]:
    return segs[1:] if segs and _LOCALE.match(segs[0]) else segs


def board_key(url: str) -> tuple[str, bool]:
    """(key, is_ats). ATS keys carry the tenant/slug; company-owned keys are the bare host (is_ats False)."""
    u = urlparse(url if "://" in url else "https://" + url) if url else None
    host = (u.hostname or "").lower() if u else ""
    if not host:
        return "", False
    segs = _segments(u.path)
    q = parse_qs(u.query)
    labels = host.split(".")
    reg = ".".join(labels[-2:])

    def ats(kind: str, *parts: str) -> tuple[str, bool]:
        parts = [p.lower() for p in parts if p]
        return (f"{kind}:" + "/".join(parts), True) if parts else ("", False)

    if reg == "greenhouse.io":
        if segs[:2] == ["embed", "job_board"] or segs[:1] == ["embed"]:
            return ats("greenhouse", (q.get("for") or [""])[0])
        return ats("greenhouse", segs[0] if segs else "")
    if reg == "lever.co":
        return ats("lever", segs[0] if segs else "")
    if reg == "ashbyhq.com":
        return ats("ashby", segs[0] if segs else "")
    if reg == "smartrecruiters.com":
        return ats("smartrecruiters", segs[0] if segs else "")
    if reg == "workable.com":
        return ats("workable", segs[0] if segs else "")
    if reg == "myworkdayjobs.com":
        rest = _after_locale(segs)
        return ats("workday", labels[0], rest[0] if rest else "")
    if reg == "myworkdaysite.com":
        rest = [s for s in _after_locale(segs) if s.lower() != "recruiting"]
        return ats("workday", "/".join(rest[:2]))
    if reg == "icims.com":
        return ats("icims", host)
    if reg == "jobvite.com":
        return ats("jobvite", segs[0] if segs else "")
    if reg == "dayforcehcm.com":
        rest = _after_locale(segs)
        return ats("dayforce", rest[0] if rest else "")
    if reg == "bamboohr.com" and len(labels) > 2:
        return ats("bamboohr", labels[0])
    if reg == "rippling.com" and host.startswith("ats."):
        rest = _after_locale(segs)
        return ats("rippling", rest[0] if rest else "")
    if reg == "rippling-ats.com" and len(labels) > 2:
        return ats("rippling", labels[0])
    if reg == "pinpointhq.com" and len(labels) > 2:
        return ats("pinpoint", labels[0])
    if reg == "eightfold.ai" and len(labels) > 2:
        return ats("eightfold", labels[0])
    if reg == "oraclecloud.com":
        site = ""
        if "sites" in segs and segs.index("sites") + 1 < len(segs):
            site = segs[segs.index("sites") + 1]
        return ats("oraclecloud", host, site)
    if reg == "successfactors.com" or reg == "successfactors.eu":
        return ats("successfactors", (q.get("company") or [""])[0] or host)
    if reg == "ultipro.com" or reg == "ultipro.ca":
        return ats("ultipro", segs[0] if segs else "")
    if reg == "collage.co":
        rest = segs[1:] if segs[:1] == ["jobs"] else segs
        return ats("collage", rest[0] if rest else "")
    if reg == "taleo.net":
        site = segs[segs.index("careersection") + 1] if "careersection" in segs and segs.index("careersection") + 1 < len(segs) else ""
        return ats("taleo", host, site)
    h = host
    for p in _STRIP_PREFIXES:
        if h.startswith(p) and h.count(".") > 1:
            h = h[len(p):]
    return h, False


@dataclass
class Entry:
    row: int  # sheet row number (header is row 1)
    name: str
    url: str
    aliases: list[str]
    link_notes: str = ""
    active: str = ""


@dataclass
class Finding:
    group_id: int
    kind: str  # duplicate | same_board | shared_link
    rows: list[Entry]
    key: str
    suggestion: str

    @property
    def blocking(self) -> bool:
        # Owner rule (2026-12-22): one row per company. A shared ATS board is a duplicate and blocks import unless the
        # row is marked as a parent board ("parent board" in Link Notes, handled when findings are built). A shared
        # company-owned website only warns: it usually means a wrong link, not a second copy of the company.
        return self.kind in ("duplicate", "same_board")


@dataclass
class CheckReport:
    findings: list[Finding] = field(default_factory=list)
    entries: list[Entry] = field(default_factory=list)

    @property
    def duplicates(self) -> list[Finding]:
        return [f for f in self.findings if f.blocking]

    @property
    def warnings(self) -> list[Finding]:
        return [f for f in self.findings if not f.blocking]

    def lines(self) -> list[str]:
        out = [f"Company list check: {len(self.entries)} rows, {len(self.duplicates)} duplicate group(s), "
               f"{len(self.warnings)} shared-link warning(s)"]
        for f in self.findings:
            label = {"duplicate": "DUPLICATE", "same_board": "warning: same board", "shared_link": "warning: shared link"}[f.kind]
            out.append(f"  [{label}] key {f.key!r}")
            for e in f.rows:
                out.append(f"      row {e.row}: {e.name}  {e.url}")
            out.append(f"      fix: {f.suggestion}")
        return out


def _read_raw(path: Path) -> list[dict[str, str]]:
    if path.suffix.lower() == ".csv":
        return [{k.strip().lower(): unescape_cell(v).strip() for k, v in r.items()} for r in csvio.read_csv_dicts(path)]
    sheets = xlsx.read_xlsx(path)
    if not sheets:
        return []
    rows = sheets.get("Companies") or next((r for n, r in sheets.items() if n.lower() == "companies"), None) \
        or next(iter(sheets.values()))
    if not rows:
        return []
    head = [c.value.strip().lower() for c in rows[0]]
    out = []
    for cells in rows[1:]:
        d = {h: unescape_cell(cells[i].value).strip() for i, h in enumerate(head) if h and i < len(cells)}
        for i, h in enumerate(head):
            if h in ("careers url", "official careers page") and i < len(cells) and not d.get(h) and cells[i].hyperlink:
                d[h] = cells[i].hyperlink
        out.append(d)
    return out


def read_entries(path: str | Path) -> list[Entry]:
    entries: list[Entry] = []
    for i, r in enumerate(_read_raw(Path(path)), start=2):
        name = r.get("company") or r.get("name") or r.get("company name") or ""
        if not name:
            continue
        url = r.get("careers url") or r.get("official careers page") or r.get("careers_url") or r.get("link") or ""
        entries.append(Entry(row=i, name=name, url=url, aliases=split_aliases(r.get("also known as", "")),
                             link_notes=r.get("link notes", ""), active=r.get("active", "")))
    return entries


def _row_keys(e: Entry) -> set[str]:
    return {k for k in (name_key(n) for n in [e.name, *e.aliases]) if k}


def check_entries(entries: list[Entry]) -> CheckReport:
    report = CheckReport(entries=entries)
    parent = list(range(len(entries)))

    def find(i: int) -> int:
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    owners: dict[str, list[int]] = {}
    for i, e in enumerate(entries):
        for k in _row_keys(e):
            owners.setdefault(k, []).append(i)
    key_of_group: dict[int, str] = {}
    for k, idx in owners.items():
        if len(idx) > 1:
            for j in idx[1:]:
                parent[find(j)] = find(idx[0])
            key_of_group.setdefault(find(idx[0]), k)
    groups: dict[int, list[int]] = {}
    for i in range(len(entries)):
        groups.setdefault(find(i), []).append(i)

    gid = 0
    in_dup: dict[int, int] = {}
    for root, idx in sorted(groups.items(), key=lambda kv: min(kv[1])):
        if len(idx) < 2:
            continue
        gid += 1
        rows = [entries[i] for i in idx]
        keep = rows[0]
        # Prefer the row that already carries the others as aliases, else the first.
        others = [r.name for r in rows[1:]]
        key = next((k for k, v in owners.items() if len(v) > 1 and set(v) <= set(idx)), key_of_group.get(root, ""))
        report.findings.append(Finding(gid, "duplicate", rows, key,
                                       f"merge into {keep.name!r} (row {keep.row}); add {', '.join(repr(n) for n in others)} "
                                       f"to Also Known As; delete the other row(s)"))
        for i in idx:
            in_dup[i] = root

    boards: dict[str, list[int]] = {}
    ats_keys: dict[str, bool] = {}
    for i, e in enumerate(entries):
        k, is_ats = board_key(e.url)
        if not k:
            continue
        if not is_ats and (k in ALLOWED_SHARED_HOSTS or any(k.endswith("." + h) for h in ALLOWED_SHARED_HOSTS)):
            u = urlparse(e.url)
            k = k + u.path.rstrip("/")  # pages of a many-purpose host differ by path
        boards.setdefault(k, []).append(i)
        ats_keys[k] = is_ats
    for k, idx in boards.items():
        if len(idx) < 2:
            continue
        if len({in_dup.get(i, -1 - i) for i in idx}) == 1:
            continue  # already reported as one duplicate group
        rows = [entries[i] for i in idx]
        if ats_keys[k]:
            if any(_PARENT.search(e.link_notes) for e in rows):
                continue  # owner marked it an intentional parent board
            gid += 1
            report.findings.append(Finding(gid, "same_board", rows, k,
                                           "two rows point at one careers board: merge them (add the other name to Also Known As) "
                                           "or, if one is a subsidiary filtered from the parent board, put 'parent board' in its Link Notes"))
        else:
            gid += 1
            report.findings.append(Finding(gid, "shared_link", rows, k,
                                           "different companies share one company website: check each row has its own careers link"))
    return report


def check_file(path: str | Path) -> CheckReport:
    return check_entries(read_entries(path))


CHECK_HEADER = ["group_id", "kind", "company", "careers_url", "key", "suggestion"]


def write_report(report: CheckReport, path: Path) -> None:
    rows = [[f.group_id, f.kind, e.name, e.url, f.key, f.suggestion] for f in report.findings for e in f.rows]
    csvio.write_csv(path, CHECK_HEADER, rows)


def summary_counts(path: Path) -> tuple[int, int]:
    """(blocking groups, shared-link warnings) from a written company_check.csv; (0, 0) if absent/unreadable."""
    try:
        rows = csvio.read_csv_dicts(path)
    except (OSError, ValueError, UnicodeError):
        return 0, 0
    dup = {r.get("group_id") for r in rows if r.get("kind") == "duplicate"}
    warn = {r.get("group_id") for r in rows if r.get("kind") in ("same_board", "shared_link")}
    return len(dup), len(warn)


# ------------------------------------------------------------------------------- database side

def deactivate_renamed(db, entries: list[Entry], slugify) -> list[tuple[str, str]]:
    """Active DB companies that are not in the sheet but whose name key now belongs to a sheet row (a rename or a
    merge into Also Known As) are deactivated. Returns (old name, sheet row name)."""
    from dataclasses import replace

    sheet_ids = {slugify(e.name) for e in entries}
    key_owner: dict[str, Entry] = {}
    for e in entries:
        for k in _row_keys(e):
            key_owner.setdefault(k, e)
    done: list[tuple[str, str]] = []
    for c in db.list_companies(active_only=True):
        if c.company_id in sheet_ids:
            continue
        owner = key_owner.get(name_key(c.name))
        if owner is not None:
            db.upsert_company(replace(c, active=False))
            done.append((c.name, owner.name))
    return done


def db_name_collisions(db) -> list[list[str]]:
    """Groups of active DB company names that share a name key (should be empty after an import)."""
    by: dict[str, list[str]] = {}
    for c in db.list_companies(active_only=True):
        k = name_key(c.name)
        if k:
            by.setdefault(k, []).append(c.name)
    return [v for v in by.values() if len(v) > 1]
