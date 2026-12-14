"""Pure classification / extraction of metadata-only mail items. No I/O."""
from __future__ import annotations

import re
from datetime import date, datetime, timedelta

FIELD_CAP = 120

# precedence order: first match wins
_CUES: list[tuple[str, tuple[str, ...]]] = [
    ("offer", ("offer letter", "pleased to offer", "extend an offer", "job offer")),
    ("rejection", ("unfortunately", "not moving forward", "other candidates", "regret to inform",
                   "we regret", "position has been filled", "will not be moving", "not be proceeding")),
    ("interview", ("interview", "schedule a call", "schedule time", "calendly", "invite you to meet")),
    ("assessment", ("hackerrank", "codility", "codesignal", "karat", "hirevue", "criteria corp",
                    "harver", "take-home", "take home", "coding challenge", "assessment")),
    ("applied", ("thank you for applying", "thanks for applying", "application received",
                 "we received your application", "received your application",
                 "application submitted", "thank you for your application")),
]
TYPES = ("offer", "rejection", "interview", "assessment", "applied", "unclassified")
RANK = {"unclassified": 0, "applied": 1, "assessment": 2, "interview": 3, "rejection": 4, "offer": 5}

ATS_HOSTS = ("greenhouse.io", "lever.co", "ashbyhq.com", "myworkday", "workday", "icims", "smartrecruiters",
             "jobvite", "workable", "breezy.hr", "bamboohr", "taleo", "hirevue", "hackerrank", "codility",
             "codesignal", "karat", "gmail.com", "googlemail.com", "outlook.com", "mail.com", "calendly.com",
             "amazonses.com", "sendgrid.net", "mailchimp.com")


def cap(s: object, n: int = FIELD_CAP) -> str:
    return re.sub(r"\s+", " ", str(s or "")).strip()[:n]


def classify(subject: str, snippet: str = "", domain: str = "") -> str:
    text = f"{subject} {snippet} {domain}".lower()
    for typ, cues in _CUES:
        if any(c in text for c in cues):
            return typ
    return "unclassified"


def _is_ats(domain: str) -> bool:
    d = domain.lower()
    return any(h in d for h in ATS_HOSTS)


_NAME = r"([A-Z][\w&.'\-]*(?: [A-Z&][\w&.'\-]*){0,3})"
_COMPANY_PATTERNS = [
    re.compile(r"\bat " + _NAME),
    re.compile(r"\bto " + _NAME),
    re.compile(r"\bfrom " + _NAME),
]
_STOP = {"The", "Your", "Our", "A", "An", "Application", "Interview", "Team", "Us", "Apply", "Update"}


def extract_company(subject: str, domain: str = "") -> str:
    for pat in _COMPANY_PATTERNS:
        for m in pat.finditer(subject or ""):
            name = m.group(1).strip(" .-")
            if name and name.split()[0] not in _STOP:
                return cap(name)
    if domain and not _is_ats(domain):
        labels = [p for p in domain.lower().split(".") if p]
        if len(labels) >= 2:
            main = labels[-2] if labels[-2] not in ("co", "com", "org") or len(labels) < 3 else labels[-3]
            return cap(main.capitalize())
    return ""


_ROLE_PATTERNS = [
    re.compile(r"\b(?:for|as)(?: the| a| an)? (.+?)(?: role| position| opening)?(?: at | with | - | \| |[,:!]|$)", re.I),
    re.compile(r"^.*? - (.+)$"),
]


def extract_role(subject: str) -> str:
    s = subject or ""
    m = _ROLE_PATTERNS[0].search(s)
    if m:
        role = m.group(1).strip(" .-")
        if role and role.lower() not in ("applying", "your application", "your interest", "you"):
            return cap(role)
    m = _ROLE_PATTERNS[1].search(s)
    if m:
        return cap(m.group(1))
    return ""


_MONTHS = {m: i for i, m in enumerate(
    ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"], 1)}
_WEEKDAYS = {d: i for i, d in enumerate(["mon", "tue", "wed", "thu", "fri", "sat", "sun"])}
_MON = r"(jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\.?"
_LEAD = r"(?:within|by|before|expires?(?: on)?|due(?: on| by)?|deadline(?: is)?|until)"


def parse_received(received: str) -> date | None:
    try:
        return datetime.fromisoformat(str(received).replace("Z", "+00:00")).date()
    except ValueError:
        return None


def _fix_year(m: int, d: int, y: int | None, ref: date) -> date | None:
    try:
        if y is not None:
            return date(y, m, d)
        c = date(ref.year, m, d)
        if c < ref - timedelta(days=30):
            c = date(ref.year + 1, m, d)
        return c
    except ValueError:
        return None


def extract_deadline(text: str, received: str) -> tuple[str, bool]:
    """Return (ISO date or '', approximate). Approximate when derived from received date + N."""
    ref = parse_received(received)
    if ref is None:
        return "", False
    t = text or ""
    m = re.search(r"within (?:the next )?(\d{1,3}) (day|hour|week)s?", t, re.I)
    if m:
        n = int(m.group(1))
        days = n * 7 if m.group(2).lower() == "week" else (max(1, round(n / 24)) if m.group(2).lower() == "hour" else n)
        return (ref + timedelta(days=days)).isoformat(), True
    m = re.search(_LEAD + r"\s+(?:\w+day,?\s+)?" + _MON + r"\s+(\d{1,2})(?:st|nd|rd|th)?(?:,?\s+(\d{4}))?", t, re.I)
    if m:
        d = _fix_year(_MONTHS[m.group(1).lower()], int(m.group(2)), int(m.group(3)) if m.group(3) else None, ref)
        if d:
            return d.isoformat(), False
    m = re.search(_LEAD + r"\s+(?:\w+day,?\s+)?(\d{1,2})(?:st|nd|rd|th)?\s+" + _MON + r"(?:,?\s+(\d{4}))?", t, re.I)
    if m:
        d = _fix_year(_MONTHS[m.group(2).lower()], int(m.group(1)), int(m.group(3)) if m.group(3) else None, ref)
        if d:
            return d.isoformat(), False
    m = re.search(_LEAD + r"\s+(\d{4})-(\d{2})-(\d{2})", t, re.I)
    if m:
        try:
            return date(int(m.group(1)), int(m.group(2)), int(m.group(3))).isoformat(), False
        except ValueError:
            pass
    m = re.search(_LEAD + r"\s+(\d{1,2})/(\d{1,2})/(\d{4})", t, re.I)
    if m:
        try:
            return date(int(m.group(3)), int(m.group(1)), int(m.group(2))).isoformat(), False
        except ValueError:
            pass
    m = re.search(_LEAD + r"\s+(?:this\s+|next\s+)?(mon|tue|wed|thu|fri|sat|sun)[a-z]*", t, re.I)
    if m:
        delta = (_WEEKDAYS[m.group(1).lower()] - ref.weekday()) % 7 or 7
        return (ref + timedelta(days=delta)).isoformat(), True
    return "", False


def analyse(subject: str, snippet: str, domain: str, received: str) -> dict:
    typ = classify(subject, snippet, domain)
    dl, approx = ("", False)
    if typ == "assessment":
        dl, approx = extract_deadline(f"{subject}. {snippet}", received)
    return {"type": typ, "company": extract_company(subject, domain), "role": extract_role(subject),
            "deadline": dl, "deadline_approx": approx}
