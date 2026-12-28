"""Skills taxonomy and extraction for the Insights page. Free: no LLM, no network.

``config/skills.toml`` lists canonical skills with aliases. Text is matched with word-boundary regexes (the same
boundary style as scoring/prescore.py, so "c" never matches "c++" and "java" never matches "javascript").
Ambiguous words (Go, R, C, Rust ...) match only with exact capitalisation plus a context word nearby.

``refresh`` rewrites ``skills``, ``skill_aliases``, ``job_skills`` and ``profile_skills`` in one transaction, so a
re-run gives the same rows. Pseudo-skills ``x:degree`` / ``x:authorization`` / ``x:years`` live only in
``job_skills`` (never in ``skills``): they are the dealbreakers the page lists apart.
"""

from __future__ import annotations

import hashlib
import json
import re
import threading
import tomllib
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from .db import Database

RESUME_KEY = "skills_resume_found"  # meta row: was resume text available when the tables were built
FP_KEY = "skills_fingerprint"  # meta row: what the tables were built from
_lock = threading.Lock()
META_ID = "_meta"  # a row in `skills` (category 'meta') holding the time of the last refresh
DEALBREAKERS = {"x:degree": "Degree", "x:authorization": "Work authorization", "x:years": "Years of experience"}
JOB_STAGES = ("passed_filter", "scored", "shortlisted")
_WINDOW = 70
_BOUND_L = r"(?<![\w+#])"
_BOUND_R = r"(?![\w+#])"

_DEGREE = re.compile(r"\b(?:bachelor|master'?s|ph\.?d|doctorate|undergraduate degree|university degree|college degree|"
                     r"degree in|b\.?sc|b\.?eng|m\.?sc|diploma)", re.I)
_AUTH = re.compile(r"\b(?:authori[sz]ed to work|work authori[sz]ation|legally authori[sz]ed|eligible to work|right to work|"
                   r"work permit|sponsorship|visa|citizen|permanent resident|security clearance|clearance)\b", re.I)
_YEARS = re.compile(r"\b\d{1,2}\s*\+?\s*(?:-\s*\d{1,2}\s*)?(?:years|yrs)\b", re.I)

_REQ_HEAD = re.compile(r"(?i)^(?:#+\s*)?(?:basic |minimum |required |key |core |preferred |desired )?"
                       r"(?:requirements?|qualifications?|what you.ll need|what we.re looking for|skills|must.haves?|"
                       r"you have|about you|who you are|nice to have|bonus|preferred|skills we are looking for|"
                       r"what you bring|your background)\b")
_OTHER_HEAD = re.compile(r"(?i)^(?:#+\s*)?(?:key )?(?:responsibilities|what you.ll do|the role|about us|about the|benefits|"
                         r"perks|compensation|why join|why you.ll|our culture|equal opportunity|how to apply|"
                         r"what we offer|the team|who we are|overview)\b")
_OPTIONAL = re.compile(r"(?i)preferred|nice to have|bonus|desired|asset")


@dataclass
class Skill:
    id: str
    name: str
    category: str
    aliases: list[str] = field(default_factory=list)


def _trie_regex(words: list[str]) -> str:
    """One regex for many words with shared prefixes factored out (a flat alternation is ~30x slower)."""
    trie: dict = {}
    for w in words:
        node = trie
        for ch in w:
            node = node.setdefault(ch, {})
        node[""] = {}

    def build(node: dict) -> str:
        end = "" in node
        parts = [re.escape(ch) + build(sub) for ch, sub in sorted(node.items()) if ch]
        if not parts:
            return ""
        body = parts[0] if len(parts) == 1 else "(?:" + "|".join(parts) + ")"
        return f"(?:{body})?" if end else body

    return build(trie)


