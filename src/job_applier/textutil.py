"""Small text helpers shared across modules (stdlib only)."""

from __future__ import annotations

import html
import re
import unicodedata
from html.parser import HTMLParser

from .models import Remote

_BLOCK_TAGS = {
    "p", "div", "br", "li", "ul", "ol", "h1", "h2", "h3", "h4", "h5", "h6",
    "tr", "section", "article", "header", "footer", "table",
}
_SKIP_TAGS = {"script", "style", "noscript", "template", "svg"}


class _TextExtractor(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self._skip_depth = 0

    def handle_starttag(self, tag, attrs):
        if tag in _SKIP_TAGS:
            self._skip_depth += 1
        elif tag == "li":
            self.parts.append("\n- ")
        elif tag in _BLOCK_TAGS:
            self.parts.append("\n")

    def handle_endtag(self, tag):
        if tag in _SKIP_TAGS and self._skip_depth:
            self._skip_depth -= 1
        elif tag in _BLOCK_TAGS and tag != "li":  # the next <li> adds its own break
            self.parts.append("\n")

    def handle_data(self, data):
        if not self._skip_depth:
            self.parts.append(data)


def html_to_text(markup: str) -> str:
    """Strip tags (and script/style content), keep paragraph and list breaks.

    Some APIs (Greenhouse) return HTML that is itself entity-escaped
    ("&lt;p&gt;"), so unescape once first when that pattern appears.
    """
    if not markup:
        return ""
    if "&lt;" in markup and "<" not in markup:
        markup = html.unescape(markup)
    parser = _TextExtractor()
    parser.feed(markup)
    parser.close()
    return normalize_whitespace("".join(parser.parts))


def normalize_whitespace(text: str) -> str:
    """Collapse runs of spaces, keep at most one blank line between paragraphs."""
    text = text.replace("\xa0", " ")
    lines = [re.sub(r"[ \t]+", " ", line).strip() for line in text.splitlines()]
    out: list[str] = []
    for line in lines:
        if line or (out and out[-1]):
            out.append(line)
    return "\n".join(out).strip()


_CITATION_RE = re.compile(r"\s*\[[A-Za-z0-9_-]+(?:\s*,\s*[A-Za-z0-9_-]+)*\]")


def strip_citations(text: str) -> str:
    """Remove bracketed bullet-ID citations like [project-1, work-2] from prose meant for a recruiter."""
    return _CITATION_RE.sub("", text)


def slugify(value: str, max_len: int = 60) -> str:
    """ASCII, lowercase, hyphen-separated. Safe for IDs and file names."""
    value = unicodedata.normalize("NFKD", value).encode("ascii", "ignore").decode()
    value = re.sub(r"[^a-zA-Z0-9]+", "-", value).strip("-").lower()
    return value[:max_len].strip("-") or "unnamed"


_REMOTE_RE = re.compile(r"\b(remote|work from home|wfh|distributed|anywhere)\b", re.I)
_HYBRID_RE = re.compile(r"\bhybrid\b", re.I)
_ONSITE_RE = re.compile(r"\b(on[- ]?site|in[- ]office|in[- ]person)\b", re.I)


def infer_remote(*texts: str) -> Remote:
    """Best-effort remote/hybrid/onsite guess when the source has no flag.

    Checks location first, then (if given) title or description. Hybrid wins
    over remote because "remote-friendly hybrid" postings are common.
    """
    for text in texts:
        if not text:
            continue
        if _HYBRID_RE.search(text):
            return Remote.HYBRID
        if _REMOTE_RE.search(text):
            return Remote.REMOTE
        if _ONSITE_RE.search(text):
            return Remote.ONSITE
    return Remote.UNKNOWN


def truncate(text: str, max_chars: int) -> tuple[str, bool]:
    """Cut ``text`` to ``max_chars`` on a line boundary. Returns (text, was_cut).

    Callers must surface ``was_cut`` (log + note in output); never cut silently.
    """
    if len(text) <= max_chars:
        return text, False
    cut = text.rfind("\n", 0, max_chars)
    return text[: cut if cut > max_chars // 2 else max_chars], True


_TITLE_NOISE = re.compile(
    r"(?:\s*[-\u2013\u2014|,:(]?\s*\(?\b(?:"
    r"posted\s+(?:today|yesterday|just\s+now|\d+\+?\s*(?:minutes?|hours?|days?|weeks?|months?)\s+ago)"
    r"|(?:new|apply\s+now|easy\s+apply|hiring\s+now|urgently\s+hiring)"
    r"|job\s*id\s*[:#]?\s*[A-Za-z0-9_-]+|req(?:uisition)?\s*(?:id|#)\s*[:#]?\s*[A-Za-z0-9_-]+"
    r")\b\)?\s*)+$", re.I)


def clean_title(title: str) -> str:
    """A job title without scraped page noise: trailing 'Posted 5 days ago', 'Posted today', 'New', 'Apply now',
    '- Job ID 123'. Only trailing noise is removed, and a title is never emptied."""
    t = " ".join((title or "").split())
    for _ in range(4):
        n = _TITLE_NOISE.sub("", t).rstrip(" -\u2013\u2014|,:").strip()
        if n == t or not n:
            break
        t = n
    return t


_PATH_PLACEHOLDER = re.compile(r"^(?:\d+\s+locations?|(?:multiple|various|several|many)\s+locations?|locations?|n/?a|tbd)$", re.I)
_COUNTRY_CODES = {"can": "Canada", "cdn": "Canada"}


def path_location(path: str) -> str:
    """The location a Workday posting path names: '/job/Toronto-ON/Software-Engineer_R1' -> 'Toronto ON'.

    The first segment after /job/ is the primary location. Three hyphens or more separate parts
    ('Canada---Oakville-ON-1335-North-Service-Road' -> 'Canada, Oakville ON 1335 North Service Road'); CAN / CDN
    become 'Canada'. A placeholder slug ('2-Locations') gives ''."""
    m = re.match(r"^/(?:[a-z]{2}(?:-[A-Za-z]{2})?/)?job/([^/]+)/", path or "")
    if not m:
        return ""
    parts = []
    for chunk in re.split(r"-{2,}", m.group(1)):
        words = [_COUNTRY_CODES.get(w.lower(), w) for w in chunk.split("-") if w]
        if words:
            parts.append(" ".join(words))
    text = ", ".join(parts)
    return "" if not text or _PATH_PLACEHOLDER.fullmatch(text) else text


# A "location" that is page furniture or a count, not a place: Workday "2 Locations", career-site facets
# ("Showing 1 location", "View all locations", "See map"). Treated as unknown (provisional), never as "elsewhere".
PLACEHOLDER_LOCATION_RE = re.compile(
    r"^(?:\d+\s+locations?|(?:multiple|various|several|many)\s+locations?|locations?|n/?a|tbd|tba|unknown|none|-+"
    r"|(?:showing|view|see|show)\s+(?:all\s+|\d+\s+)?(?:locations?|map)|(?:view|see|show)\s+(?:on\s+)?map)$", re.I)


# ---- junk titles: scraped text that is not a job -------------------------------------------------------------------
_NAV_SET = frozenset(w.strip() for w in (
    "remote,hybrid,onsite,on-site,location,locations,search,search jobs,jobs,job,careers,career,open positions,"
    "open roles,view job,view jobs,view all,view all jobs,view more,view all locations,see all jobs,see all,see more,"
    "show more,load more,load more jobs,sign in,log in,login,sign up,register,create account,job alerts,job alert,"
    "create alert,apply,apply now,learn more,back,back to search,back to jobs,back to results,back to job search,"
    "next,previous,filter,filters,sort,sort by,reset,clear,clear all,menu,home,skip to content,skip to main content,"
    "share,save,save job,email job,join our talent community,talent community,subscribe,contact us,privacy policy,"
    "terms of use,accept all,reject all,cookie settings,cookie preferences,accept cookies,view job view job"
).split(","))
_NAV_PREFIX = re.compile(
    r"^(?:search\s+(?:open\s+|all\s+|for\s+)?(?:jobs?|roles?|positions?|openings?|careers?)\b|"
    r"(?:view|see|show|browse)\s+(?:all\s+|more\s+)?(?:open\s+)?(?:jobs?|roles?|positions?|openings?|locations?)\b|"
    r"load\s+more\b|show\s+more\b|learn\s+more\b|back\s+to\b|skip\s+to\b|sign\s*in\b|log\s*in\b|"
    r"(?:set\s+up\s+|create\s+)?job\s+alerts?\b|join\s+(?:our\s+)?talent\b|apply\s+now\b|"
    r"(?:no|0)\s+(?:jobs?|results?|openings?|positions?)\s+(?:found|available|match)|"
    r"(?:showing|displaying)\s+\d+\b|\d+\s+(?:jobs?|results?|openings?|positions?|roles?)(?:\s+(?:found|available))?$)", re.I)
_COOKIE = re.compile(r"\bcookies?\b", re.I)
_COOKIE_CONTEXT = re.compile(r"\b(accept|consent|preferences|settings|policy|manage|we use|this site|this website|banner)\b", re.I)
# A job word keeps "Data Analyst (3)" and "Developer, Toronto" safe from the count and place rules.
_JOB_WORD = re.compile(
    r"\b(engineers?|developers?|analysts?|scientists?|managers?|specialists?|interns?|internship|architects?|designers?|"
    r"leads?|consultants?|associates?|directors?|administrators?|technicians?|coordinators?|representatives?|programmers?|"
    r"managers?|officers?|advisors?|advisers?|assistants?|students?|co-?op|researchers?|testers?|qa|sdet|devops|sre|swe|"
    r"d[eé]velopp?eu[rs]e?s?|ing[eé]nieure?s?|analystes?|stagiaires?)\b", re.I)
_COUNT_FACET = re.compile(r"^[^()\d]{2,60}?\s*\(\s*\d{1,3}\s*\)$")
_COUNTRY_NAMES = frozenset(c.strip() for c in (
    "canada,usa,us,u.s.,u.s.a.,united states,united states of america,america,mexico,uk,u.k.,united kingdom,england,"
    "scotland,wales,ireland,germany,france,spain,italy,portugal,netherlands,belgium,switzerland,austria,sweden,norway,"
    "denmark,finland,poland,czech republic,czechia,romania,hungary,greece,turkey,israel,india,china,japan,south korea,"
    "korea,singapore,hong kong,taiwan,thailand,vietnam,philippines,indonesia,malaysia,australia,new zealand,brazil,"
    "argentina,chile,colombia,peru,costa rica,uae,united arab emirates,saudi arabia,egypt,south africa,nigeria,kenya,"
    "ontario,quebec,québec,british columbia,alberta,manitoba,saskatchewan,nova scotia,new brunswick,newfoundland,"
    "newfoundland and labrador,prince edward island,yukon,nunavut,northwest territories,europe,asia,emea,apac,latam,"
    "north america,worldwide,global,california,texas,new york,washington,massachusetts,florida,illinois,colorado,"
    "georgia,virginia,oregon,arizona,pennsylvania,north carolina,ohio,michigan,new jersey"
).split(","))
_REGION_CODES = frozenset(
    "AB BC MB NB NL NS NT NU ON PE QC SK YT AL AK AZ AR CA CO CT DE DC FL GA HI ID IL IN IA KS KY LA ME MD MA MI MN MS MO "
    "MT NE NV NH NJ NM NY NC ND OH OK OR PA RI SC SD TN TX UT VT VA WA WV WI WY".split())
_PLACE_WORD = re.compile(r"^[A-ZÀ-Ý][A-Za-zÀ-ÿ.'\-]*$")
# Words that make "X, Canada" a job ("Enterprise Account Executive, Canada", "Head of Ad Sales, Canada") and not a place.
_OCCUPATION = re.compile(
    r"\b(executive|rep|agent|operator|clerk|supervisor|sales|account|support|services?|customer|marketing|finance|"
    r"accounting|product|project|program|business|admin|nurse|driver|cook|teacher|worker|labou?rer|mechanic|welder|"
    r"electrician|plumber|cashier|partner|president|head|chief|owner|buyer|planner|trainer|writer|editor|lawyer|"
    r"paralegal|pharmacist|therapist|physician|dentist|server|host|barista|operations|ops|growth|data|software|"
    r"security|network|cloud|research|general|senior|junior|staff|principal)\b", re.I)


def _is_place(text: str) -> bool:
    """'Seoul, South Korea', 'Toronto, ON', 'Boston, MA', 'Canada', 'Toronto, ON, Canada': a place and nothing else."""
    parts = [p.strip() for p in text.split(",")]
    if not 1 <= len(parts) <= 3 or any(not p for p in parts):
        return False
    if len(parts) == 1:
        return parts[0].lower() in _COUNTRY_NAMES
    if not (parts[-1].lower() in _COUNTRY_NAMES or parts[-1] in _REGION_CODES):
        return False
    for p in parts[:-1]:
        if p.lower() in _COUNTRY_NAMES or p in _REGION_CODES:
            continue
        words = p.split()
        if not 1 <= len(words) <= 3 or not all(_PLACE_WORD.match(w) for w in words):
            return False
        if _JOB_WORD.search(p) or _OCCUPATION.search(p):
            return False
    return True


def is_junk_title(title: str) -> bool:
    """True for scraped text that is not a job title: empty or one character, a location facet ("Showing 1 location"),
    a department count ("Applied R&D (288)"), a bare place ("Seoul, South Korea", "Toronto, ON"), navigation or
    search text ("Search open jobs at Oracle", "Load more", "Sign in", "Apply now"), or a cookie banner.
    Conservative on purpose: a real title with a place ("Data Analyst, Toronto") or a short real title ("Developer")
    is never junk. Pure, no I/O."""
    t = " ".join((title or "").split())
    if len(t) <= 1:
        return True
    if PLACEHOLDER_LOCATION_RE.fullmatch(t):
        return True
    low = t.lower().strip(" .:;!-\u2013\u2014|>\u203a\u00bb\u2190\u2192")
    if not low or not any(c.isalnum() for c in low):
        return True
    if low in _NAV_SET or _NAV_PREFIX.match(low):
        return True
    if _COOKIE.search(t) and (_COOKIE_CONTEXT.search(t) or len(t) > 60):
        return True
    if _COUNT_FACET.match(t) and not _JOB_WORD.search(t):
        return True
    return _is_place(t)
