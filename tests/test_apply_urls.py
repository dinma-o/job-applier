import unittest

from job_applier import autoapply as aa
from job_applier.models import Company, Job
import dataclasses


def _job(source, url, sid, apply_url=""):
    fields = {f.name for f in dataclasses.fields(Job)}
    kw = dict(job_id="j1", company_id="c1", source=source, source_job_id=sid, title="T", url=url, apply_url=apply_url)
    return Job(**{k: v for k, v in kw.items() if k in fields})


def _co(**kw):
    return Company(company_id="c1", name="Co", **kw)


UID = "123e4567-e89b-12d3-a456-426614174000"


class ApplicationUrlTests(unittest.TestCase):
    def test_hibob_root(self):
        j = _job("browser", "https://acme.careers.hibob.com/", UID)
        self.assertEqual(aa.application_url(j, _co()), f"https://acme.careers.hibob.com/jobs/{UID}")

    def test_ukg_board_root(self):
        base = "https://recruiting.ultipro.ca/ACM1/JobBoard/" + UID
        j = _job("browser", base, UID)
        self.assertEqual(aa.application_url(j, _co()), f"{base}/OpportunityDetail?opportunityId={UID}")

    def test_collage_strips_apply(self):
        j = _job("browser", "https://secure.collage.co/jobs/acme/42/apply", "42")
        self.assertEqual(aa.application_url(j, _co()), "https://secure.collage.co/jobs/acme/42")

    def test_greenhouse_old_board_to_hosted(self):
        j = _job("browser", "https://boards.greenhouse.io/acme/jobs/777?gh_src=x", "777")
        self.assertEqual(aa.application_url(j, _co()), "https://job-boards.greenhouse.io/acme/jobs/777")

    def test_greenhouse_own_site_uses_token(self):
        j = _job("greenhouse", "https://acme.com/jobs?gh_jid=777", "777")
        c = _co(ats_config={"token": "acme"})
        self.assertEqual(aa.application_url(j, c), "https://job-boards.greenhouse.io/acme/jobs/777")

    def test_plain_url_unchanged(self):
        j = _job("lever", "https://jobs.lever.co/acme/abc/apply", "abc")
        self.assertEqual(aa.application_url(j, _co()), "https://jobs.lever.co/acme/abc/apply")

    def test_list_url_kept_not_raised(self):
        j = _job("browser", "https://example.com/", "x")
        self.assertEqual(aa.application_url(j, _co()), "https://example.com/")


if __name__ == "__main__":
    unittest.main()
