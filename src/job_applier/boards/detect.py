"""Find a company's real job board: ATS detection from a careers page, slug guesses, and the name guard.

Pure functions plus a few probe helpers that take an HTTP guard (``repair.Guard``), so every request here is
throttled, counted and capped in one place. Nothing here signs in, submits a form or solves a CAPTCHA.

Ported from the earlier research script (``detect.py`` + ``boards.csv``): the vendor patterns, the single
iframe/link follow-up and the JSON-LD marker are the parts that worked.
"""

from __future__ import annotations

import difflib
import re
import unicodedata
import urllib.parse
from dataclasses import dataclass, field

from ..fetchers._common import TOKEN_RE
from ..models import AtsType

# ------------------------------------------------------------------ aggregators

AGGREGATORS = (
    "indeed.", "linkedin.", "glassdoor.", "ziprecruiter.", "monster.", "jooble.", "talent.com", "workopolis.",
    "jobbank.", "simplyhired.", "careerbuilder.", "adzuna.", "neuvoo.", "jobrapido.", "lensa.", "snagajob.",
    "google.com", "facebook.com", "wikipedia.org", "glassdoor", "ca.indeed", "jobs.ca", "eluta.ca",
)


def host_of(url: str) -> str:
    try:
        return (urllib.parse.urlsplit(url).hostname or "").lower()
    except ValueError:
        return ""


def is_aggregator(url_or_host: str) -> bool:
    host = host_of(url_or_host) if "/" in url_or_host or ":" in url_or_host else url_or_host.lower()
    return any(a in host for a in AGGREGATORS)


# ------------------------------------------------------------------ detection


@dataclass(frozen=True)
class Detection:
    vendor: str  # greenhouse, lever, ..., bamboohr, jsonld
    ats_type: AtsType
    config: dict = field(default_factory=dict, hash=False, compare=False)
    careers_url: str = ""  # set when the board lives at a better URL than the one we started from
    evidence: str = ""
    rank: int = 9  # 0 = the page's own final URL, 1 = an iframe/script/link target, 2 = anywhere in the text

    @property
    def supported(self) -> bool:
        return self.ats_type in API_TYPES


API_TYPES = frozenset({AtsType.GREENHOUSE, AtsType.LEVER, AtsType.ASHBY, AtsType.WORKDAY,
                       AtsType.SMARTRECRUITERS, AtsType.WORKABLE,
                       # A117: large-employer systems with their own JSON/HTML fetcher (fetchers/systems.py)
                       AtsType.EIGHTFOLD, AtsType.ORACLE_HCM, AtsType.PHENOM, AtsType.ULTIPRO, AtsType.SUCCESSFACTORS,
                       AtsType.DAYFORCE, AtsType.COLLAGE, AtsType.AMAZON})
PROBEABLE = ("greenhouse", "lever", "ashby", "smartrecruiters", "workable")  # APIs that answer a bare slug
_NOT_SLUGS = {"embed", "v1", "jobs", "boards", "api", "j", "www", "apply", "oneclick-ui", "company", "careers",
              "static", "assets", "login", "wday", "img", "js", "css"}