class Taxonomy:
    def __init__(self, data: dict):
        self.skills: dict[str, Skill] = {}
        self.generic: set[str] = {s["id"] for s in data.get("skills", []) if s.get("generic")}
        self._plain: dict[str, str] = {}  # lowercase alias -> skill id
        self._cs: dict[str, tuple[str, re.Pattern | None, re.Pattern | None]] = {}  # exact alias -> (id, ctx, nb)
        for s in data.get("skills", []):
            sk = Skill(s["id"], s["name"], s.get("cat", "tool"), [a.lower() for a in s.get("aliases", [])])
            if not s.get("noname"):
                sk.aliases.append(s["name"].lower())
            self.skills[sk.id] = sk
            for a in sk.aliases:
                self._plain.setdefault(a, sk.id)
            ctx = nb = None
            if s.get("ctx"):
                ctx = re.compile(r"(?<![\w+#])(?:" + "|".join(re.escape(w) for w in s["ctx"]) + ")")
            if s.get("nb"):
                nb = re.compile(r"\s*(?:" + "|".join(re.escape(w) + (r"\b" if w[-1].isalnum() else "") for w in s["nb"]) + ")", re.I)
            for a in s.get("cs", []):
                self._cs[a] = (sk.id, ctx, nb)
        alts = sorted(set(self._plain) | {a.lower() for a in self._cs}, key=lambda x: (-len(x), x))
        self._rx = re.compile(_BOUND_L + "(?:" + _trie_regex(alts) + ")" + _BOUND_R, re.I) if alts else None
        self.families = [(f["name"], [re.compile(r"(?<![\w+#])" + re.escape(w) + _BOUND_R, re.I) for w in f["words"]])
                         for f in data.get("family", [])]

    def match(self, text: str, *, trusted: bool = False) -> set[str]:
        """Skill ids found in ``text``. ``trusted`` = a short owner-written item: ambiguous words need no context."""
        out: set[str] = set()
        if not self._rx or not text:
            return out
        low = text.lower()
        for m in self._rx.finditer(text):
            raw = m.group(0)
            sid = self._plain.get(raw.lower())
            if sid:
                out.add(sid)
                continue
            rule = self._cs.get(raw)
            if rule is None:
                continue  # right word, wrong capitalisation ("go to", "rust" the verb)
            sid, ctx, nb = rule
            if nb is not None and nb.match(text, m.end()):
                continue
            if not trusted and ctx is not None and not ctx.search(low, max(0, m.start() - _WINDOW), m.end() + _WINDOW):
                continue
            out.add(sid)
        return out

    def family(self, title: str) -> str:
        for name, pats in self.families:
            if any(p.search(title or "") for p in pats):
                return name
        return "Other"


def load_taxonomy(path: Path | None = None) -> Taxonomy:
    path = path or Path(__file__).resolve().parents[2] / "config" / "skills.toml"
    with open(path, "rb") as f:
        return Taxonomy(tomllib.load(f))


_default: Taxonomy | None = None


def default_taxonomy() -> Taxonomy:
    global _default
    if _default is None:
        _default = load_taxonomy()
    return _default


def taxonomy_for(settings) -> Taxonomy:
    p = settings.path("config/skills.toml")
    return load_taxonomy(p if p.exists() else None)


def dealbreakers_in(text: str) -> set[str]:
    out = set()
    if _DEGREE.search(text):
        out.add("x:degree")
    if _AUTH.search(text):
        out.add("x:authorization")
    if _YEARS.search(text):
        out.add("x:years")
    return out


def split_sections(text: str) -> tuple[str, str, str]:
    """(required, optional, other) parts of a posting by its headings. ('', '', text) when no requirements heading."""
    req: list[str] = []
    opt: list[str] = []
    other: list[str] = []
    mode = other
    found = False
    for line in text.splitlines():
        s = line.strip().strip("*_:# ").strip()
        if 2 < len(s) < 70:
            if _REQ_HEAD.match(s):
                found = True
                mode = opt if _OPTIONAL.search(s) else req
                continue
            if _OTHER_HEAD.match(s):
                mode = other
                continue
        mode.append(line)
    if not found or not (req or opt):
        return "", "", text
    return "\n".join(req), "\n".join(opt), "\n".join(other)


def description_skills(tax: Taxonomy, text: str) -> dict[str, int | None]:
    """skill id -> 1 (in the required part), 0 (preferred or elsewhere on a posting with sections), None (no sections)."""
    req, opt, other = split_sections(text)
    out: dict[str, int | None] = {}
    if not req and not opt:
        for s in tax.match(text) | dealbreakers_in(text):
            out[s] = None
        return out
    for s in tax.match(other) | dealbreakers_in(other):
        out[s] = 0
    for s in tax.match(opt) | dealbreakers_in(opt):
        out[s] = 0
    for s in tax.match(req) | dealbreakers_in(req):
        out[s] = 1
    return out


