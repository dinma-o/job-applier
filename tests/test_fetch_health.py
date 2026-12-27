"""Fetch health: went_quiet / never_read / thin / failing classification, grouping, and the owner-facing guarantees.

Temp DB, fake companies, no network.
"""

from __future__ import annotations

import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from job_applier import cli, fetch_health as fh
from job_applier.db import EMPTY_FETCH, SUSPECT_ZERO, Database
from job_applier.models import AtsType, Company, LinkStatus


def add(db, cid, runs, *, ats=AtsType.OTHER_ATS, cfg=None, size="", priority="", status=LinkStatus.OK):
    db.upsert_company(Company(company_id=cid, name=cid.title(), careers_url=f"https://{cid}.example.com/careers",
                              ats_type=ats, ats_config=cfg or {}, size=size, priority=priority, link_status=status))
    for ok, n, err in runs:
        db.record_fetch_run(cid, started_at="2026-12-01T00:00:00Z", ok=ok, job_count=n, error=err)


GOOD = lambda n: (True, n, "")  # noqa: E731
EMPTY = (True, 0, EMPTY_FETCH)
SUSPECT = (False, 0, f"{SUSPECT_ZERO}: returned 0 jobs (last good run: 9)")
FAIL = (False, 0, "HTTP 500")


class HealthTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db = Database(Path(self.tmp.name) / "t.db")
        self.addCleanup(self.db.close)

    def states(self):
        return {i.company_id: i for i in fh.analyse(self.db)}

    def test_went_quiet_includes_believed_empty_after_suspect_zero(self):
        add(self.db, "a", [GOOD(9), SUSPECT, SUSPECT, EMPTY, EMPTY], cfg={"host": "rmkcdn.successfactors.com"})
        add(self.db, "b", [GOOD(9), SUSPECT, GOOD(4)])  # recovered
        s = self.states()
        self.assertEqual(s["a"].state, fh.WENT_QUIET)
        self.assertEqual(s["a"].system, "successfactors")
        self.assertTrue(s["a"].expected)
        self.assertEqual(s["b"].state, fh.OK)

    def test_never_read_needs_enough_checks(self):
        add(self.db, "a", [EMPTY] * 5, size="Large")
        add(self.db, "b", [EMPTY] * 4)
        s = self.states()
        self.assertEqual(s["a"].state, fh.NEVER_READ)
        self.assertEqual(s["b"].state, fh.OK)
        self.assertIn("a", fh.flagged_ids(list(s.values())))
        self.assertNotIn("b", fh.flagged_ids(list(s.values())))

    def test_failing_and_unchecked(self):
        add(self.db, "a", [GOOD(5), FAIL, FAIL, FAIL])
        add(self.db, "b", [])
        s = self.states()
        self.assertEqual(s["a"].state, fh.FAILING)
        self.assertEqual(s["b"].state, fh.UNCHECKED)

    def test_offline_runs_are_ignored(self):
        add(self.db, "a", [GOOD(5), (False, 0, "its site does not resolve in DNS (dead domain?), while other sites were reachable")] * 4)
        self.assertEqual(self.states()["a"].state, fh.OK)

    def test_thin_big_board_and_browser_site(self):
        add(self.db, "a", [GOOD(200), GOOD(3), GOOD(2), GOOD(4)])
        add(self.db, "b", [GOOD(2)], cfg={"fetch_mode": "browser"}, size="Large")
        add(self.db, "c", [GOOD(2)], cfg={"fetch_mode": "browser"}, size="Startup")
        s = self.states()
        self.assertEqual(s["a"].state, fh.THIN)
        self.assertEqual(s["b"].state, fh.THIN)
        self.assertEqual(s["c"].state, fh.OK)

    def test_bot_blocked_goes_to_neutral_bucket_and_grouping(self):
        add(self.db, "a", [EMPTY] * 5, ats=AtsType.UNKNOWN, cfg={"fetch_mode": "browser"}, status=LinkStatus.BOT_BLOCKED)
        add(self.db, "b", [EMPTY] * 5, cfg={"host": "x.successfactors.com"})
        add(self.db, "c", [EMPTY] * 5, cfg={"host": "y.successfactors.com"})
        g = fh.by_system(fh.analyse(self.db))
        self.assertEqual(g["successfactors"], {fh.NEVER_READ: 2})
        self.assertEqual(g[fh.LEARNED_BROWSER], {fh.NEVER_READ: 1})
        self.assertEqual(next(iter(g)), "successfactors")  # worst first

    def test_cli_report_and_json(self):
        add(self.db, "a", [GOOD(9), EMPTY, EMPTY, EMPTY])
        ctx = SimpleNamespace(db=self.db, args=SimpleNamespace(json=False, brief=False))
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            self.assertEqual(cli.cmd_health(ctx), 0)
            ctx.args.json = True
            cli.cmd_health(ctx)
        text = buf.getvalue()
        self.assertIn("went_quiet 1", text)
        self.assertEqual(json.loads(text[text.index("{"):])["counts"]["went_quiet"], 1)

    def test_summary_is_counts_only_and_not_read_by_owner_surfaces(self):
        add(self.db, "a", [GOOD(9), EMPTY, EMPTY, EMPTY])
        h = fh.health_for_db(self.db)
        self.assertEqual(h["counts"]["went_quiet"], 1)
        self.assertEqual(set(h), {"counts", "expected_empty"})
        src = Path(fh.__file__).parent
        for p in list((src / "web").glob("*.py")) + [src / "dashboard.py", src / "checks.py"]:
            self.assertNotIn('"health"', p.read_text(), p.name)

    def test_repair_candidates_include_believed_empty_large_employer(self):
        from datetime import datetime, timezone
        from job_applier.boards.overrides import OverrideStore
        from job_applier.boards import repair
        from job_applier.config import BoardsSettings
        add(self.db, "a", [GOOD(9), EMPTY, EMPTY, EMPTY], size="Large")
        store = OverrideStore(Path(self.tmp.name) / "ov.json")
        store.set_status("a", {"status": "no_openings"})
        settings = SimpleNamespace(boards=BoardsSettings(), data_dir=Path(self.tmp.name))
        cands = repair.find_candidates(self.db, store, settings, datetime(2026, 12, 20, tzinfo=timezone.utc))
        self.assertEqual([(c.company.company_id, c.revalidate) for c in cands], [("a", True)])


if __name__ == "__main__":
    unittest.main()
