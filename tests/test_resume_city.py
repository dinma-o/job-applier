import unittest

from job_applier.packet.latex import latex_escape, resume_city


class ResumeCityTests(unittest.TestCase):
    def test_city_forms(self):
        self.assertEqual(resume_city("Toronto, Ontario, Canada"), "Toronto, ON")
        self.assertEqual(resume_city("Riverton, MB"), "Riverton, MB")
        self.assertEqual(resume_city("Vancouver, BC; Toronto, ON"), "Vancouver, BC")
        self.assertEqual(resume_city("Remote - Canada; Toronto, ON"), "Toronto, ON")
        self.assertEqual(resume_city("Montréal, Québec"), "Montréal, QC")

    def test_unknown_keeps_profile(self):
        for raw in ("", "Remote", "Canada", "New York, NY", "2 Locations"):
            self.assertEqual(resume_city(raw), "", raw)

    def test_tilde_renders_as_sim(self):
        self.assertEqual(latex_escape("~7 dB"), r"$\sim$7 dB")


if __name__ == "__main__":
    unittest.main()
