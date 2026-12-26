"""rule_block_cached: identical to rule_block, and a job edit or criteria change never serves a stale verdict."""

from __future__ import annotations

import unittest
from dataclasses import replace

from job_applier.models import Remote
from job_applier.pipeline import filter as flt
from job_applier.pipeline.filter import (criteria_fingerprint, rule_block, rule_block_cached, stretch_flags)

from .test_muse_rules import mk, real

LONG = "You will build services in Python and SQL with Kubernetes, Docker, AWS and Linux. "
JOBS = [
    mk("Software Engineer", desc=LONG),
    mk("Senior Software Engineer", desc=LONG),
    mk("Software Engineer", desc="Requires 7+ years of experience. " + LONG, sid="y7"),
    mk("Software Engineering Intern", desc="Must be currently enrolled as a student returning to school. ", etype="intern", sid="s"),
    mk("Front End Checkout Team Associate", desc="Help customers.", sid="n"),
    mk("Analyst", desc="", sid="nodesc"),
    mk("Software Engineer III", desc=LONG, sid="iii"),
    mk("Data Specialist", desc=LONG * 3, sid="weak", remote=Remote.REMOTE),
]


class RuleBlockCacheTests(unittest.TestCase):
    def setUp(self):
        flt._BLOCK_CACHE.clear()

    def test_cached_equals_uncached_twice(self):
        c = real()
        for rescued in (False, True):
            for j in JOBS:
                want = rule_block(j, c, rescued=rescued)
                for _ in range(2):  # miss, then hit
                    self.assertEqual(rule_block_cached(j, c, rescued=rescued), want, (j.title, rescued))
                    self.assertEqual(rule_block_cached(j, c, rescued=rescued, criteria_key=criteria_fingerprint(c)), want)

    def test_job_edit_invalidates(self):
        c = real()
        j = mk("Software Engineer", desc=LONG, sid="e")
        self.assertEqual(rule_block_cached(j, c), "")
        j.description_text = "Requires 9+ years of experience. " + LONG
        self.assertEqual(rule_block_cached(j, c), rule_block(j, c))
        self.assertNotEqual(rule_block_cached(j, c), "")
        j.title = "Senior Software Engineer"
        self.assertEqual(rule_block_cached(j, c), rule_block(j, c))

    def test_criteria_change_invalidates(self):
        c = real()
        j = mk("Software Engineer", desc="Requires 5 years of experience. " + LONG, sid="c")
        loose = replace(c, max_required_years=10)
        strict = replace(c, max_required_years=3)
        self.assertNotEqual(criteria_fingerprint(loose), criteria_fingerprint(strict))
        self.assertEqual(rule_block_cached(j, loose), rule_block(j, loose))
        self.assertEqual(rule_block_cached(j, strict), rule_block(j, strict))
        self.assertEqual(rule_block_cached(j, loose), "")
        self.assertNotEqual(rule_block_cached(j, strict), "")

    def test_rescued_is_part_of_the_key(self):
        c = real()
        j = mk("Senior Software Engineer", desc=LONG, sid="r")
        self.assertEqual(rule_block_cached(j, c, rescued=False), rule_block(j, c))
        self.assertEqual(rule_block_cached(j, c, rescued=True), rule_block(j, c, rescued=True))

    def test_cache_is_bounded(self):
        c = real()
        old = flt._BLOCK_CACHE_MAX
        flt._BLOCK_CACHE_MAX = 5
        try:
            for i in range(20):
                rule_block_cached(mk("Software Engineer", desc=LONG + str(i), sid=f"b{i}"), c)
            self.assertLessEqual(len(flt._BLOCK_CACHE), 5)
        finally:
            flt._BLOCK_CACHE_MAX = old

    def test_stretch_flags_returns_a_fresh_list(self):
        j = mk("Software Engineer", desc="Security clearance required. " + LONG, sid="f")
        a = stretch_flags(j)
        a.append("x")
        self.assertNotIn("x", stretch_flags(j))


if __name__ == "__main__":
    unittest.main()
