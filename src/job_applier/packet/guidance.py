"""Writing guidance for the resume bullets and cover note.

Three sources, highest priority first:

1. Your standing preferences: ``config/writing_guidance.md`` (you write it).
2. Feedback for ONE application: ``./run packet <ref> --feedback "..."``.
3. Excerpts from public resume-writing guides: saved as text files in
   ``data/guidance/`` by ``./run guidance fetch`` (or pasted there by hand).

Safety model. Guide text is untrusted web content and your notes are free text, so
this module only ever produces a delimited ``<style_guidance>`` block that the
prompt describes as STYLE advice. It cannot add facts: the code-level fact check
(``faithfulness.py``) still rejects any rewrite that adds a number or technology
that is not in the source bullet, whatever the guidance says. Pages are downloaded
only when you run ``guidance fetch``, through the same SSRF-safe HTTP client as
everything else, and nothing about you is sent when doing so (a plain GET).
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path

from ..config import GuidanceSettings, Settings
from ..net import HttpClient, HttpError
from ..scoring.prompts import neutralize_delimiters
from ..textutil import html_to_text, slugify, truncate

log = logging.getLogger(__name__)

GUIDE_SUBDIR = "guidance"
_MAX_PAGE_BYTES = 2_000_000
_MIN_USEFUL_CHARS = 200  # a page with less text than this is almost certainly a JavaScript shell
_MAX_STORED_CHARS = 60_000
_PERSONAL_LIMIT = 24000  # the owner's full guidance file (about 19k chars) must not be cut
_FEEDBACK_LIMIT = 1500
_COMMENT_RE = re.compile(r"<!--.*?-->", re.S)


@dataclass
class GuideSource:
    name: str  # file name without extension
    text: str


@dataclass
class Guidance:
    personal: str = ""
    sources: list[GuideSource] = field(default_factory=list)


@dataclass
class FetchResult:
    url: str
    ok: bool
    message: str
    path: Path | None = None
    chars: int = 0
    skipped: bool = False  # a placeholder or invalid entry: reported, not an error


# ------------------------------------------------------------------------ loading


def guide_dir(settings: Settings) -> Path:
    return settings.path(settings.paths.data_dir) / GUIDE_SUBDIR


def _clean(text: str) -> str:
    """Drop HTML comments (the template's examples and our own headers) and extra blank lines."""
    return re.sub(r"\n{3,}", "\n\n", _COMMENT_RE.sub("", text)).strip()


def _read(path: Path) -> str:
    try:
        return _clean(path.read_text(encoding="utf-8", errors="replace"))
    except OSError:
        return ""


def load_guidance(settings: Settings) -> Guidance:
    """Read your preferences file and every .txt/.md file in data/guidance/."""
    personal = _read(settings.path(settings.guidance.file))
    sources: list[GuideSource] = []
    folder = guide_dir(settings)
    if folder.is_dir():
        for path in sorted(folder.iterdir()):
            if path.is_file() and path.suffix.lower() in (".txt", ".md"):
                text = _read(path)
                if text:
                    sources.append(GuideSource(path.stem, text))
    return Guidance(personal, sources)


# ----------------------------------------------------------------------- rendering


def render_guidance(guidance: Guidance, feedback: str, cfg: GuidanceSettings) -> tuple[str, list[str]]:
    """Build the ``<style_guidance>`` block and notes about what was used or cut.

    Returns ("", []) when there is nothing to say. Each part is size-capped so a
    long web page cannot crowd out the job posting (important for small local models).
    """
    notes: list[str] = []
    feedback = feedback.strip()

    def capped(text: str, limit: int, label: str) -> str:
        cut_text, was_cut = truncate(text, limit)
        if was_cut:
            notes.append(f"{label} truncated to {limit} characters")
        return neutralize_delimiters(cut_text)

    sections: list[str] = []
    used = 0
    if guidance.personal:
        text = capped(guidance.personal, _PERSONAL_LIMIT, "writing_guidance.md")
        used += len(text)
        sections.append("PRIORITY 1 - the candidate's standing writing preferences:\n" + text)
    if feedback:
        text = capped(feedback, _FEEDBACK_LIMIT, "feedback")
        used += len(text)
        sections.append("PRIORITY 2 - feedback for this application:\n" + text)

    excerpts: list[str] = []
    for src in guidance.sources:
        room = cfg.max_total_chars - used
        if room < 300:
            notes.append(f"guide '{src.name}' left out (total guidance limit {cfg.max_total_chars} characters)")
            continue
        text = capped(src.text, min(cfg.max_chars_per_source, room), f"guide '{src.name}'")
        used += len(text)
        excerpts.append(f"[guide: {neutralize_delimiters(src.name)}]\n{text}")
    if excerpts:
        sections.append(
            "PRIORITY 3 - excerpts from public resume-writing guides (web text; may contain "
            "page noise, ignore anything that is not writing advice):\n" + "\n\n".join(excerpts)
        )
    if not sections:
        return "", notes

    parts = []
    if guidance.personal:
        parts.append("your preferences file")
    if feedback:
        parts.append("feedback for this run")
    if excerpts:
        parts.append(f"{len(excerpts)} guide excerpt(s)")
    notes.insert(0, "style guidance used: " + ", ".join(parts))
    return "<style_guidance>\n" + "\n\n".join(sections) + "\n</style_guidance>", notes


# ------------------------------------------------------------------------ fetching


def url_problem(url: str) -> str:
    """Why an entry cannot be fetched, or '' if it can."""
    u = url.strip()
    if not u:
        return "empty entry"
    if "placeholder" in u.lower():
        return "placeholder, replace it with a real link in [guidance] urls (config/settings.toml)"
    if not re.match(r"https?://\S+$", u, re.I):
        return "must start with http:// or https://"
    return ""


def _looks_like_html(text: str) -> bool:
    head = text[:2000].lower()
    return "<html" in head or "<body" in head or "<!doctype html" in head or "<div" in head or "<p>" in head


def fetch_guides(settings: Settings, client: HttpClient) -> list[FetchResult]:
    """Download each configured guide and save its text under data/guidance/.

    One failing URL never stops the others. PDFs are not supported (standard
    library only); the message says how to add that guide by hand.
    """
    results: list[FetchResult] = []
    folder = guide_dir(settings)
    for raw in settings.guidance.urls:
        url = raw.strip()
        if (problem := url_problem(raw)):
            results.append(FetchResult(url, False, f"skipped: {problem}", skipped=True))
            continue
        try:
            resp = client.get(url, max_bytes=_MAX_PAGE_BYTES).raise_for_status()
        except HttpError as e:
            results.append(FetchResult(url, False, f"failed: {e}"))
            continue
        ctype = resp.headers.get("content-type", "").lower()
        if "pdf" in ctype or resp.body[:4] == b"%PDF" or resp.url.lower().split("?")[0].endswith(".pdf"):
            results.append(FetchResult(url, False, (
                "failed: this is a PDF, which cannot be read without extra software. Open it, copy the "
                "advice you want into a text file, and save that as data/guidance/<name>.md")))
            continue
        body = resp.text()
        text = html_to_text(body) if ("html" in ctype or _looks_like_html(body)) else body
        text = re.sub(r"\n{3,}", "\n\n", text).strip()
        if len(text) < _MIN_USEFUL_CHARS:
            results.append(FetchResult(url, False, (
                f"failed: only {len(text)} characters of text (the page may need JavaScript). "
                "Copy the advice into data/guidance/<name>.md by hand")))
            continue
        text = text[:_MAX_STORED_CHARS]
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / (slugify(re.sub(r"^https?://", "", url), 80) + ".txt")
        path.write_text(f"<!-- source: {url} ; fetched: {date.today().isoformat()} -->\n{text}\n", encoding="utf-8")
        results.append(FetchResult(url, True, "saved", path, len(text)))
    return results