# (vendor, regex, group names).  Case-insensitive.
_SUPPORTED = (
    ("greenhouse", r"(?:boards|job-boards)(?:\.eu)?\.greenhouse\.io/embed/job_board(?:/js)?\?(?:[^\"'\s<>]*?[&;])?for=([\w-]+)"),
    ("greenhouse", r"boards-api\.greenhouse\.io/v1/boards/([\w-]+)"),
    ("greenhouse", r"(?:boards|job-boards)(?:\.eu)?\.greenhouse\.io/([\w-]+)"),
    ("lever", r"jobs\.(eu\.)?lever\.co/([\w-]+)"),
    ("lever", r"api\.(eu\.)?lever\.co/v0/postings/([\w-]+)"),
    ("ashby", r"jobs\.ashbyhq\.com/([\w.%-]+)"),
    ("ashby", r"api\.ashbyhq\.com/posting-api/job-board/([\w.%-]+)"),
    ("smartrecruiters", r"(?:careers|jobs)\.smartrecruiters\.com/([\w-]+)"),
    ("smartrecruiters", r"api\.smartrecruiters\.com/v1/companies/([\w-]+)"),
    ("workable", r"apply\.workable\.com/([\w-]+)"),
    ("workable", r"(?<![\w-])(?!www\.|apply\.|help\.|resources\.)([\w-]+)\.workable\.com"),
)
_WORKDAY = (
    r"([\w-]+)\.(wd\d+)\.myworkdayjobs\.com/(?:wday/cxs/[\w-]+/)?(?:[a-z]{2}-[A-Za-z]{2}/)?([\w-]+)",
)
# Vendors the tool has no API fetcher for: kept as other_ats (rendered with the browser fetcher). (vendor, regex)
_OTHER = (
    ("oracle_hcm", r"([\w-]+\.fa\.[\w.]*oraclecloud\.com)"), ("taleo", r"([\w-]+\.taleo\.net)"),
    ("icims", r"([\w-]+\.icims\.com)"), ("bamboohr", r"([\w-]+\.bamboohr\.com)"),
    ("rippling", r"(ats\.rippling\.com/[\w-]+)"), ("jazzhr", r"([\w-]+\.applytojob\.com)"),
    ("jobvite", r"(jobs\.jobvite\.com/[\w-]+)"),
    ("ukg", r"([\w-]+\.ultipro(?:\.ca)?\.com|recruiting\d?\.ultipro\.(?:ca|com)/\w+)"),
    ("successfactors", r"(career\d*\.successfactors\.(?:com|eu)|[\w-]+\.successfactors\.com)"),
    ("teamtailor", r"([\w-]+\.teamtailor\.com)"), ("recruitee", r"([\w-]+\.recruitee\.com)"),
    ("breezy", r"([\w-]+\.breezy\.hr)"), ("dayforce", r"(jobs\.dayforcehcm\.com/[\w./-]+|[\w-]+\.dayforcehcm\.com)"),
    ("adp", r"(workforcenow\.adp\.com|recruiting\.adp\.com)"), ("hibob", r"([\w-]+\.careers\.hibob\.com)"),
    ("personio", r"([\w-]+\.jobs\.personio\.(?:de|com))"), ("eightfold", r"([\w-]+\.eightfold\.ai)"),
    ("phenom", r"(phenompeople\.com|cdn\.phenompeople|/global/en/search-results)"),
    ("avature", r"([\w-]+\.avature\.net)"), ("paylocity", r"(recruiting\.paylocity\.com)"), ("kula", r"(careers\.kula\.ai)"),
)
_ATS_ATTR = re.compile(
    r"""(?:src|href|data-src|data-url)\s*=\s*["'](https?:[^"']*(?:greenhouse\.io|lever\.co|ashbyhq\.com|smartrecruiters\.com|"""
    r"""workable\.com|myworkdayjobs\.com|icims\.com|bamboohr\.com|applytojob\.com|breezy\.hr|recruitee\.com|"""
    r"""teamtailor\.com|personio\.|hibob\.com|rippling\.com|ultipro|oraclecloud\.com|successfactors|jobvite\.com|"""
    r"""dayforcehcm\.com|eightfold\.ai|avature\.net|taleo\.net|paylocity\.com)[^"']*)["']""", re.I)
_ASSETS = (".js", ".css", ".png", ".svg", ".jpg", ".jpeg", ".gif", ".ico", ".woff", ".woff2", ".json")
_JSONLD = re.compile(r'"@type"\s*:\s*"JobPosting"', re.I)


def _token(vendor: str, raw: str) -> str:
    tok = urllib.parse.unquote(raw).strip("/")
    if tok.lower() in _NOT_SLUGS or not TOKEN_RE.fullmatch(tok):
        return ""
    return tok


def _scan(source: str, rank: int, out: list[Detection]) -> None:
    for vendor, pat in _SUPPORTED:
        for m in re.finditer(pat, source, re.I):
            raw, region = m.group(m.lastindex), ""
            if vendor == "lever" and m.lastindex == 2:
                region = "eu" if m.group(1) else ""
            tok = _token(vendor, raw)
            if not tok:
                continue
            cfg = {"token": tok}
            if vendor == "lever":
                cfg["region"] = region
            out.append(Detection(vendor, AtsType(vendor), cfg, evidence=m.group(0)[:100], rank=rank))
    for pat in _WORKDAY:
        for m in re.finditer(pat, source, re.I):
            tenant, wd, site = m.group(1), m.group(2), m.group(3)
            if site.lower() in _NOT_SLUGS or not TOKEN_RE.fullmatch(site) or not TOKEN_RE.fullmatch(tenant):
                continue
            host = f"{tenant}.{wd}.myworkdayjobs.com".lower()
            out.append(Detection("workday", AtsType.WORKDAY, {"host": host, "tenant": tenant.lower(), "site": site},
                                 evidence=m.group(0)[:100], rank=rank))
    for vendor, pat in _OTHER:
        m = re.search(pat, source, re.I)
        if m:
            out.append(Detection(vendor, AtsType.OTHER_ATS, {"vendor": vendor}, evidence=m.group(0)[:100], rank=rank))


