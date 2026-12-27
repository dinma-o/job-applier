"""Plain-words reasons for the UI and alerts. Maps the internal hand-off / queue reason (and, only to count
questions, the internal message) to a short sentence. Raw page titles, URLs, button lists and selectors are
never shown: the input text is read, not echoed."""

from __future__ import annotations

import re
import unicodedata

_CTRL = re.compile(r"[\x00-\x1f\x7f]")
_URL = re.compile(r"(?i)\b(?:https?://|www\.)\S+")
_CREATE = re.compile(r"create[- ](an? |your |the )?account|sign up|register", re.I)


def clean_company(name: str) -> str:
    t = _URL.sub("", _CTRL.sub(" ", str(name or "")))
    t = " ".join(t.split())[:60]
    return "the employer" if t.lower() in ("", "it", "them", "the company") else t


def fix_pronoun(text: str, company: str) -> str:
    """A stored message that ends 'for it' / 'at it' (company name was missing when it was written) gets the name."""
    return re.sub(r"\b(for|at|to|on) it\s*$", lambda m: f"{m.group(1)} {clean_company(company)}", text or "", flags=re.I)


_ATS = {"smartrecruiters": "SmartRecruiters", "workday": "Workday", "greenhouse": "Greenhouse", "lever": "Lever",
        "ashby": "Ashby", "workable": "Workable", "browser": "Company site", "jsonld": "Company site"}


def ats_name(source: str) -> str:
    s = (source or "").strip().lower()
    return _ATS.get(s, "Company site" if not s else s.title())


_PROV = {"alberta": "AB", "british columbia": "BC", "manitoba": "MB", "new brunswick": "NB",
         "newfoundland and labrador": "NL", "newfoundland": "NL", "nova scotia": "NS", "northwest territories": "NT",
         "nunavut": "NU", "ontario": "ON", "prince edward island": "PE", "quebec": "QC", "saskatchewan": "SK",
         "yukon": "YT"}
_PCODES = set(_PROV.values())
_CA = {"canada", "can", "ca"}


def _fold(t: str) -> str:
    return "".join(c for c in unicodedata.normalize("NFD", t) if not unicodedata.combining(c)).strip().lower()


_TAIL = re.compile(r"^(.+?)\s+(%s)(?:\s+(?:canada|can))?$" % "|".join(sorted(_PROV, key=len, reverse=True)), re.I)


def _one_place(place: str) -> str:
    if "," not in place:
        m = _TAIL.match(_fold(place))
        if m:
            place = place[: len(m.group(1))] + ", " + m.group(2)
    parts = [p.strip() for p in place.split(",") if p.strip()]
    if not parts:
        return ""
    canada = False
    if len(parts) > 1 and _fold(parts[-1]) in _CA:
        parts.pop()
        canada = True
    elif len(parts) == 1 and _fold(parts[0]) in ("canada", "can"):
        return "Canada"
    head = parts[0]
    if _fold(head) == "remote":
        rest = [p for p in parts[1:]]
        if canada or any(_fold(p) in _CA or _fold(p) in _PROV or p.upper() in _PCODES for p in rest):
            return "Remote (Canada)"
        return f"Remote ({rest[0]})" if rest else "Remote"
    for p in parts[1:]:
        code = _PROV.get(_fold(p)) or (p.upper() if p.upper() in _PCODES and canada else None) or \
            (p.upper() if p.upper() in _PCODES and len(p) == 2 and p.isupper() else None)
        if code:
            return f"{head}, {code}"
    return f"{head}, {parts[1]}" if len(parts) > 1 else head


def short_location(location: str) -> str:
    """Row-sized place: first place as 'City, PR', 'Remote (Canada)', and ' +N' for further distinct places."""
    places = [x for x in re.split(r"\s*(?:;|\||\bor\b)\s*", location or "") if x.strip()]
    seen: list[str] = []
    for p in places:
        s = _one_place(p)
        if s and s not in seen:
            seen.append(s)
    if not seen:
        return ""
    return seen[0] + (f" +{len(seen) - 1}" if len(seen) > 1 else "")


def question_count(message: str) -> int:
    """How many fields the internal message lists ('still needs you: A, B, C.' or 'required and empty: A; B')."""
    m = re.search(r"still needs you:\s*(.*?)\.\s*Complete it", message or "", re.S)
    if m:
        return len([x for x in m.group(1).split(", ") if x.strip()])
    m = re.search(r"required and empty:\s*(.+)$", message or "", re.S)
    if m:
        return len([x for x in m.group(1).split(";") if x.strip()])
    return 0


_HOST = re.compile(r"^[a-z0-9.-]{1,253}$")


def safe_host(host: str) -> str:
    """The host as the pages may carry it (letters, digits, dots, hyphens), else "this site"."""
    return host if _HOST.fullmatch(host or "") else "this site"


def kind_words(kind: str, host: str) -> str:
    """Owner-facing sentence for a Keychain sign-in / account needs-you kind, or "" for any other kind. The host is
    the exact employer host (never an email, password or URL)."""
    h = safe_host(host)
    return {
        "sign_in_needed": f"Save your login for {h}",
        "sign_in_failed": f"{h} rejected the saved login",
        "create_account_confirm": f"Create an account on {h}?",
        "consent_boxes": f"Tick the consent boxes on {h}",
        "email_code": f"Enter the emailed code for {h}",
    }.get(kind, "")


def plain_reason(reason: str, company: str, message: str = "", page_kind: str = "", host: str = "") -> str:
    c = clean_company(company)
    r = (reason or "").lower()
    words = kind_words(r, host)
    if words:
        return words
    if r in ("login", "verify_login") or r == "needs_login":
        if page_kind == "create-account" or _CREATE.search(message or ""):
            return f"Create your {c} account"
        return f"Sign in to {c}"
    if r == "verify":
        return f"Verify your email for {c}"
    if r == "captcha":
        return f"Captcha on {c}"
    if r == "consent":
        return f"Tick the consent boxes at {c}"
    if r in ("needs_input", "form_errors"):
        n = question_count(message)
        if n == 1:
            return "1 question only you can answer"
        return f"{n} questions only you can answer" if n else "Questions only you can answer"
    if r == "no_form":
        return "Couldn't find the application form"
    if r == "blocked":
        return f"{c} blocked the browser"
    return f"{c} needs you"


URL_IN_TEXT = _URL


def scrub(text: str, limit: int = 200) -> str:
    """Free text that may reach the UI from the internal log: URLs and control characters removed."""
    return " ".join(_URL.sub("", _CTRL.sub(" ", str(text or ""))).split())[:limit]
