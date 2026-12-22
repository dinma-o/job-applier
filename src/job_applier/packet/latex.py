"""LaTeX resume: render resume.tex from the profile and compile it to a PDF.

Design (the safety story is the point of this module):

* The model never writes LaTeX. It only suggests reworded bullets, and the
  existing fact check decides which ones are used (same rule as resume.html).
* Every piece of text from the profile, a posting or a model reaches the .tex
  file only through ``latex_escape`` and only as an ARGUMENT of a fixed set of
  ``JA...`` macros that the TEMPLATE defines. The template is trusted code (you
  own it); everything else is data.
* Compiling runs a fixed command (no shell) with shell escape disabled, a
  timeout, stdin closed, and the packet folder as the working directory.
* Nothing here needs LaTeX to be installed. Without an engine the .tex is still
  written and the caller gets a clear "install one" message.
"""

from __future__ import annotations

import dataclasses
import json
import logging
import re
import shutil
import subprocess
import time
import unicodedata
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from ..config import ResumeSettings, Settings
from ..models import Bullet, Experience, Profile
from ..validation import ValidationError, from_dict
from .faithfulness import build_vocabulary, check_rewrite
from .models import BulletRewrite, FaithfulnessResult, Packet
from .render import _bullet_text, _ordered_experiences, _span, _usable_rewrites

log = logging.getLogger(__name__)

BODY_MARKER = "%%JA_BODY%%"
REQUIRED_COMMANDS = (
    "JAname", "JAcontact", "JAsep", "JAlink", "JAsection",
    "JAsummary", "JAskill", "JArole", "JAbullet",
)
REQUIRED_ENVIRONMENTS = ("JAbullets",)
# A template that defines all of these gets the richer layout (location line, icons, tech stack beside each
# title, separate Projects section). Older templates that only define the required macros keep the old output.
RICH_COMMANDS = ("JAlocation", "JAicon", "JAjob", "JAproject", "JAschool", "JAul")
ENGINES = ("pdflatex", "xelatex", "lualatex", "tectonic")
AUTO_ORDER = ENGINES  # first one found on PATH wins when engine = "auto"
TEX_NAME = "resume.tex"
PDF_NAME = "resume.pdf"
_AUX_SUFFIXES = (".aux", ".out", ".xdv", ".fls", ".toc")  # the .log is kept for debugging

NO_ENGINE_HELP = (
    "No LaTeX engine found on PATH (looked for: " + ", ".join(AUTO_ORDER) + "). "
    "resume.tex was still written. Install one (see README, 'LaTeX resume') and run "
    "`./run resume <ref>` to build the PDF."
)


class LatexError(Exception):
    """A setup problem the user can fix: bad template, unknown engine, missing file."""


# ---------------------------------------------------------------------- escaping

_SPECIAL = {
    "\\": r"\textbackslash{}", "{": r"\{", "}": r"\}", "$": r"\$", "&": r"\&",
    "#": r"\#", "_": r"\_", "%": r"\%", "~": r"$\sim$",
    "^": r"\textasciicircum{}", "<": r"\textless{}", ">": r"\textgreater{}",
    "|": r"\textbar{}",
}
# Common typographic characters, mapped to sequences that need no packages.
_UNICODE = {
    "\u2013": "--", "\u2014": "---", "\u2018": "`", "\u2019": "'",
    "\u201c": "``", "\u201d": "''", "\u2026": r"\ldots{}", "\u2022": r"$\bullet$",
    "\u00d7": r"$\times$", "\u2265": r"$\geq$", "\u2264": r"$\leq$",
    "\u2192": r"$\rightarrow$", "\u00b0": r"$^{\circ}$",
}
_REPLACEMENTS = {**_SPECIAL, **_UNICODE}
_WHITESPACE_CHARS = {"\n", "\r", "\t", "\u2028", "\u2029"}
_DROPPED_CATEGORIES = {"Cc", "Cf", "Cs", "Co", "Cn"}


