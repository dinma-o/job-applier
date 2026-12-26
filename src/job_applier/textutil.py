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
