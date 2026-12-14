"""Match mail events to tracked jobs. Pure functions."""
from __future__ import annotations

import difflib
import re

THRESHOLD = 0.75
_SUFFIX = {"inc", "llc", "ltd", "corp", "corporation", "co", "company", "gmbh", "plc", "limited"}


def normalise_company(name: str, aliases: dict[str, str] | None = None) -> str:
    s = re.sub(r"[^a-z0-9 ]", " ", (name or "").lower().replace("&", " and "))
    toks = [t for t in s.split() if t not in _SUFFIX]
    n = " ".join(toks)
    if aliases:
        amap = {normalise_company(k): normalise_company(v) for k, v in aliases.items()}
        n = amap.get(n, n)
    return n


def role_similarity(a: str, b: str) -> float:
    ta = " ".join(sorted(re.sub(r"[^a-z0-9 ]", " ", (a or "").lower()).split()))
    tb = " ".join(sorted(re.sub(r"[^a-z0-9 ]", " ", (b or "").lower()).split()))
    if not ta or not tb:
        return 0.0
    return difflib.SequenceMatcher(None, ta, tb).ratio()


def _res(result, job_id=None, conf=0.0, level=None, cands=()):
    return {"result": result, "job_id": job_id, "confidence": round(conf, 2), "level": level,
            "candidates": list(cands)}


def match(company: str, role: str, jobs: list[dict], aliases: dict[str, str] | None = None) -> dict:
    """jobs: [{'job_id','company','title'}]. Returns result match|ambiguous|none."""
    nc = normalise_company(company, aliases)
    if not nc:
        return _res("none")
    same = [j for j in jobs if normalise_company(j.get("company", ""), aliases) == nc]
    if not same:
        return _res("none")
    if not role:
        if len(same) == 1:
            return _res("match", same[0]["job_id"], 0.6, "company")
        return _res("ambiguous", None, 0.5, "company", [j["job_id"] for j in same])
    scored = sorted(((role_similarity(role, j.get("title", "")), j["job_id"]) for j in same), reverse=True)
    best, bid = scored[0]
    close = [jid for s, jid in scored if s >= THRESHOLD and best - s < 0.05]
    if best >= THRESHOLD and len(close) == 1:
        return _res("match", bid, best, "role")
    if best >= THRESHOLD:
        return _res("ambiguous", None, best, "role", close)
    if len(same) == 1:
        return _res("match", same[0]["job_id"], 0.5, "company")  # company-level only
    return _res("ambiguous", None, best, "company", [jid for _, jid in scored])