def detect(text: str, final_url: str) -> list[Detection]:
    """ATS detections for a page, best first: the page's own URL, then iframe/script/link targets, then the text.

    Supported API vendors come before vendors that need a browser; JSON-LD-only comes last. Duplicates are dropped."""
    found: list[Detection] = []
    from ..fetchers.systems import from_page

    for ats, cfg in from_page(text or "", final_url or ""):  # A117: the system's own endpoint beats the browser
        found.append(Detection(ats.value, ats, cfg, evidence=f"{ats.value} page markers", rank=0))
    _scan(final_url or "", 0, found)
    attrs = " ".join(_ATS_ATTR.findall(text or ""))
    if attrs:
        _scan(attrs, 1, found)
    if not any(d.supported for d in found):
        _scan(text or "", 2, found)
    seen: set[tuple] = set()
    out: list[Detection] = []
    for d in sorted(found, key=lambda d: (not d.supported, d.rank)):
        key = (d.vendor, tuple(sorted(d.config.items())))
        if key in seen:
            continue
        seen.add(key)
        out.append(d)
    # an "other" vendor's own link is a better careers URL than the page that mentioned it
    out = [_with_url(d, text or "", final_url) if d.ats_type == AtsType.OTHER_ATS else d for d in out]
    if _JSONLD.search(text or "") and not any(d.supported for d in out):
        out.append(Detection("jsonld", AtsType.NONE, {}, careers_url=final_url, evidence="JSON-LD JobPosting", rank=2))
    return out


def _with_url(d: Detection, text: str, final_url: str) -> Detection:
    for url in _ATS_ATTR.findall(text):
        if urllib.parse.urlsplit(url).path.lower().endswith(_ASSETS):
            continue  # a script or stylesheet is not the board
        if d.vendor in url.lower().replace("-", "") or re.search(dict(_OTHER)[d.vendor], url, re.I):
            host = host_of(url)
            if host and not is_aggregator(host):
                return Detection(d.vendor, d.ats_type, d.config, careers_url=url, evidence=d.evidence, rank=d.rank)
    return Detection(d.vendor, d.ats_type, d.config, careers_url=final_url, evidence=d.evidence, rank=d.rank)


def embedded_board_url(text: str, base: str) -> str:
    """One iframe (or the first ATS-looking link) to follow when the page itself names no vendor. '' if none."""
    m = re.search(r"<iframe[^>]+src=[\"']([^\"']+)", text or "", re.I)
    url = m.group(1) if m else ""
    if not url:
        m = _ATS_ATTR.search(text or "")
        url = m.group(1) if m else ""
    if not url:
        return ""
    full = urllib.parse.urljoin(base, url)
    return full if full.startswith(("http://", "https://")) and not is_aggregator(full) else ""


# ------------------------------------------------------------------ slug guesses

_LEGAL = {"inc", "incorporated", "ltd", "limited", "corp", "corporation", "co", "llc", "lp", "plc", "ulc", "gmbh",
          "sa", "ag", "company", "the"}
_GENERIC = {"group", "technologies", "technology", "systems", "solutions", "canada", "canadian", "labs", "software",
            "holdings", "international", "global", "services", "industries", "enterprises", "partners"}


def _ascii(s: str) -> str:
    return unicodedata.normalize("NFKD", s).encode("ascii", "ignore").decode().lower()


def name_words(name: str, *, drop_generic: bool = False) -> list[str]:
    words = [w for w in re.split(r"[^a-z0-9]+", _ascii(name.replace("&", " and "))) if w]
    words = [w for w in words if w not in _LEGAL] or words
    if drop_generic:
        kept = [w for w in words if w not in _GENERIC]
        words = kept or words
    return words


def slug_candidates(name: str) -> list[str]:
    """Plausible board slugs for a company name, best first, no more than 6."""
    words = name_words(name)
    short = name_words(name, drop_generic=True)
    out: list[str] = []
    for c in ("".join(words), "-".join(words), "".join(short), "-".join(short),
              "".join(w[0] for w in short) if len(short) >= 3 else "",
              short[0] if short and len(short[0]) >= 4 else ""):
        if c and len(c) >= 2 and TOKEN_RE.fullmatch(c) and c not in out:
            out.append(c)
    return out[:6]


# ------------------------------------------------------------------ name guard


def _compact(s: str) -> str:
    return "".join(name_words(s))


def name_matches(company: str, board_name: str) -> bool:
    """Is ``board_name`` plausibly the same organisation as ``company``? Conservative on purpose: adopting the
    wrong company's board is worse than adopting none.

    Equal ignoring case/punctuation/legal suffixes, or one side is the other plus only generic words
    ('Acme' vs 'Acme Group'), or a very close spelling (>= 0.88), or an initialism of 3+ words."""
    a, b = name_words(company), name_words(board_name)
    if not a or not b:
        return False
    ca, cb = "".join(a), "".join(b)
    if ca == cb:
        return True
    ga, gb = name_words(company, drop_generic=True), name_words(board_name, drop_generic=True)
    if "".join(ga) == "".join(gb):
        return True
    if len(ga) >= 3 and "".join(w[0] for w in ga) == cb:
        return True
    if len(gb) >= 3 and "".join(w[0] for w in gb) == ca:
        return True
    return len(ca) >= 4 and difflib.SequenceMatcher(None, ca, cb).ratio() >= 0.88


