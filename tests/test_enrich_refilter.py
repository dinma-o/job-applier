"""A job kept as 'technical evidence pending' is re-judged as soon as its description loads."""
import unittest
from unittest import mock

from job_applier.pipeline import ingest


class EnrichRefilterTests(unittest.TestCase):
    def test_refilter_runs_after_enrichment_when_criteria_given(self):
        db = mock.MagicMock()
        db.list_jobs.return_value = []
        with mock.patch.object(ingest, "_refilter_changed") as rf:
            ingest.enrich_missing(db, mock.MagicMock(), criteria=object())
            rf.assert_not_called()  # nothing enriched: nothing to re-judge
        rep = ingest.EnrichReport()
        rep.enriched = 1
        with mock.patch.object(ingest, "_refilter_changed") as rf:
            ingest.enrich_missing(db, mock.MagicMock(), criteria="C", report=rep)
            rf.assert_called_once()
            self.assertEqual(rf.call_args.args[1], "C")


if __name__ == "__main__":
    unittest.main()