def latex_escape(text: str) -> str:
    """Make arbitrary text safe to place inside a LaTeX macro argument.

    * LaTeX specials become literal text, so ``\\input{/etc/passwd}`` prints as
      text instead of reading a file; ``^`` is escaped too, which also defuses
      the ``^^5c`` notation for a backslash.
    * Whitespace (including newlines) collapses to single spaces, so a value can
      never end the argument's line or start a new paragraph.
    * Control and format characters (zero-width, bidi overrides) and characters
      outside the Basic Multilingual Plane (emoji) are dropped: pdflatex cannot
      typeset them and they have no business in a resume.
    * Other letters, including accents, pass through unchanged.
    """
    out: list[str] = []
    for ch in unicodedata.normalize("NFC", text):
        category = unicodedata.category(ch)
        if ch in _WHITESPACE_CHARS or category in ("Zs", "Zl", "Zp"):
            out.append(" ")
        elif category in _DROPPED_CATEGORIES or ord(ch) > 0xFFFF:
            log.debug("dropped unsupported character U+%04X", ord(ch))
        else:
            out.append(_REPLACEMENTS.get(ch, ch))
    return re.sub(r" {2,}", " ", "".join(out)).strip()


# Letters, digits, dot, hyphen and slash only. Nothing in a URL that matches this
# is special to TeX or to hyperref (no %, #, _, ~, &), so it can be passed to
# \href unescaped. Anything else is printed as plain escaped text, not linked.
_SAFE_URL = re.compile(r"https?://[A-Za-z0-9][A-Za-z0-9.-]*(?:/[A-Za-z0-9./-]*)?")
_MAX_URL = 200


def _display_url(url: str) -> str:
    return re.sub(r"^https?://(www\.)?", "", url.strip(), flags=re.I).rstrip("/")


def _contact_line(profile: Profile) -> str:
    parts = [latex_escape(x) for x in (profile.email, profile.phone, profile.location) if x]
    for key, raw in profile.links.items():
        url = raw.strip()
        if not url:
            continue
        label = latex_escape(_display_url(url))
        if len(url) <= _MAX_URL and _SAFE_URL.fullmatch(url):
            parts.append(rf"\JAlink{{{url}}}{{{label}}}")
        elif url.lower().startswith(("http://", "https://")):
            parts.append(label)  # real URL, but not safe to hand to \href: show as text
        else:
            parts.append(latex_escape(f"{key}: {url}"))
    return r" \JAsep{} ".join(parts)


_MONTHS = ("Jan.", "Feb.", "Mar.", "Apr.", "May", "June", "July", "Aug.", "Sept.", "Oct.", "Nov.", "Dec.")
_YM = re.compile(r"(\d{4})-(\d{1,2})")
_SAFE_EMAIL = re.compile(r"[A-Za-z0-9.+-]+@[A-Za-z0-9][A-Za-z0-9.-]*")
_ICONS = {"linkedin": "linkedin", "github": "github"}


def _month_label(value: str) -> str:
    """'2026-05' -> 'May 2026'; anything else is returned as written."""
    m = _YM.fullmatch(value.strip())
    if m and 1 <= int(m.group(2)) <= 12:
        return f"{_MONTHS[int(m.group(2)) - 1]} {m.group(1)}"
    return value.strip()


def _latex_span(e: Experience, today: tuple[int, int] | None = None) -> str:
    """'May 2026 -- Dec. 2026'; a future education end date reads 'Expected May 2024'."""
    if today is None:
        now = time.localtime()
        today = (now.tm_year, now.tm_mon)
    end_m = _YM.fullmatch(e.end.strip()) if e.end else None
    if e.kind == "education" and end_m and (int(end_m.group(1)), int(end_m.group(2))) >= today:
        return f"Expected {_month_label(e.end)}"
    if e.start and e.end:
        return f"{_month_label(e.start)} -- {_month_label(e.end)}"
    return _month_label(e.start or e.end)


_PROVINCES = {
    "alberta": "AB", "british columbia": "BC", "manitoba": "MB", "new brunswick": "NB",
    "newfoundland and labrador": "NL", "newfoundland": "NL", "nova scotia": "NS", "ontario": "ON",
    "prince edward island": "PE", "quebec": "QC", "québec": "QC", "saskatchewan": "SK",
    "northwest territories": "NT", "nunavut": "NU", "yukon": "YT",
}
_PROV_CODES = set(_PROVINCES.values())


