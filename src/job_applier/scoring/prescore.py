"""Free keyword pre-score: rank jobs by overlap with the profile before any LLM call.

Only a cost gate. It never decides fit; jobs below the cutoff stay PASSED_FILTER
and are simply not sent to the model this run.
"""

from __future__ import annotations

import re

from ..models import Job, Profile

_TITLE_WEIGHT = 3


def profile_terms(profile: Profile) -> list[str]:
    """Distinct skill/tag terms from the profile, lowercased. Single letters are dropped."""
    raw: set[str] = set()
    for items in profile.skills.values():
        raw.update(items)
    for exp in profile.experiences:
        for b in exp.bullets:
            raw.update(b.tags)
    terms: set[str] = set()
    for item in raw:
        item = item.strip().lower()
        if len(item) >= 2:
            terms.add(item)
        if "/" in item:  # "c/c++" -> "c++"
            terms.update(p for p in item.split("/") if len(p) >= 2)
    return sorted(terms)


def _pattern(term: str) -> re.Pattern[str]:
    # Boundaries that keep "c" out of "c++" and "java" out of "javascript".
    return re.compile(r"(?<![\w+#])" + re.escape(term) + r"(?![\w+#])", re.IGNORECASE)


class PreScorer:
    def __init__(self, profile: Profile):
        self._patterns = [(t, _pattern(t)) for t in profile_terms(profile)]
        self.cache_key = hash(tuple(t for t, _ in self._patterns))  # same profile terms -> same scores (rank memo)
        self._shown: dict[str, str] = {}  # lowercase term -> the way the owner wrote it
        raws = [i for items in profile.skills.values() for i in items]
        raws += [t for e in profile.experiences for b in e.bullets for t in b.tags]
        for r in raws:
            r = r.strip()
            self._shown.setdefault(r.lower(), r)
            for part in r.split("/"):
                self._shown.setdefault(part.strip().lower(), part.strip())

    def __call__(self, job: Job) -> int:
        return self.score(job)

    def matched(self, job: Job) -> list[str]:
        """Profile terms found in the role, title hits first, written the way the owner wrote them."""
        title, body = job.title, job.description_text
        hit_t = [t for t, p in self._patterns if p.search(title)]
        hit_b = [t for t, p in self._patterns if t not in hit_t and p.search(body)]
        return [self._shown.get(t, t) for t in hit_t + hit_b]

    def score(self, job: Job) -> int:
        """Number of distinct profile terms found; title hits count extra."""
        title, body = job.title, job.description_text
        total = 0
        for _term, pat in self._patterns:
            if pat.search(title):
                total += _TITLE_WEIGHT
            elif pat.search(body):
                total += 1
        return total
