"""Deterministic anti-fabrication check for rewritten resume bullets.

The prompt asks the model not to add facts, but that is only a request. This
module enforces it in code: a rewrite passes only if every number and every
technology it mentions is already present in the source bullet (text, tags or
metrics). Failing rewrites are shown to the user as "needs review" and are never
used in the generated resume.

It is intentionally conservative: false positives cost one glance from the user,
false negatives put an invented claim on a resume.
"""

from __future__ import annotations

import re
from decimal import Decimal
from functools import lru_cache

from ..models import Bullet, Profile
from .models import FaithfulnessResult

# ------------------------------------------------------------------ term matching


def _norm(text: str) -> str:
    """Lowercase and treat hyphens as spaces so 'rate-limiting' == 'rate limiting'."""
    return re.sub(r"\s+", " ", text.lower().replace("-", " ")).strip()


@lru_cache(maxsize=2048)
def term_pattern(term: str) -> re.Pattern[str]:
    """Whole-word, case-insensitive pattern for a skill like 'C#' or 'ASP.NET Core'.

    Plain ``\\b`` fails for terms ending in '#' or '+', so the boundaries are
    explicit: no letter/digit/underscore directly before or after. A term ending
    in a letter also must not be followed by '#' or '+' (so 'C' != 'C#').
    """
    t = _norm(term)
    body = r"\s+".join(re.escape(p) for p in t.split(" "))
    tail = r"(?![a-z0-9_])" + (r"(?![#+])" if t[-1:].isalnum() else "")
    return re.compile(r"(?<![a-z0-9_])" + body + tail, re.IGNORECASE)


def mentions(text: str, term: str) -> bool:
    """True if ``term`` appears in ``text`` as a whole word (case-insensitive)."""
    return bool(term.strip()) and bool(term_pattern(term).search(_norm(text)))


# ------------------------------------------------------------------------ numbers

_NUM_RE = re.compile(
    r"(?<![A-Za-z0-9.])(\d{1,3}(?:,\d{3})+|\d+)(\.\d+)?\s?"
    r"(%|percent\b|k\b|m\b|million\b|billion\b|b\b|x\b)?",
    re.IGNORECASE,
)
_MULT = {"k": 1_000, "m": 1_000_000, "million": 1_000_000, "b": 10**9, "billion": 10**9}
# Spelled-out numbers count as support when they appear in the SOURCE only.
_WORD_NUMS = {
    "one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7,
    "eight": 8, "nine": 9, "ten": 10, "eleven": 11, "twelve": 12, "twenty": 20,
    "thirty": 30, "fifty": 50, "hundred": 100, "thousand": 1000,
}


def extract_numbers(text: str) -> set[tuple[str, str]]:
    """Normalized (value, marker) pairs: '40k' and '40,000' both -> ('40000', '')."""
    out: set[tuple[str, str]] = set()
    for m in _NUM_RE.finditer(text):
        value = Decimal(m.group(1).replace(",", "") + (m.group(2) or ""))
        suffix = (m.group(3) or "").lower()
        marker = ""
        if suffix in ("%", "percent"):
            marker = "%"
        elif suffix == "x":
            marker = "x"
        elif suffix in _MULT:
            value *= _MULT[suffix]
        out.add((format(value.normalize(), "f"), marker))
    return out


def _source_numbers(original: Bullet) -> set[tuple[str, str]]:
    blob = " ".join([original.text, *original.metrics])
    nums = extract_numbers(blob)
    for word in re.findall(r"[a-z]+", blob.lower()):
        if word in _WORD_NUMS:
            nums.add((str(_WORD_NUMS[word]), ""))
    return nums


# --------------------------------------------------------------------- tech tokens

_CAMEL_RE = re.compile(r"\b[A-Za-z0-9]*[a-z][A-Z][A-Za-z0-9]*\b")
_CAPS_RE = re.compile(r"\b[A-Z]{2,}[A-Z0-9]*\b")
_SPECIAL_RE = re.compile(
    r"(?<![A-Za-z0-9])(?:"
    r"[A-Za-z][A-Za-z0-9]*(?:\.[A-Za-z0-9]+)+"  # Node.js, ASP.NET
    r"|[A-Za-z][A-Za-z0-9]*(?:#|\+\+)"  # C#, C++
    r"|\.[A-Za-z]{2,}"  # .NET
    r")"
)
# Plain-word tech names the CamelCase/ALLCAPS heuristics cannot see. Checked in
# addition to the profile vocabulary so "Kubernetes" cannot slip in just because
# the candidate never listed it. Unambiguous names only (no "go", "rust").
_COMMON_TECH = {
    "kubernetes", "k8s", "terraform", "kafka", "hadoop", "airflow", "java",
    "kotlin", "scala", "ruby", "django", "flask", "angular", "vue", "svelte",
    "mongodb", "mysql", "cassandra", "elasticsearch", "graphql", "grpc", "jenkins",
    "ansible", "azure", "gcp", "aws", "snowflake", "tensorflow", "pytorch", "rabbitmq",
    "nginx", "linux", "golang", "php", "nosql", "prometheus", "grafana", "datadog",
    "firebase", "flutter", "docker", "redis", "postgresql",
}
_NOT_TECH = {"e.g", "i.e", "etc", "us", "uk", "usa", "eu", "ceo", "cto", "vp", "hr", "pm", "am", "ok"}


def _tech_tokens(text: str) -> set[str]:
    found: set[str] = set()
    for rx in (_CAMEL_RE, _CAPS_RE, _SPECIAL_RE):
        found.update(m.group(0) for m in rx.finditer(text))
    return {t for t in found if t.lower() not in _NOT_TECH}


# ----------------------------------------------------------------------- public API


def build_vocabulary(profile: Profile) -> set[str]:
    """Every tag and skill in the profile, lowercased."""
    vocab: set[str] = set()
    for items in profile.skills.values():
        vocab.update(_norm(s) for s in items if s.strip())
    for _exp, bullet in profile.bullet_index().values():
        vocab.update(_norm(t) for t in bullet.tags if t.strip())
    return vocab


def check_rewrite(
    original: Bullet | None, suggested: str, vocabulary: set[str]
) -> FaithfulnessResult:
    """Pass only if ``suggested`` adds no number or technology missing from ``original``."""
    if original is None:
        return FaithfulnessResult(ok=False, unsupported=["unknown bullet id"])

    unsupported: list[str] = []
    source_text = " ".join([original.text, *original.tags, *original.metrics])

    # 1) numbers
    allowed = _source_numbers(original)
    for value, marker in sorted(extract_numbers(suggested)):
        if (value, marker) not in allowed:
            shown = f"{value}{marker}"
            unsupported.append(f"number {shown} not in source bullet")

    # 2) known skills/tags from the profile
    for term in sorted(vocabulary | _COMMON_TECH):
        if mentions(suggested, term) and not mentions(source_text, term):
            unsupported.append(f"mentions {term}, not in source bullet")

    # 3) tech-looking tokens that are not in the vocabulary at all (vocabulary
    #    terms were already judged in step 2)
    for tok in sorted(_tech_tokens(suggested)):
        if _norm(tok) in vocabulary or mentions(source_text, tok):
            continue
        unsupported.append(f"mentions {tok}, unrecognized technology not in source bullet")

    return FaithfulnessResult(ok=not unsupported, unsupported=unsupported)