def resume_city(job_location: str) -> str:
    """The job's city as 'City, PR' for the resume's location line ('Toronto, Ontario, Canada' -> 'Toronto, ON').

    The first Canadian place in a multi-location string wins. Remote, empty or unrecognised places give '' so the
    caller keeps the profile's own location."""
    for part in re.split(r"\s*(?:;|\||/|\bor\b|\n)\s*", job_location or ""):
        bits = [b.strip() for b in re.split(r"[,\-–]", part) if b.strip()]
        if not bits or bits[0].lower() in ("remote", "hybrid", "canada", "anywhere"):
            continue
        city, prov = bits[0], ""
        for b in bits[1:]:
            low = b.lower()
            if low in _PROVINCES:
                prov = _PROVINCES[low]
                break
            if b.upper() in _PROV_CODES:
                prov = b.upper()
                break
        if prov and not any(ch.isdigit() for ch in city) and len(city) <= 40:
            return f"{city}, {prov}"
    return ""


def _handle(url: str) -> str:
    """linkedin.com/in/name -> name, github.com/name -> name (what a recruiter reads)."""
    return _display_url(url).split("/")[-1] or _display_url(url)


def _rich_contact(profile: Profile) -> str:
    esc = latex_escape
    parts: list[str] = []
    if profile.phone:
        tel = re.sub(r"[^0-9+]", "", profile.phone)
        label = rf"\JAicon{{phone}}{esc(profile.phone)}"
        parts.append(rf"\JAlink{{tel:{tel}}}{{{label}}}" if re.fullmatch(r"\+?[0-9]{7,15}", tel) else label)
    if profile.email:
        label = rf"\JAicon{{email}}\JAul{{{esc(profile.email)}}}"
        if _SAFE_EMAIL.fullmatch(profile.email.strip()):
            parts.append(rf"\JAlink{{mailto:{profile.email.strip()}}}{{{label}}}")
        else:
            parts.append(label)
    order = {"linkedin": 0, "github": 1}  # the owner's resume: phone, email, LinkedIn, GitHub, then others
    for key, raw in sorted(profile.links.items(), key=lambda kv: order.get(kv[0].lower(), 2)):
        url = raw.strip()
        if not url or key.lower() not in order:  # owner: the header has exactly phone, email, LinkedIn, GitHub
            continue
        icon = _ICONS.get(key.lower(), "link")
        shown = _handle(url) if key.lower() in _ICONS else _display_url(url)
        label = rf"\JAicon{{{icon}}}\JAul{{{esc(shown)}}}"
        if len(url) <= _MAX_URL and _SAFE_URL.fullmatch(url):
            parts.append(rf"\JAlink{{{url}}}{{{label}}}")
        else:
            parts.append(label)
    return r" \JAsep{} ".join(parts)


def _title_case(text: str) -> str:
    return text[:1].upper() + text[1:]


# --------------------------------------------------------------------- template


def _strip_comments(source: str) -> str:
    return "\n".join(re.sub(r"(?<!\\)%.*", "", line) for line in source.splitlines())


def _defines_command(source: str, name: str) -> bool:
    n = re.escape(name)
    pattern = (
        rf"\\(?:re|provide)?newcommand\*?\s*\{{?\\{n}(?![A-Za-z])"
        rf"|\\def\\{n}(?![A-Za-z])"
        rf"|\\DeclareRobustCommand\*?\s*\{{?\\{n}(?![A-Za-z])"
    )
    return re.search(pattern, source) is not None


def _defines_environment(source: str, name: str) -> bool:
    return re.search(rf"\\(?:re)?newenvironment\*?\s*\{{{re.escape(name)}\}}", source) is not None


def check_template(text: str, where: str = "template") -> None:
    """Raise LatexError with a precise message if the template cannot be used."""
    markers = [line for line in text.splitlines() if line.strip() == BODY_MARKER]
    if len(markers) != 1:
        raise LatexError(
            f"{where}: needs exactly one line containing only {BODY_MARKER} "
            f"(found {len(markers)}). That is where the resume body is inserted."
        )
    code = _strip_comments(text)
    missing = [f"\\{c}" for c in REQUIRED_COMMANDS if not _defines_command(code, c)]
    missing += [f"environment {e}" for e in REQUIRED_ENVIRONMENTS if not _defines_environment(code, e)]
    if missing:
        raise LatexError(
            f"{where}: these macros are not defined: {', '.join(missing)}. "
            "Define them in terms of your own design (see the comments in config/resume_template.tex)."
        )