_RANK = {"gap": 2, "partial": 1, "met": 0}


def requirement_skills(tax: Taxonomy, score_json: str) -> dict[str, tuple[str, int]]:
    """skill id -> (worst status among the requirements naming it, required flag) from a stored score."""
    try:
        reqs = json.loads(score_json)["assessment"]["requirements"]
    except (ValueError, KeyError, TypeError):
        return {}
    out: dict[str, tuple[str, int]] = {}
    for r in reqs or []:
        status = str(r.get("status", "")).lower()
        text = str(r.get("requirement", ""))
        if status not in _RANK or not text:
            continue
        req = 1 if r.get("required") else 0
        for sid in tax.match(text) | dealbreakers_in(text):
            old = out.get(sid)
            if old is None:
                out[sid] = (status, req)
            else:
                out[sid] = (status if _RANK[status] > _RANK[old[0]] else old[0], max(req, old[1]))
    return out


_TEX_CMD = re.compile(r"\\[a-zA-Z]+\*?")


def tex_text(tex: str) -> str:
    t = tex.replace("\\#", "#").replace("\\&", "&").replace("\\_", "_").replace("\\%", "%").replace("\\+", "+")
    t = _TEX_CMD.sub(" ", t)
    return re.sub(r"[{}\\]", " ", t)


def profile_rows(tax: Taxonomy, profile, resume_tex: str) -> list[tuple[str, str, int]]:
    """(skill id, bucket, on_resume) from the profile's [skills] buckets and bullet tags."""
    resume = tex_text(resume_tex)
    resume_hits = tax.match(resume)
    resume_low = resume.lower()
    found: dict[str, tuple[str, bool]] = {}

    def add(item: str, bucket: str) -> None:
        ids: set[str] = set()
        for part in [item] + [p for p in item.split("/") if p.strip()]:
            ids |= tax.match(part, trusted=True)
        lit = item.strip().lower()
        for sid in ids:
            on = sid in resume_hits or (len(lit) > 2 and lit in resume_low)
            prev = found.get(sid)
            if prev is None:
                found[sid] = (bucket, on)
            else:
                found[sid] = (bucket if prev[0] == "tag" else prev[0], prev[1] or on)

    for bucket, items in (getattr(profile, "skills", {}) or {}).items():
        for it in items:
            add(str(it), str(bucket))
    for e in getattr(profile, "experiences", []) or []:
        for b in e.bullets:
            for t in b.tags:
                add(str(t), "tag")
    return [(sid, b, int(on)) for sid, (b, on) in sorted(found.items())]


def has_data(db: Database) -> bool:
    return db.conn.execute("SELECT 1 FROM skills WHERE skill_id != ? LIMIT 1", (META_ID,)).fetchone() is not None


def last_refresh(db: Database) -> str:
    r = db.conn.execute("SELECT name FROM skills WHERE skill_id = ?", (META_ID,)).fetchone()
    return r["name"] if r else ""