def name_in_text(company: str, text: str) -> bool:
    """Does the company name appear in posting text (for boards whose API carries no board name)?"""
    words = name_words(company, drop_generic=True)
    needle = "".join(words)
    if len(needle) < 4:
        return False
    hay = "".join(name_words(text))
    return needle in hay


# ------------------------------------------------------------------ slug probes

_PROBE_URL = {
    "greenhouse": "https://boards-api.greenhouse.io/v1/boards/{slug}",
    "lever": "https://api.lever.co/v0/postings/{slug}?mode=json",
    "ashby": "https://api.ashbyhq.com/posting-api/job-board/{slug}",
    "smartrecruiters": "https://api.smartrecruiters.com/v1/companies/{slug}/postings?limit=5",
    "workable": "https://apply.workable.com/api/v1/widget/accounts/{slug}",
}


def probe_url(vendor: str, slug: str) -> str:
    return _PROBE_URL[vendor].format(slug=slug)


def endpoint_valid(vendor: str, data) -> bool:
    """Does ``data`` look like the vendor's listing endpoint answering for a real board, even with zero jobs?"""
    if data is None:
        return False
    if vendor == "lever":
        return isinstance(data, list)
    if vendor == "greenhouse":
        return isinstance(data, dict) and bool(data.get("name"))
    if vendor == "ashby":
        return isinstance(data, dict) and isinstance(data.get("jobs"), list)
    if vendor == "smartrecruiters":
        return isinstance(data, dict) and isinstance(data.get("content"), list) and "totalFound" in data
    if vendor == "workable":
        return isinstance(data, dict) and isinstance(data.get("jobs"), list)
    return False


@dataclass
class Probe:
    ok: bool
    reason: str = ""


def probe_order(slugs: list[str], limit: int) -> list[tuple[str, str]]:
    """(vendor, slug) pairs, at most ``limit``: the best slug on every API first, then the next slugs on Greenhouse."""
    pairs: list[tuple[str, str]] = []
    for i, slug in enumerate(slugs):
        for vendor in (PROBEABLE if i == 0 else ("greenhouse", "lever", "ashby")):
            pairs.append((vendor, slug))
    return pairs[:max(0, limit)]


def probe_board(get_json, vendor: str, slug: str, company: str) -> Probe:
    """One GET of the vendor's public API for ``slug``; ok only when it has jobs (or a board) AND the name matches.

    ``get_json(url)`` returns parsed JSON or None. The name guard is what stops the tool adopting a different
    company's board that happens to use the same slug."""
    data = get_json(_PROBE_URL[vendor].format(slug=slug))
    if data is None:
        return Probe(False, f"{vendor}/{slug}: no board")
    try:
        if vendor == "greenhouse":
            name = str(data.get("name", "")) if isinstance(data, dict) else ""
            return Probe(name_matches(company, name), f"greenhouse/{slug}: board name does not match" if name else "no board name")
        if vendor == "workable":
            name = str(data.get("name", "")) if isinstance(data, dict) else ""
            jobs = data.get("jobs") if isinstance(data, dict) else None
            if not name or not jobs:
                return Probe(False, f"workable/{slug}: no jobs or name")
            return Probe(name_matches(company, name), f"workable/{slug}: board name does not match")
        if vendor == "smartrecruiters":
            items = data.get("content") if isinstance(data, dict) else None
            names = [str((i.get("company") or {}).get("name", "")) for i in items or [] if isinstance(i, dict)]
            if not names:
                return Probe(False, f"smartrecruiters/{slug}: no jobs")
            return Probe(any(name_matches(company, n) for n in names), f"smartrecruiters/{slug}: company name does not match")
        items = data if vendor == "lever" else (data.get("jobs") if isinstance(data, dict) else None)
        if not isinstance(items, list) or not items:
            return Probe(False, f"{vendor}/{slug}: no jobs")
        text = " ".join(" ".join(str(i.get(k, "")) for k in ("text", "title", "descriptionPlain", "description",
                                                              "additionalPlain", "hostedUrl", "jobUrl"))
                        for i in items[:10] if isinstance(i, dict))
        return Probe(name_in_text(company, text), f"{vendor}/{slug}: company name not found in its postings")
    except (AttributeError, TypeError):
        return Probe(False, f"{vendor}/{slug}: unexpected response")