def load_template(path: Path) -> str:
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        raise LatexError(
            f"resume template not found: {path}. Set [resume] template in config/settings.toml "
            "or restore config/resume_template.tex."
        ) from None
    check_template(text, str(path))
    return text


# --------------------------------------------------------------------- rendering


def _trim_ranking(profile: Profile, used: dict[str, str]) -> list[str]:
    """Bullet IDs (work/project only) from most to least worth keeping.

    Within an entry, tailored (rewritten) bullets come first, then profile order.
    Across entries the ranking goes round by round: every entry's best bullet
    (most recent entry first), then every entry's second best, and so on. Cutting
    from the end therefore takes the deepest bullets of the oldest entries first
    and spreads cuts instead of emptying the tail. Deterministic.
    """
    per_entry = []
    for e in _ordered_experiences(profile):
        if e.kind == "education" or not e.bullets:
            continue
        per_entry.append(sorted(e.bullets, key=lambda b: b.id not in used))  # stable
    ranked: list[str] = []
    for depth in range(max((len(x) for x in per_entry), default=0)):
        ranked += [x[depth].id for x in per_entry if depth < len(x)]
    return ranked


def min_trim_bullets(profile: Profile) -> int:
    """The fewest trimmable bullets that still leave every entry with at least one."""
    return sum(1 for e in profile.experiences if e.kind != "education" and e.bullets)


def _kept_bullet_ids(profile: Profile, used: dict[str, str], max_bullets: int | None) -> set[str] | None:
    """IDs of the work/project bullets to keep when trimming to ``max_bullets``.

    Every entry that has bullets keeps at least one, so ``max_bullets`` is raised
    to that floor. Education bullets are never trimmed. None = keep everything.
    """
    if max_bullets is None:
        return None
    ranked = _trim_ranking(profile, used)
    return set(ranked[: max(max_bullets, min_trim_bullets(profile))])


def _render_rich(profile: Profile, used: dict[str, str], keep: set[str] | None) -> str:
    """The layout with a location line, icons, tech stack beside titles and a separate Projects section."""
    esc = latex_escape
    out = [rf"\JAname{{{esc(profile.name)}}}"]
    if profile.location:
        out.append(rf"\JAlocation{{{esc(profile.location)}}}")
    contact = _rich_contact(profile)
    if contact:
        out.append(rf"\JAcontact{{{contact}}}")
    if profile.summary:
        out += [r"\JAsection{Summary}", rf"\JAsummary{{{esc(profile.summary)}}}"]
    if profile.skills:
        out.append(r"\JAsection{Technical Skills}")
        out += [rf"\JAskill{{{esc(_title_case(cat))}}}{{{esc(', '.join(items))}}}" for cat, items in profile.skills.items()]

    def bullets_of(e: Experience) -> list[str]:
        items = [b for b in e.bullets if keep is None or e.kind == "education" or b.id in keep]
        if not items:
            return []
        return [r"\begin{JAbullets}"] + [rf"\JAbullet{{{esc(_bullet_text(b, used))}}}" for b in items] + [r"\end{JAbullets}"]

    work = [e for e in profile.experiences if e.kind not in ("project", "education")]
    projects = [e for e in profile.experiences if e.kind == "project"]
    schools = [e for e in profile.experiences if e.kind == "education"]
    if work:
        out.append(r"\JAsection{Experience}")
        for e in work:
            out.append(rf"\JAjob{{{esc(e.title)}}}{{{esc(', '.join(e.tech))}}}{{{esc(_latex_span(e))}}}{{{esc(e.org)}}}{{{esc(e.location)}}}")
            out += bullets_of(e)
    if projects:
        out.append(r"\JAsection{Projects}")
        for e in projects:
            title = esc(e.title)
            url = e.url.strip()
            if url and len(url) <= _MAX_URL and _SAFE_URL.fullmatch(url):
                title = rf"\JAlink{{{url}}}{{\textbf{{{title}}}}}"
            else:
                title = rf"\textbf{{{title}}}"
            out.append(rf"\JAproject{{{title}}}{{{esc(', '.join(e.tech))}}}")
            out += bullets_of(e)
    if schools:
        out.append(r"\JAsection{Education}")
        for e in schools:
            out.append(rf"\JAschool{{{esc(e.org)}}}{{{esc(e.title)}}}{{{esc(_latex_span(e))}}}")
            out += bullets_of(e)
    return "\n".join(out)