def refresh(db: Database, settings=None, tax: Taxonomy | None = None, *, profile=None, resume_tex: str | None = None,
            now: datetime | None = None) -> dict:
    """Rebuild the four tables from the open roles, their stored scores and the profile. Returns counts."""
    tax = tax or (taxonomy_for(settings) if settings is not None else load_taxonomy())
    now = now or datetime.now(timezone.utc)
    if profile is None and settings is not None:
        try:
            from .config import load_profile
            profile = load_profile(settings)
        except Exception:  # noqa: BLE001 - no profile yet: the owner side stays empty
            profile = None
    if resume_tex is None:
        resume_tex = ""
        p = latest_resume(settings) if settings is not None else None
        if p is not None:
            try:
                resume_tex = p.read_text(errors="replace")
            except OSError:
                resume_tex = ""
    qs = ",".join("?" for _ in JOB_STAGES)
    rows = db.conn.execute(f"SELECT job_id, description_text, score_json FROM jobs WHERE is_open = 1 AND stage IN ({qs})",
                           JOB_STAGES).fetchall()
    js: list[tuple] = []
    n_desc = n_req = 0
    for r in rows:
        if (r["description_text"] or "").strip():
            n_desc += 1
            for sid, req in description_skills(tax, r["description_text"]).items():
                js.append((r["job_id"], sid, "desc", None, req))
        if r["score_json"]:
            got = requirement_skills(tax, r["score_json"])
            if got:
                n_req += 1
            for sid, (status, req) in got.items():
                js.append((r["job_id"], sid, "req", status, req))
    ps = profile_rows(tax, profile, resume_tex) if profile is not None else []
    with db.conn:
        for t in ("skills", "skill_aliases", "job_skills", "profile_skills"):
            db.conn.execute(f"DELETE FROM {t}")
        db.conn.executemany("INSERT INTO skills (skill_id, name, category) VALUES (?, ?, ?)",
                            [(s.id, s.name, s.category) for s in tax.skills.values()])
        db.conn.execute("INSERT INTO skills (skill_id, name, category) VALUES (?, ?, 'meta')", (META_ID, now.isoformat()))
        db.conn.executemany("INSERT OR IGNORE INTO skill_aliases (alias, skill_id) VALUES (?, ?)",
                            [(a, s.id) for s in tax.skills.values() for a in s.aliases])
        db.conn.executemany("INSERT INTO job_skills (job_id, skill_id, source, status, required) VALUES (?, ?, ?, ?, ?)", js)
        db.conn.executemany("INSERT INTO profile_skills (skill_id, bucket, on_resume) VALUES (?, ?, ?)", ps)
    db.set_meta(RESUME_KEY, "1" if tex_text(resume_tex or "").strip() else "0")
    db.set_meta(FP_KEY, fingerprint(db, settings))
    return {"skills": len(tax.skills), "jobs_with_text": n_desc, "jobs_with_score": n_req, "job_skill_rows": len(js),
            "profile_skills": len(ps)}


def _file_stamp(p: Path | None) -> str:
    try:
        return f"{p.stat().st_mtime_ns}" if p is not None and p.exists() else "-"
    except OSError:
        return "-"


def fingerprint(db: Database, settings=None) -> str:
    """Cheap summary of what the skills tables depend on: the open passing roles (count and newest first_seen), the
    taxonomy file and the profile and resume files. A different value means the tables are stale."""
    qs = ",".join("?" for _ in JOB_STAGES)
    r = db.conn.execute(f"SELECT COUNT(*) AS n, COALESCE(MAX(first_seen), '') AS m, "
                        f"SUM(CASE WHEN score_json != '' THEN 1 ELSE 0 END) AS s, SUM(LENGTH(description_text)) AS d FROM jobs WHERE is_open = 1 AND stage IN ({qs})",
                        JOB_STAGES).fetchone()
    tax = settings.path("config/skills.toml") if settings is not None else None
    if tax is None or not tax.exists():  # the loader falls back to the bundled file
        tax = Path(__file__).resolve().parents[2] / "config" / "skills.toml"
    prof = resume = None
    if settings is not None:
        prof, resume = settings.path(settings.paths.profile), latest_resume(settings)
    return "|".join([str(r["n"]), r["m"], str(r["s"] or 0), str(r["d"] or 0), _file_stamp(tax), _file_stamp(prof), _file_stamp(resume)])


def is_stale(db: Database, settings=None) -> bool:
    return db.get_meta(FP_KEY) != fingerprint(db, settings)


def ensure_fresh(db: Database, settings=None) -> bool:
    """Rebuild the tables only when the fingerprint changed (about a second, once per change). True if it rebuilt."""
    if not is_stale(db, settings):
        return False
    with _lock:
        if not is_stale(db, settings):
            return False
        refresh(db, settings)
        return True


def latest_resume(settings) -> Path | None:
    """The most recent tailored resume (resume.tex, .md or .txt in an application packet). The layout template is not one."""
    try:
        root = settings.path(settings.paths.packets_dir)
    except Exception:  # noqa: BLE001
        return None
    best, best_t = None, -1.0
    try:
        for p in root.glob("*/resume.*") if root.is_dir() else ():
            if p.suffix.lower() in (".tex", ".md", ".txt"):
                t = p.stat().st_mtime
                if t > best_t:
                    best, best_t = p, t
        if best is None and root.is_dir():
            for p in root.glob("*/*/resume.*"):
                if p.suffix.lower() in (".tex", ".md", ".txt") and p.stat().st_mtime > best_t:
                    best, best_t = p, p.stat().st_mtime
    except OSError:
        return None
    return best


def resume_found(db: Database) -> bool:
    return db.get_meta(RESUME_KEY) == "1"
