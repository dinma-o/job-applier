"""The large-employer systems (A117) are registered and recognised by both detectors."""

from __future__ import annotations

import unittest

from job_applier.boards import detect as bdt
from job_applier.discovery.detect import detect_from_url
from job_applier.fetchers import systems
from job_applier.fetchers.registry import get_fetcher
from job_applier.models import AtsType


class Wiring(unittest.TestCase):
    def test_every_system_has_a_fetcher_of_its_own_type(self):
        for ats, _ in systems.SYSTEMS:
            f = get_fetcher(ats)
            self.assertIsNotNone(f, ats)
            self.assertEqual(f.ats_type, ats)
            self.assertIn(ats, bdt.API_TYPES)

    def test_urls_that_name_the_system(self):
        cases = {
            "https://secure.collage.co/jobs/acme": (AtsType.COLLAGE, {"token": "acme"}),
            "https://acme.eightfold.ai/careers": (AtsType.EIGHTFOLD, None),
            "https://recruiting.ultipro.ca/ACM5000ACME/JobBoard/664818ff-3594-4bec-9f30-3394e59e19f3/": (AtsType.ULTIPRO, None),
            "https://jobs.dayforcehcm.com/en-CA/acme/AcmeSite": (AtsType.DAYFORCE, None),
            "https://www.amazon.jobs/en/": (AtsType.AMAZON, {}),
            "https://abcd.fa.us2.oraclecloud.com/hcmUI/CandidateExperience/en/sites/CX_1": (AtsType.ORACLE_HCM, None),
        }
        for url, (ats, cfg) in cases.items():
            got = detect_from_url(url)
            self.assertEqual(got[0], ats, url)
            if cfg is not None:
                self.assertEqual(got[1], cfg)

    def test_plain_sites_are_not_claimed(self):
        self.assertIsNone(systems.from_url("https://www.example.com/careers"))
        self.assertEqual(systems.from_page("<html><body>Careers</body></html>", "https://www.example.com/careers"), [])
        self.assertEqual(detect_from_url("https://jobs.lever.co/acme")[0], AtsType.LEVER)

    def test_page_markers_become_a_supported_board_detection(self):
        html = '<link href="https://rmkcdn.successfactors.com/abc/main.css"><table><tr class="data-row"></tr></table>'
        found = bdt.detect(html, "https://jobs.acme.com/search/")
        self.assertTrue(found and found[0].supported)
        self.assertEqual(found[0].ats_type, AtsType.SUCCESSFACTORS)
        self.assertEqual(found[0].config, {"host": "jobs.acme.com"})


if __name__ == "__main__":
    unittest.main()