def _render_body(
    profile: Profile, rewrites: list[BulletRewrite], faithfulness: dict[str, FaithfulnessResult],
    max_bullets: int | None = None, *, rich: bool = False,
) -> str:
    used = _usable_rewrites(rewrites, faithfulness)  # only rewrites that passed the fact check
    keep = _kept_bullet_ids(profile, used, max_bullets)
    if rich:
        return _render_rich(profile, used, keep)
    esc = latex_escape
    out = [rf"\JAname{{{esc(profile.name)}}}"]
    contact = _contact_line(profile)
    if contact:
        out.append(rf"\JAcontact{{{contact}}}")
    if profile.summary:
        out += [r"\JAsection{Summary}", rf"\JAsummary{{{esc(profile.summary)}}}"]
    if profile.skills:
        out.append(r"\JAsection{Skills}")
        out += [rf"\JAskill{{{esc(cat)}}}{{{esc(', '.join(items))}}}" for cat, items in profile.skills.items()]
    section = ""
    for e in _ordered_experiences(profile):
        heading = "Education" if e.kind == "education" else "Experience"
        if heading != section:
            section = heading
            out.append(rf"\JAsection{{{heading}}}")
        org = f"{e.org}, {e.location}" if e.location else e.org
        out.append(rf"\JArole{{{esc(e.title)}}}{{{esc(org)}}}{{{esc(_span(e))}}}")
        bullets = [b for b in e.bullets if keep is None or e.kind == "education" or b.id in keep]
        if bullets:
            out.append(r"\begin{JAbullets}")
            out += [rf"\JAbullet{{{esc(_bullet_text(b, used))}}}" for b in bullets]
            out.append(r"\end{JAbullets}")
    return "\n".join(out)


def render_resume_latex(
    profile: Profile,
    rewrites: list[BulletRewrite],
    faithfulness: dict[str, FaithfulnessResult],
    *,
    template: str,
    max_bullets: int | None = None,
) -> str:
    """Return the full .tex source: the template with its marker line replaced by the body."""
    check_template(template)
    code = _strip_comments(template)
    rich = all(_defines_command(code, c) for c in RICH_COMMANDS)
    body = _render_body(profile, rewrites, faithfulness, max_bullets, rich=rich)
    lines = [body if line.strip() == BODY_MARKER else line for line in template.splitlines()]
    return "\n".join(lines) + "\n"


def recheck_rewrites(
    rewrites: list[BulletRewrite], profile: Profile
) -> dict[str, FaithfulnessResult]:
    """Re-run the fact check against the CURRENT profile (used when regenerating the .tex)."""
    index = profile.bullet_index()
    vocab = build_vocabulary(profile)
    out: dict[str, FaithfulnessResult] = {}
    for rw in rewrites:
        if rw.source_bullet_id not in out:
            entry = index.get(rw.source_bullet_id)
            out[rw.source_bullet_id] = check_rewrite(entry[1] if entry else None, rw.suggested, vocab)
    return out


def write_resume_tex(
    settings: Settings,
    folder: Path,
    profile: Profile,
    rewrites: list[BulletRewrite],
    faithfulness: dict[str, FaithfulnessResult],
    max_bullets: int | None = None,
) -> Path:
    """Write ``resume.tex`` into a packet folder. Hand edits are never lost silently.

    If a different resume.tex already exists it is first copied to
    ``resume.prev.tex`` (one generation back).
    """
    template = load_template(settings.path(settings.resume.template))
    text = render_resume_latex(profile, rewrites, faithfulness, template=template, max_bullets=max_bullets)
    target = folder / TEX_NAME
    if target.exists():
        if target.read_text(encoding="utf-8") == text:
            return target
        shutil.copyfile(target, folder / "resume.prev.tex")
        log.warning("%s changed; the previous version is saved as resume.prev.tex", target.name)
    target.write_text(text, encoding="utf-8")
    return target


