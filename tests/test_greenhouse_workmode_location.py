"""Greenhouse boards that put only a work mode ("Hybrid") in location.name keep their places elsewhere (A119)."""

from __future__ import annotations

import json
import unittest
from pathlib import Path

from job_applier.fetchers.greenhouse import _real_location, _to_job
from job_applier.models import Company, Job
from job_applier.pipeline.filter import location_status
import tomllib

from job_applier.models import Criteria
from job_applier.validation import from_dict

FIX = Path(__file__).parent / "fixtures" / "greenhouse_workmode_location.json"
ROOT = Path(__file__).resolve().parents[1]


class WorkModeLocation(unittest.TestCase):
    def setUp(self):
        self.rec = json.loads(FIX.read_text())["jobs"][0]
        self.company = Company(company_id="acme", name="Acme")

    def test_metadata_places_replace_a_bare_work_mode(self):
        job = _to_job(self.company, self.rec)
        self.assertIn("Toronto, Canada", job.location)
        self.assertNotEqual(job.location, "Hybrid")

    def test_a_real_location_is_kept(self):
        self.assertEqual(_real_location({"location": {"name": "Toronto, ON"}}, "Toronto, ON"), "Toronto, ON")

    def test_offices_are_the_fallback(self):
        rec = {"offices": [{"name": "Toronto", "location": "Toronto, Ontario, Canada"}]}
        self.assertEqual(_real_location(rec, "Distributed"), "Toronto, Ontario, Canada")

    def test_nothing_else_keeps_the_mode(self):
        self.assertEqual(_real_location({}, "Hybrid"), "Hybrid")

    def test_canada_rule_now_accepts_it(self):
        criteria = from_dict(Criteria, tomllib.loads((ROOT / "config" / "criteria.toml").read_text()), path="criteria")
        job = _to_job(self.company, self.rec)
        self.assertEqual(location_status(job, criteria), "ok")


if __name__ == "__main__":
    unittest.main()
