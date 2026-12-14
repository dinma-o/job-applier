"""Tests for sheets: xlsx reader/writer, csv, company import, workbook export/import (no network)."""

from __future__ import annotations

import tempfile
import unittest
import zipfile
from pathlib import Path

from job_applier.db import Database
from job_applier.models import (
    AppStatus, AtsType, Company, Job, LinkStatus, ReqStatus, RequirementAssessment,
    ScoreAssessment, ScoreResult, Stage, Tier,
)
from job_applier.sheets import csvio, sync, xlsx
from job_applier.sheets.safety import unescape_cell
from job_applier.sheets.xlsx import Cell, Link, read_xlsx, write_xlsx


def vals(rows):
    return [[c.value for c in r] for r in rows]


class XlsxTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_round_trip(self):
        p = self.dir / "a.xlsx"
        write_xlsx(p, {
            "One": [["h1", "h2", "h3"], ["x", 3, 2.5], [True, Link("open", "https://e.com/a?b=1&c=2"), None]],
            "Two": [["only"], ["row"]],
        })
        got = read_xlsx(p)
        self.assertEqual(list(got), ["One", "Two"])
        one = got["One"]
        self.assertEqual(vals(one)[0], ["h1", "h2", "h3"])
        self.assertEqual(vals(one)[1], ["x", "3", "2.5"])
        self.assertEqual(one[2][0].value, "TRUE")
        self.assertEqual(one[2][1], Cell("open", "https://e.com/a?b=1&c=2"))
        self.assertEqual(vals(got["Two"]), [["only"], ["row"]])

    def test_formula_escape_and_unsafe_content(self):
        p = self.dir / "a.xlsx"
        write_xlsx(p, {"S": [["h"], ["=1+1"], ["\x00=HYPERLINK(1)"], ["a\x01b"], [Link("t", "javascript:alert(1)")]]})
        rows = read_xlsx(p)["S"]
        self.assertEqual(rows[1][0].value, "'=1+1")
        self.assertEqual(unescape_cell(rows[1][0].value), "=1+1")
        self.assertEqual(rows[2][0].value, "'=HYPERLINK(1)")
        self.assertEqual(rows[3][0].value, "ab")
        self.assertEqual(rows[4][0], Cell("t", ""))  # non-http URL stays plain text

    def test_sheet_name_sanitized(self):
        p = self.dir / "a.xlsx"
        write_xlsx(p, {"a/b:c*?[x]" + "z" * 40: [["h"]]})
        name = next(iter(read_xlsx(p)))
        self.assertLessEqual(len(name), 31)
        self.assertNotRegex(name, r"[\[\]:*?/\\]")

    def _build(self, path: Path, *, sheet_xml: str, rels: str | None, extra=None):
        main = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
        r = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
        with zipfile.ZipFile(path, "w") as z:
            z.writestr("xl/workbook.xml",
                       f'<workbook xmlns="{main}" xmlns:r="{r}"><sheets>'
                       f'<sheet name="Data" sheetId="1" r:id="rId7"/></sheets></workbook>')
            z.writestr("xl/_rels/workbook.xml.rels",
                       '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
                       '<Relationship Id="rId7" Type="x/worksheet" Target="worksheets/data_sheet.xml"/>'
                       '<Relationship Id="rId8" Type="x/sharedStrings" Target="sharedStrings.xml"/></Relationships>')
            z.writestr("xl/sharedStrings.xml",
                       f'<sst xmlns="{main}"><si><t>Company</t></si>'
                       '<si><r><t>Acme </t></r><r><t>Corp</t></r></si><si><t>Careers</t></si>'
                       '<si><t>Beta</t></si></sst>')
            z.writestr("xl/worksheets/data_sheet.xml", sheet_xml.replace("MAIN", main).replace("RNS", r))
            if rels:
                z.writestr("xl/worksheets/_rels/data_sheet.xml.rels", rels)
            for n, d in (extra or {}).items():
                z.writestr(n, d)

    def test_hand_built_workbook(self):
        sheet = (
            '<worksheet xmlns="MAIN" xmlns:r="RNS"><sheetData>'
            '<row r="1"><c r="A1" t="s"><v>0</v></c><c r="C1" t="s"><v>2</v></c></row>'
            '<row r="2"><c r="A2" t="s"><v>1</v></c><c r="C2" t="b"><v>1</v></c></row>'
            '<row r="3"><c r="A3" t="s"><v>3</v></c>'
            '<c r="B3" t="str"><f>HYPERLINK("https://beta.example/jobs","Jobs")</f><v>Jobs</v></c>'
            '<c r="D3"><v>42.0</v></c></row>'
            '<row r="5"><c r="B5" t="inlineStr"><is><t>inline</t></is></c></row>'
            '</sheetData><hyperlinks>'
            '<hyperlink ref="A2:A3" r:id="rId1"/><hyperlink ref="C1" location="Other!A1"/>'
            '</hyperlinks></worksheet>'
        )
        rels = ('<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
                '<Relationship Id="rId1" Type="x/hyperlink" Target="https://acme.example/careers" TargetMode="External"/>'
                '</Relationships>')
        p = self.dir / "h.xlsx"
        self._build(p, sheet_xml=sheet, rels=rels)
        rows = read_xlsx(p)["Data"]
        self.assertEqual(rows[0][0].value, "Company")
        self.assertEqual(rows[0][1], Cell(""))  # padded missing cell
        self.assertEqual(rows[0][2].hyperlink, "#Other!A1")
        self.assertEqual(rows[1][0], Cell("Acme Corp", "https://acme.example/careers"))  # rich text + ref range
        self.assertEqual(rows[1][2].value, "TRUE")
        self.assertEqual(rows[2][0].hyperlink, "https://acme.example/careers")
        self.assertEqual(rows[2][1], Cell("Jobs", "https://beta.example/jobs"))  # HYPERLINK formula
        self.assertEqual(rows[2][2], Cell(""))
        self.assertEqual(rows[2][3].value, "42")  # no ".0"
        self.assertEqual(rows[3], [])  # empty sheet row keeps position
        self.assertEqual(rows[4][1].value, "inline")

    def test_date_serial_rendered_as_iso(self):
        sheet = ('<worksheet xmlns="MAIN"><sheetData><row r="1"><c r="A1" s="1"><v>46361</v></c>'
                 '<c r="B1"><v>46361</v></c></row></sheetData></worksheet>')
        styles = ('<styleSheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
                  '<cellXfs><xf numFmtId="0"/><xf numFmtId="14"/></cellXfs></styleSheet>')
        p = self.dir / "d.xlsx"
        self._build(p, sheet_xml=sheet, rels=None, extra={"xl/styles.xml": styles})
        row = read_xlsx(p)["Data"][0]
        self.assertEqual(row[0].value, "2026-12-05")
        self.assertEqual(row[1].value, "46361")

    def test_zip_bomb_guard(self):
        p = self.dir / "b.xlsx"
        write_xlsx(p, {"S": [["h"], ["x" * 5000]]})
        old = xlsx.MAX_UNCOMPRESSED_BYTES
        xlsx.MAX_UNCOMPRESSED_BYTES = 1000
        try:
            with self.assertRaises(xlsx.XlsxError):
                read_xlsx(p)
        finally:
            xlsx.MAX_UNCOMPRESSED_BYTES = old

    def test_entity_declaration_refused(self):
        p = self.dir / "e.xlsx"
        sheet = '<!DOCTYPE x [<!ENTITY a "b">]><worksheet xmlns="MAIN"><sheetData/></worksheet>'
        self._build(p, sheet_xml=sheet, rels=None)
        with self.assertRaises(xlsx.XlsxError):
            read_xlsx(p)

    def test_not_a_zip(self):
        p = self.dir / "n.xlsx"
        p.write_text("nope")
        with self.assertRaises(xlsx.XlsxError):
            read_xlsx(p)