def regenerate_tex(settings: Settings, folder: Path, profile: Profile) -> Path:
    """Rebuild resume.tex from packet.json and the current profile, without any LLM call."""
    packet_file = folder / "packet.json"
    try:
        packet = from_dict(Packet, json.loads(packet_file.read_text(encoding="utf-8")))
    except (OSError, ValueError, ValidationError) as e:
        raise LatexError(f"cannot read {packet_file}: {e}") from None
    rewrites = packet.bullets.rewrites
    return write_resume_tex(settings, folder, profile, rewrites, recheck_rewrites(rewrites, profile))


# ---------------------------------------------------------------------- compiling


@dataclass
class CompileResult:
    ok: bool
    message: str
    engine: str = ""
    pdf_path: Path | None = None
    pages: int | None = None
    warnings: list[str] = field(default_factory=list)


def find_engine(
    preference: str, *, which: Callable[[str], str | None] | None = None
) -> tuple[str, str] | None:
    """(engine name, absolute path) for the configured engine, or None if not installed."""
    which = which or shutil.which  # looked up at call time so tests can substitute it
    if preference != "auto" and preference not in ENGINES:
        raise LatexError(f"unknown [resume] engine {preference!r}; use auto or one of {', '.join(ENGINES)}")
    for name in AUTO_ORDER if preference == "auto" else (preference,):
        path = which(name)
        if path:
            return name, path
    return None


def engine_command(engine: str, exe: str, tex_name: str) -> list[str]:
    """The exact argv. Shell escape is disabled so the document cannot run programs."""
    if engine == "tectonic":
        return [exe, "--untrusted", tex_name]
    return [exe, "-interaction=nonstopmode", "-halt-on-error", "-no-shell-escape", tex_name]


_PAGES_RE = re.compile(r"Output written on .*?\((\d+) pages?")
_MISSING_FILE_RE = re.compile(r"File [`'\"](.+?)['`\"] not found")


def _page_count(log_text: str) -> int | None:
    m = _PAGES_RE.search(log_text)
    return int(m.group(1)) if m else None


def _explain_failure(engine: str, log_text: str, output: str, log_path: Path) -> str:
    text = log_text or output
    first = next(
        (ln.strip() for ln in text.splitlines() if ln.startswith("!") or ln.lower().startswith("error")),
        "no error line found",
    )
    msg = f"{engine} failed: {first}"
    if (m := _MISSING_FILE_RE.search(text)):
        name = m.group(1)
        msg += (f". Missing file {name}: install the package that provides it "
                f"(TeX Live: sudo tlmgr install {Path(name).stem})")
    elif "Unicode character" in text:
        msg += ". A character is not supported by this engine; set [resume] engine = \"xelatex\""
    if log_text:
        msg += f" (full log: {log_path})"
    return msg


def compile_tex(
    tex_path: Path,
    settings: ResumeSettings,
    *,
    which: Callable[[str], str | None] | None = None,
    runner: Callable[..., subprocess.CompletedProcess] | None = None,
) -> CompileResult:
    """Compile ``tex_path`` next to itself. Never raises for a failed compile."""
    runner = runner or subprocess.run
    found = find_engine(settings.engine, which=which)
    if found is None:
        return CompileResult(False, NO_ENGINE_HELP)
    engine, exe = found
    folder = tex_path.parent
    pdf = tex_path.with_suffix(".pdf")
    log_path = tex_path.with_suffix(".log")
    started = time.time() - 1  # guards against mistaking an old PDF for a fresh one
    try:
        proc = runner(
            engine_command(engine, exe, tex_path.name),
            cwd=folder, capture_output=True, text=True, errors="replace",
            timeout=settings.timeout, stdin=subprocess.DEVNULL, check=False,
        )
    except subprocess.TimeoutExpired:
        return CompileResult(False, f"{engine} timed out after {settings.timeout:.0f}s and was stopped", engine)
    except OSError as e:
        return CompileResult(False, f"could not run {engine}: {type(e).__name__}", engine)

    log_text = log_path.read_text(encoding="utf-8", errors="replace") if log_path.exists() else ""
    for suffix in _AUX_SUFFIXES:
        tex_path.with_suffix(suffix).unlink(missing_ok=True)
    fresh = pdf.is_file() and pdf.stat().st_mtime >= started
    if proc.returncode != 0 or not fresh:
        output = f"{proc.stdout or ''}\n{proc.stderr or ''}"
        return CompileResult(False, _explain_failure(engine, log_text, output, log_path), engine)

    pages = _page_count(log_text)
    warnings: list[str] = []
    if settings.page_limit and pages is not None and pages > settings.page_limit:
        warnings.append(
            f"resume is {pages} pages (limit {settings.page_limit}): shorten bullets or tighten the template"
        )
    return CompileResult(True, f"built {pdf.name} with {engine}", engine, pdf, pages, warnings)


def compile_resume(settings: Settings, folder: Path, **kwargs) -> CompileResult:
    """Compile the resume.tex in a packet folder (respecting ``[resume] compile``)."""
    tex = folder / TEX_NAME
    if not tex.is_file():
        raise LatexError(f"{tex} not found; run `./run packet <ref>` first (or `./run resume <ref> --regenerate`)")
    if not settings.resume.compile:
        return CompileResult(False, "compiling is disabled ([resume] compile = false); resume.tex was written")
    return compile_tex(tex, settings.resume, **kwargs)


# ------------------------------------------------------------------ setup check

_TRICKY = Experience(
    id="latex-check",
    kind="project",
    title=r"Escaping check \input{/etc/passwd} & 50% #1 _x_ ^^5c $x$",
    org="Org {braces} ~tilde~",
    start="2026-01",
    end="2026-02",
    bullets=[
        Bullet(
            id="latex-check-1",
            text=("Unicode: café, naïve, “quotes”, an em\u2014dash, 5\u00d7 faster, \u2265 3, "
                  "emoji \U0001f680 is dropped, 100% done, a_b, #tag, <tag>, | pipe, back\\slash, "
                  "https://example.test/a_b?c=1&d=2#e"),
        )
    ],
)


def self_test(
    settings: Settings,
    profile: Profile,
    out_dir: Path,
    *,
    which: Callable[[str], str | None] | None = None,
    runner: Callable[..., subprocess.CompletedProcess] | None = None,
) -> CompileResult:
    """Build the user's real profile plus one deliberately nasty entry.

    Checks the template, the engine, the packages and the escaping on THIS
    machine, so problems show up before a real application does.
    """
    out_dir.mkdir(parents=True, exist_ok=True)
    template = load_template(settings.path(settings.resume.template))
    probe = dataclasses.replace(profile, experiences=[*profile.experiences, _TRICKY])
    tex = out_dir / TEX_NAME
    tex.write_text(render_resume_latex(probe, [], {}, template=template), encoding="utf-8")
    no_limit = dataclasses.replace(settings.resume, page_limit=0)  # the probe entry makes it longer
    return compile_tex(tex, no_limit, which=which, runner=runner)


def fit_to_page(settings: Settings, folder: Path, profile: Profile) -> CompileResult:
    """Compile; while the PDF exceeds the page limit, drop the least relevant bullet and recompile.

    Tailored bullets are kept longest, cuts are spread across entries (each keeps
    at least one bullet) and education is never trimmed. Needs a
    compile engine; the result of the last compile is returned.
    """
    result = compile_resume(settings, folder)
    limit = settings.resume.page_limit
    if not result.ok or not limit or result.pages is None or result.pages <= limit:
        return result
    packet_file = folder / "packet.json"
    try:
        packet = from_dict(Packet, json.loads(packet_file.read_text(encoding="utf-8")))
    except (OSError, ValueError, ValidationError):
        return result
    rewrites = packet.bullets.rewrites
    faith = recheck_rewrites(rewrites, profile)
    total = sum(len(e.bullets) for e in profile.experiences if e.kind != "education")
    floor = min_trim_bullets(profile)

    def attempt(keep: int) -> bool:
        nonlocal result
        write_resume_tex(settings, folder, profile, rewrites, faith, max_bullets=keep)
        result = compile_resume(settings, folder)
        return not result.ok or result.pages is None or result.pages <= limit

    for keep in range(total - 1, floor - 1, -1):
        if attempt(keep):
            if result.ok:
                result.warnings.append(f"trimmed to {keep} of {total} bullets to fit {limit} page(s)")
            return result
    if result.ok:  # the last attempt was one bullet per entry and still too long
        result.warnings.append(
            f"does not fit {limit} page{'s' if limit != 1 else ''} with one bullet per entry "
            f"(kept {floor} of {total} bullets); shorten bullets or tighten the template"
        )
    return result