class CsvTests(unittest.TestCase):
    def test_round_trip(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "a.csv"
            csvio.write_csv(p, [" A ", "B"], [["=cmd", 5], ["x,y\n\"q\"", None]])
            raw = p.read_text(encoding="utf-8")
            self.assertIn("'=cmd", raw)
            rows = csvio.read_csv_dicts(p)
            self.assertEqual(rows[0], {"A": "'=cmd", "B": "5"})
            self.assertEqual(rows[1], {"A": 'x,y\n"q"', "B": ""})
            p.write_bytes(b"\xef\xbb\xbf Name ,Url\nA\n")
            self.assertEqual(csvio.read_csv_dicts(p), [{"Name": "A", "Url": ""}])


class ImportCompaniesTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.db = Database(":memory:")
        self.addCleanup(self.db.close)

    def tearDown(self):
        self.tmp.cleanup()

    def test_csv_import_and_merge(self):
        p = self.dir / "c.csv"
        p.write_text("Company,Careers URL,Priority,Active\nStripe,https://boards.greenhouse.io/stripe,A,\n"
                     "stripe,https://dup.example,B,\nOld Co,https://old.example,C,no\n,https://x.example,,\n"
                     "Bare,bare.example/jobs,,\n")
        rep = sync.import_companies(self.db, p)
        self.assertEqual((rep.added, rep.updated), (3, 0))
        self.assertEqual(len(rep.skipped), 2)
        self.assertFalse(self.db.get_company("old-co").active)
        self.assertEqual(self.db.get_company("bare").careers_url, "https://bare.example/jobs")

        s = self.db.get_company("stripe")
        self.db.upsert_company(Company(
            **{**s.__dict__, "resolved_url": "https://stripe.com/jobs", "ats_type": AtsType.GREENHOUSE,
               "ats_config": {"token": "stripe"}, "link_status": LinkStatus.OK, "last_checked": "2026-01-01",
               "industry": "keep-me"}))
        # same URL: discovery kept; columns absent from the sheet (industry) untouched
        rep = sync.import_companies(self.db, p)
        self.assertEqual(rep.updated, 3)
        s = self.db.get_company("stripe")
        self.assertEqual(s.ats_type, AtsType.GREENHOUSE)
        self.assertEqual(s.industry, "keep-me")
        # changed URL: discovery reset
        p.write_text("Company,Careers URL\nStripe,https://jobs.lever.co/stripe\n")
        sync.import_companies(self.db, p)
        s = self.db.get_company("stripe")
        self.assertEqual(s.careers_url, "https://jobs.lever.co/stripe")
        self.assertEqual((s.resolved_url, s.ats_type, s.ats_config, s.link_status, s.last_checked),
                         ("", AtsType.UNKNOWN, {}, LinkStatus.UNCHECKED, ""))

    def test_embedded_hyperlink_becomes_url(self):
        p = self.dir / "c.xlsx"
        write_xlsx(p, {"Other": [["x"]], "Companies": [
            ["Company", "Careers URL", "Notes on fit"],
            [Link("Airbnb", "https://job-boards.greenhouse.io/airbnb"), "", "fit"],
            ["Plain", "https://plain.example", ""],
            [Link("Evil", "javascript:alert(1)"), "", ""],
            [None, None, None],
        ]})
        rows = sync.read_company_rows(p)
        self.assertEqual(len(rows), 3)
        self.assertEqual(rows[0]["careers_url"], "https://job-boards.greenhouse.io/airbnb")
        self.assertEqual(rows[0]["why_interested"], "fit")
        self.assertEqual(rows[1]["careers_url"], "https://plain.example")
        self.assertEqual(rows[2]["careers_url"], "")
        rep = sync.import_companies(self.db, p)
        self.assertEqual(rep.added, 3)
        self.assertEqual(self.db.get_company("airbnb").careers_url, "https://job-boards.greenhouse.io/airbnb")

    def test_sample_files_agree(self):
        root = Path(__file__).resolve().parent.parent / "samples"
        if not (root / "companies_sample.xlsx").exists():
            self.skipTest("samples not generated")
        x = sync.read_company_rows(root / "companies_sample.xlsx")
        c = sync.read_company_rows(root / "companies_sample.csv")
        self.assertEqual([r["name"] for r in x], [r["name"] for r in c])
        self.assertGreaterEqual(sum(1 for r in x if r["careers_url"]), 3)
        self.assertEqual([r["careers_url"] for r in x], [r["careers_url"] for r in c])


def _score(job_id: str, tier: Tier, pct: float) -> ScoreResult:
    reqs = [RequirementAssessment(f"req{i}", True, ReqStatus.GAP, [], "e", False) for i in range(4)]
    reqs.insert(0, RequirementAssessment("ok", True, ReqStatus.MET, [], "e", False))
    return ScoreResult(job_id, ScoreAssessment(reqs, "Good fit.", []), tier, pct, 1, 0, 4, "m", "v", "h")


class WorkbookRoundTripTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "wb.xlsx"
        self.db = Database(":memory:")
        self.addCleanup(self.db.close)
        self.db.upsert_company(Company("acme", "Acme =Inc"))
        mk = lambda sid, title: Job(Job.make_id("acme", "greenhouse", sid), "acme", "greenhouse", sid, title,
                                    url=f"https://acme.example/{sid}")
        self.a, self.b, self.c, self.d = (mk("1", "=Eng A"), mk("2", "Eng B"), mk("3", "Eng C"), mk("4", "Eng D"))
        self.db.upsert_seen_jobs([self.a, self.b, self.c, self.d])
        self.db.save_score(_score(self.a.job_id, Tier.FIT, 0.83))
        self.db.save_score(_score(self.b.job_id, Tier.STRETCH, 0.6))
        self.db.set_stage(self.d.job_id, Stage.FILTERED_OUT, filter_reason="title")

    def tearDown(self):
        self.tmp.cleanup()

    def _edit(self, sheet, key_col, key, col, value):
        sheets = read_xlsx(self.path)
        out = {n: vals(r) for n, r in sheets.items()}
        rows = out[sheet]
        ki, ci = rows[0].index(key_col), rows[0].index(col)
        for r in rows[1:]:
            r += [""] * (len(rows[0]) - len(r))  # reader trims trailing empty cells
            if r[ki] == key:
                r[ci] = value
                break
        else:
            r = [""] * len(rows[0])
            r[ki] = key
            r[ci] = value
            rows.append(r)
        write_xlsx(self.path, out)

    def test_export_layout(self):
        sync.export_workbook(self.db, self.path)
        s = read_xlsx(self.path)
        self.assertEqual(list(s), ["Jobs", "Applications", "Companies"])
        jobs = s["Jobs"]
        self.assertEqual([c.value for c in jobs[0]], sync.JOB_COLUMNS)
        ids = [r[0].value for r in jobs[1:]]
        self.assertEqual(ids, [self.a.job_id, self.b.job_id, self.c.job_id])  # fit, stretch, unscored
        row = {h: c for h, c in zip(sync.JOB_COLUMNS, jobs[1])}
        self.assertEqual(row["match_pct"].value, "83")
        self.assertEqual(row["decision"].value, "")
        self.assertEqual(row["title"].value, "'=Eng A")
        self.assertEqual(row["url"], Cell("open", "https://acme.example/1"))
        self.assertEqual(row["top_gaps"].value, "req0; req1; req2")
        self.assertEqual(row["summary"].value, "Good fit.")
        self.assertEqual(row["company"].value, "Acme =Inc")
        sync.export_workbook(self.db, self.path, include_filtered=True)
        self.assertEqual(len(read_xlsx(self.path)["Jobs"]), 5)

    def test_decisions_round_trip(self):
        self.assertEqual(sync.import_decisions(self.db, Path(self.tmp.name) / "missing.xlsx"), sync.DecisionReport())
        sync.export_workbook(self.db, self.path)
        self._edit("Jobs", "job_id", self.a.job_id, "decision", "Shortlist")
        self._edit("Jobs", "job_id", self.b.job_id, "decision", "x")
        self._edit("Jobs", "job_id", self.c.job_id, "decision", "applied")
        self._edit("Jobs", "job_id", self.c.job_id, "user_notes", "=call them")
        self._edit("Jobs", "job_id", "acme:greenhouse:ghost", "decision", "skip")
        rep = sync.import_decisions(self.db, self.path)
        self.assertEqual((rep.shortlisted, rep.skipped, rep.applied, rep.notes_updated), (1, 1, 1, 1))
        self.assertEqual(len(rep.unknown), 2)  # summary + "carries a decision" line
        self.assertEqual(rep.stale_with_decision, ["acme:greenhouse:ghost"])
        self.assertEqual(self.db.get_job(self.a.job_id).stage, Stage.SHORTLISTED)
        self.assertEqual(self.db.get_job(self.b.job_id).stage, Stage.SKIPPED)
        self.assertEqual(self.db.get_job(self.c.job_id).user_notes, "=call them")
        app = self.db.get_application(self.c.job_id)
        self.assertEqual((app.company, app.role, app.status, app.next_action), ("Acme =Inc", "Eng C", AppStatus.APPLIED, "Follow up"))
        self.assertTrue(app.date_applied and app.next_action_date > app.date_applied)

        # unchanged re-export/import is a no-op (escaped notes survive the trip)
        sync.export_workbook(self.db, self.path)
        rep = sync.import_decisions(self.db, self.path)
        self.assertEqual((rep.shortlisted, rep.skipped, rep.applied, rep.notes_updated, rep.apps_updated), (0, 0, 0, 0, 0))

        self._edit("Applications", "application_id", self.c.job_id, "status", "Interview")
        self._edit("Applications", "application_id", self.c.job_id, "referral", "Sam")
        self._edit("Applications", "application_id", self.c.job_id, "next_action_date", "2026-12-05")
        rep = sync.import_decisions(self.db, self.path)
        self.assertEqual(rep.apps_updated, 1)
        app = self.db.get_application(self.c.job_id)
        self.assertEqual((app.status, app.referral, app.next_action_date), (AppStatus.INTERVIEW, "Sam", "2026-12-05"))

        self._edit("Applications", "application_id", self.c.job_id, "status", "bogus")
        self._edit("Applications", "application_id", self.c.job_id, "contact", "kim@example.com")
        rep = sync.import_decisions(self.db, self.path)
        self.assertTrue(any("invalid status" in u for u in rep.unknown))
        app = self.db.get_application(self.c.job_id)
        self.assertEqual((app.status, app.contact), (AppStatus.INTERVIEW, "kim@example.com"))

    def test_stale_rows_summarized_and_decisions_preserved(self):
        sync.export_workbook(self.db, self.path)
        for i in range(3):  # no decision: reported once, dropped on rewrite
            self._edit("Jobs", "job_id", f"gone:workday:/job/{i}", "title", "Old")
        self._edit("Jobs", "job_id", "gone:workday:/job/keep", "decision", "shortlist")
        self._edit("Jobs", "job_id", "gone:workday:/job/note", "user_notes", "call them")
        rep = sync.import_decisions(self.db, self.path)
        self.assertEqual(len(rep.stale_ids), 5)
        self.assertEqual(sorted(rep.stale_with_decision),
                         ["gone:workday:/job/keep", "gone:workday:/job/note"])
        self.assertEqual(sum("no longer stored" in u for u in rep.unknown), 1)
        self.assertIn("5 workbook rows refer to jobs no longer stored; ignored", rep.unknown)
        self.assertFalse(any("not in database" in u for u in rep.unknown))
        sync.export_workbook(self.db, self.path)
        rows = vals(read_xlsx(self.path)["Jobs"])
        ids = {r[0]: r for r in rows[1:]}
        self.assertIn("gone:workday:/job/keep", ids)
        self.assertIn("gone:workday:/job/note", ids)
        self.assertFalse(any(f"gone:workday:/job/{i}" in ids for i in range(3)))
        self.assertEqual(ids["gone:workday:/job/keep"][1], "shortlist")
        self.assertEqual(ids["gone:workday:/job/note"][-1], "call them")
        rep2 = sync.import_decisions(self.db, self.path)
        self.assertEqual(len(rep2.stale_ids), 2)
        sync.export_workbook(self.db, self.path)
        self.assertEqual(len(read_xlsx(self.path)["Jobs"]), len(rows))

    def test_companies_tab(self):
        self.db.upsert_company(Company("z", "Z", careers_url="https://z.example", ats_type=AtsType.LEVER,
                                       ats_config={"token": "z"}, active=False))
        sync.export_workbook(self.db, self.path)
        rows = read_xlsx(self.path)["Companies"]
        hdr = [c.value for c in rows[0]]
        z = next(r for r in rows if r[0].value == "z")
        self.assertEqual(z[hdr.index("ats_config")].value, '{"token":"z"}')
        self.assertEqual(z[hdr.index("careers_url")].hyperlink, "https://z.example")
        self.assertEqual(z[hdr.index("active")].value, "no")


if __name__ == "__main__":
    unittest.main()


class EmployerTargetListTests(unittest.TestCase):
    """The 2027 employer target list's own headers must import without renaming anything."""

    HEADER = ("Company,Primary industry,Canada hubs / likely markets,Why it may fit,Relevant role keywords,Priority,"
              "Company profile,Careers / jobs search,Find official careers page,Official careers page,ATS provider,"
              "Link notes,Application status,Last checked,Relevant posting / job ID,Contact / referral,Notes\n")

    def _rows(self, body):
        import tempfile
        from pathlib import Path
        from job_applier.sheets.sync import read_company_rows
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "c.csv"
            p.write_text(self.HEADER + body, encoding="utf-8")
            return read_company_rows(p)

    def test_headers_map_and_extras_fold_into_notes(self):
        rows = self._rows('Acme,Energy,"Toronto; Calgary",Grid analytics,Software Developer; SCADA,P1,Established,'
                          'https://li/x,https://g/x,https://jobs.acme.com/,SuccessFactors,note,Not researched,,,,\n')
        r = rows[0]
        self.assertEqual((r["name"], r["careers_url"], r["priority"], r["industry"], r["hq"], r["size"]),
                         ("Acme", "https://jobs.acme.com/", "P1", "Energy", "Toronto; Calgary", "Established"))
        self.assertEqual(r["why_interested"], "Grid analytics")
        self.assertEqual(r["notes"], "Roles: Software Developer; SCADA | ATS per sheet: SuccessFactors")
        self.assertNotIn("role_keywords", r)

    def test_not_found_url_is_blank_and_search_links_are_not_used_as_careers_url(self):
        r = self._rows("Beta,Energy,Ontario,Why,Dev,P2,Startup,https://li/x,https://g/x,Not found,custom,,,,,,\n")[0]
        self.assertEqual(r["careers_url"], "")
        self.assertEqual(r["notes"], "Roles: Dev")  # a 'custom' ATS hint carries no information

    def test_p_priorities_rank_like_a_b_c(self):
        from job_applier.scoring.scorer import _PRIORITY_RANK
        self.assertEqual([_PRIORITY_RANK[p] for p in ("P1", "P2", "P3")], [_PRIORITY_RANK[p] for p in "ABC"])
