#!/usr/bin/env python3
"""Regenerate the README screenshots from a throwaway DEMO database (fake companies, fake person, no network).

    python3 scripts/make_demo_screenshots.py [--out assets/screenshots] [--keep DIR] [--pages PATH ...]

Needs `pip install playwright && playwright install chromium`. Nothing real is read: it builds a temporary
project root with its own SQLite file, starts the web app in-process on an ephemeral 127.0.0.1 port, signs a
demo device in through the app's own device store, and drives headless Chromium. Never touches ./data.
"""

from __future__ import annotations

import argparse
import shutil
import subprocess
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

from job_applier import app_events  # noqa: E402
from job_applier.apply import session  # noqa: E402
from job_applier.apply.fields import FieldFill, FillPlan  # noqa: E402
from job_applier.config import PaceSettings, Settings  # noqa: E402
from job_applier.db import Database  # noqa: E402
from job_applier.models import AppStatus, Application, Company, Criteria, Job, Remote, Stage, Tier  # noqa: E402
from job_applier.packet import export  # noqa: E402
from job_applier.web import board, server  # noqa: E402

COMPANIES = ["Acme Robotics", "Northwind Data", "Globex Cloud", "Initech", "Umbrella Analytics", "Hooli",
             "Stark Systems", "Wayne Fintech", "Cyberdyne Labs", "Tyrell AI", "Soylent Health", "Wonka Devices",
             "Vandelay Logistics", "Pied Piper", "Prestige Worldwide"]
CITIES = ["Toronto, ON", "Vancouver, BC", "Montreal, QC", "Ottawa, ON", "Waterloo, ON", "Calgary, AB",
          "Halifax, NS", "Kitchener, ON", "Remote - Canada"]

# (company index, title, city index, posted day in Dec 2026, years wording, tier, pct, selection state)
ROLES = [
    (0, "Software Engineer, New Grad", 0, 21, "0-2 years of experience", "fit", 0.91, "needs_you"),
    (0, "Robotics Software Engineer Intern", 4, 18, "No experience required", "stretch", 0.66, None),
    (0, "Embedded Firmware Developer", 4, 14, "1-3 years of experience", "fit", 0.84, None),
    (1, "Data Engineer I", 0, 21, "0-2 years of experience", "fit", 0.88, "ready_to_review"),
    (1, "Machine Learning Engineer, Early Career", 1, 20, "Up to 2 years of experience", "fit", 0.86, None),
    (1, "Analytics Engineer", 0, 11, "1-3 years of experience", "stretch", 0.62, None),
    (2, "Cloud Engineer, New Grad", 0, 21, "0-1 years of experience", "fit", 0.9, "needs_you"),
    (2, "Site Reliability Engineer I", 1, 17, "1-2 years of experience", "stretch", 0.7, None),
    (2, "Software Developer Intern", 2, 9, "No experience required", "fit", 0.82, None),
    (3, "Junior Backend Developer", 3, 19, "0-2 years of experience", "fit", 0.87, "selected"),
    (3, "QA Automation Developer", 3, 8, "1-3 years of experience", "stretch", 0.58, None),
    (3, "Software Engineer I", 7, 20, "0-2 years of experience", "fit", 0.85, "tailoring"),
    (4, "Data Scientist, New Grad", 0, 21, "0-2 years of experience", "fit", 0.83, None),
    (4, "Data Analyst Intern", 2, 6, "No experience required", "stretch", 0.55, None),
    (4, "Backend Engineer, Data Platform", 0, 15, "2-3 years of experience", "stretch", 0.64, None),
    (5, "Software Engineer, New Grad", 1, 21, "0-2 years of experience", "fit", 0.92, "filling"),
    (5, "Frontend Developer I", 1, 13, "1-2 years of experience", "fit", 0.8, None),
    (5, "Infrastructure Engineer Intern", 8, 4, "No experience required", "stretch", 0.6, None),
    (6, "Security Engineer I", 3, 18, "0-2 years of experience", "stretch", 0.68, None),
    (6, "Full Stack Developer, Early Career", 3, 16, "1-3 years of experience", "fit", 0.81, "submitted"),
    (6, "Systems Software Developer", 3, 10, "2-3 years of experience", "stretch", 0.57, None),
    (7, "Software Engineer, Payments (New Grad)", 0, 21, "0-2 years of experience", "fit", 0.89, "ready_to_review"),
    (7, "Backend Developer Intern", 0, 12, "No experience required", "fit", 0.79, None),
    (7, "Machine Learning Engineer I", 0, 7, "1-2 years of experience", "stretch", 0.61, None),
    (8, "Computer Vision Engineer, New Grad", 4, 20, "0-2 years of experience", "fit", 0.85, None),
    (8, "Embedded Software Engineer I", 4, 17, "0-3 years of experience", "fit", 0.83, "submitted"),
    (9, "AI Engineer, Early Career", 1, 21, "0-2 years of experience", "fit", 0.9, "needs_you"),
    (9, "Applied Scientist Intern", 1, 5, "No experience required", "stretch", 0.59, None),
    (10, "Software Developer, Health Data", 5, 19, "0-2 years of experience", "fit", 0.8, None),
    (10, "Mobile Developer I (iOS)", 5, 11, "1-3 years of experience", "stretch", 0.63, None),
    (11, "Firmware Engineer, New Grad", 4, 18, "0-2 years of experience", "fit", 0.86, None),
    (11, "Test Automation Developer", 8, 3, "1-2 years of experience", "stretch", 0.56, None),
    (12, "Software Engineer I, Routing", 6, 21, "0-2 years of experience", "fit", 0.84, "selected"),
    (12, "Data Engineer Intern", 6, 2, "No experience required", "stretch", 0.54, None),
    (13, "Backend Engineer, New Grad", 0, 20, "0-2 years of experience", "fit", 0.88, None),
    (13, "Platform Engineer I", 0, 12, "1-3 years of experience", "fit", 0.78, None),
    (14, "Software Developer, Internal Tools", 3, 16, "0-2 years of experience", "stretch", 0.67, None),
    (14, "Junior DevOps Engineer", 3, 9, "1-2 years of experience", "fit", 0.77, None),
    (14, "Data Analyst, Early Career", 3, 1, "0-2 years of experience", "stretch", 0.52, None),
    (1, "Software Developer Intern", 0, 3, "No experience required", "stretch", 0.57, None),
]

MESSAGES = {
    "needs_you": {0: "Create your Acme Robotics account", 6: "Verify your email for Globex Cloud",
                  26: "2 questions only you can answer"},
}

FORM_HTML = """<!doctype html><meta charset=utf-8><style>
body{font:15px -apple-system,Helvetica,Arial,sans-serif;background:#f4f5f7;margin:0;padding:28px 36px;color:#1d2330}
h1{font-size:20px;margin:0 0 4px}p{color:#667;margin:0 0 18px}label{display:block;font-size:12px;color:#556;margin:12px 0 4px}
.f{background:#fff;border:1px solid #c9ced8;border-radius:6px;padding:9px 11px;min-height:18px}
.row{display:flex;gap:14px}.row>div{flex:1}.ok{border-color:#37a36b;background:#f1fbf5}
.btn{display:inline-block;margin-top:20px;background:#2b5bd7;color:#fff;border-radius:6px;padding:10px 22px}
</style><h1>Early Career Software Engineer</h1><p>Example Corp careers - application form (demo)</p>
<div class=row><div><label>First name</label><div class="f ok">Alex</div></div><div><label>Last name</label><div class="f ok">Example</div></div></div>
<label>Email</label><div class="f ok">alex@example.com</div>
<label>Phone</label><div class="f ok">155-010-0100</div>
<label>Location</label><div class="f ok">Toronto, ON</div>
<label>Resume</label><div class="f ok">Alex_Example_Resume.pdf</div>
<label>Are you legally able to work in Canada?</label><div class="f ok">Yes</div>
<label>Why do you want to work here?</label><div class="f"></div><span class=btn>Submit application</span>"""


class DemoWorker:
    """Stands in for the real worker so the pages show their interactive buttons."""

    def can_interact(self, job_id):
        return False

    def has_parked(self, job_id):
        return False


def iso(t: datetime) -> str:
    return t.astimezone(timezone.utc).isoformat(timespec="seconds")


def seed(settings: Settings) -> dict[str, str]:
    """Fill the demo database. Returns {state: job_id of the review-detail job}."""
    db = Database(settings.data_dir / "jobs.db")
    now = datetime.now(timezone.utc)
    run_start = now - timedelta(hours=3)
    for i, name in enumerate(COMPANIES):
        cid = name.lower().replace(" ", "-")
        db.upsert_company(Company(company_id=cid, name=name, careers_url=f"https://example.com/{cid}/careers",
                                  priority="ABC"[i % 3], active=True))
        db.record_fetch_run(cid, started_at=iso(run_start + timedelta(minutes=i)), ok=True, job_count=3)
    out: dict[str, str] = {}
    for n, (ci, title, city, day, years, tier, pct, state) in enumerate(ROLES):
        cid = COMPANIES[ci].lower().replace(" ", "-")
        job = Job(Job.make_id(cid, "greenhouse", str(n)), cid, "greenhouse", str(n), title, location=CITIES[city],
                  remote=Remote.REMOTE if city == 8 else Remote.UNKNOWN, url=f"https://example.com/{cid}/jobs/{n}",
                  posted_at=f"2026-12-{day:02d}T09:00:00+00:00",
                  description_text=f"Join our team to build and ship software. Requires {years}. "
                                   "You will write code, review designs and learn from senior engineers.",
                  employment_type="intern" if "intern" in title.lower() else "full-time")
        seen = run_start + timedelta(minutes=5) if day >= 20 else now - timedelta(days=day % 9 + 2)
        db.upsert_seen_jobs([job], now=iso(seen))
        db.conn.execute("UPDATE jobs SET stage=?, tier=?, match_pct=? WHERE job_id=?",
                        (Stage.SCORED.value, Tier(tier).value, pct, job.job_id))
        if state:
            db.select_job(job.job_id)
            if state != "selected":
                db.set_selection(job.job_id, state, MESSAGES["needs_you"].get(n, "") if state == "needs_you" else "")
            if state == "ready_to_review":
                out.setdefault("review", job.job_id)
    db.conn.commit()
    seed_applications(db, now)
    t = now - timedelta(minutes=25)
    db.record_fetch_summary(started_at=iso(t), scope="all", active=557, attempted=557, ok=548, empty=31, failed=9,
                            skipped_no_source=0, deferred=0, detail={})
    db.close()
    return out


# (job index in ROLES, status, days ago applied, [(days ago, to_status)] later events, source)
APPLICATIONS = [
    (19, "applied", 2, [], "tool"), (27, "applied", 5, [], "tool"), (1, "applied", 9, [], "tool"),
    (4, "interview", 14, [(7, "assessment"), (3, "interview")], "tool"),
    (9, "assessment", 8, [(2, "assessment")], "tool"),
    (13, "rejected", 20, [(6, "rejected")], "tool"), (16, "rejected", 17, [(10, "rejected")], "tool"),
    (22, "applied", 12, [], "manual"),
]


def seed_applications(db: Database, now: datetime) -> None:
    """Fake applications with their events, two calendar events (next 10 days) and a few job close dates."""
    today = now.date()
    for idx, status, ago, later, source in APPLICATIONS:
        jid = Job.make_id(COMPANIES[ROLES[idx][0]].lower().replace(" ", "-"), "greenhouse", str(idx))
        st = db.get_job(jid)
        applied = (today - timedelta(days=ago)).isoformat()
        db.upsert_application(Application(
            application_id=jid, job_id=jid, company=COMPANIES[ROLES[idx][0]], role=ROLES[idx][1], url=st.job.url,
            date_applied=applied, status=AppStatus(status),
            next_action="Follow up" if status == "applied" else "",
            next_action_date=(today + timedelta(days=7 - ago)).isoformat() if status == "applied" else ""))
        db.set_stage(jid, Stage.APPLIED)
        app_events.record_event(db, jid, "applied", source="manual" if source == "manual" else "auto", at=applied)
        prev = "applied"
        for d, to in later:
            app_events.record_event(db, jid, to, from_status=prev, source="web",
                                    at=(today - timedelta(days=d)).isoformat() + "T10:00:00+00:00")
            prev = to
        if source == "manual":
            db.conn.execute("UPDATE applications SET source='manual' WHERE application_id=?", (jid,))
    for kind, title, days, hour, idx in (("interview", "Interview: Northwind Data", 3, 14, 4),
                                         ("assessment", "Online assessment: Initech", 6, 10, 9)):
        jid = Job.make_id(COMPANIES[ROLES[idx][0]].lower().replace(" ", "-"), "greenhouse", str(idx))
        start = datetime.combine(today + timedelta(days=days), datetime.min.time()) + timedelta(hours=hour)
        db.conn.execute("INSERT INTO calendar_events(application_id, job_id, kind, title, starts_at, ends_at, all_day, "
                        "approx, source, done) VALUES(?,?,?,?,?,?,0,0,'manual',0)",
                        (jid, jid, kind, title, start.isoformat(), (start + timedelta(hours=1)).isoformat()))
    for n, days in ((0, 4), (6, 9), (15, 13), (29, 6)):  # open jobs that close soon
        jid = Job.make_id(COMPANIES[ROLES[n][0]].lower().replace(" ", "-"), "greenhouse", str(n))
        db.conn.execute("UPDATE jobs SET closes_at=? WHERE job_id=?", ((today + timedelta(days=days)).isoformat(), jid))
    db.conn.commit()


def write_review_packet(settings: Settings, job_id: str, shot_path: Path) -> None:
    db = Database(settings.data_dir / "jobs.db")
    st = db.get_job(job_id)
    company = db.get_company(st.job.company_id).name
    db.close()
    folder = export.job_folder(settings, st.job, company)
    folder.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(shot_path, folder / "filled-form.png")
    (folder / "Alex_Example_Resume.pdf").write_bytes(b"%PDF-1.4\n% demo placeholder\n")
    (folder / export.COVER_NAME).write_text("Hello, this is a demo cover note.\n", encoding="utf-8")
    fills = [
        FieldFill("#first", "text", "First name", "Alex", "profile"),
        FieldFill("#last", "text", "Last name", "Example", "profile"),
        FieldFill("#email", "email", "Email", "alex@example.com", "profile"),
        FieldFill("#phone", "tel", "Phone", "155-010-0100", "profile"),
        FieldFill("#loc", "text", "Location", "Toronto, ON", "profile"),
        FieldFill("#resume", "file", "Resume", "Alex_Example_Resume.pdf", "resume"),
        FieldFill("#auth", "select", "Legally able to work in Canada?", "Yes", "answer_bank", needs_review=True,
                  note="Confirm this matches your situation"),
    ]
    manual = [FieldFill("#why", "textarea", "Why do you want to work here?", "", "manual", note="Needs your own words")]
    session.save_plan(FillPlan(job_id=job_id, page_url="https://example.com/apply", fills=fills, manual=manual,
                               created_at=iso(datetime.now(timezone.utc))), settings)


def shrink(path: Path, width: int) -> None:
    if shutil.which("sips"):  # macOS built-in; elsewhere the full-size image is kept
        subprocess.run(["sips", "--resampleWidth", str(width), str(path)], check=True, capture_output=True)


def build_demo_root(root: Path):
    """Build the demo project under ``root``. Returns (settings, criteria, ids); ids["review"] is the review job."""
    root.mkdir(parents=True, exist_ok=True)
    settings = Settings(root=root, pace=PaceSettings(mode="selected"))
    settings.web.greeting_name = "Alex"
    crit = Criteria(title_include=["software", "developer", "engineer", "data", "analytics", "ai", "machine learning"],
                    title_strong=["software", "developer", "engineer", "data", "machine learning", "ai"],
                    locations_include=["Canada", "Ontario", "British Columbia", "Quebec", "Nova Scotia",
                                       "Toronto", "Vancouver", "Montreal", "Ottawa", "Waterloo", "Calgary",
                                       "Halifax", "Kitchener"],
                    max_required_years=3)
    return settings, crit, seed(settings)


DEFAULT_PAGES = [("home", "/"), ("discover", "/discover"), ("applications", "/applications"),
                 ("applications-sent", "/applications?tab=sent"), ("needs", "/needs"), ("insights", "/insights"),
                 ("profile", "/profile"), ("settings", "/settings")]


def page_name(path: str) -> str:
    return (path.strip("/").replace("?", "-").replace("=", "-").replace("/", "-").replace("&", "-")) or "home"


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--out", default=str(ROOT / "assets" / "screenshots"))
    ap.add_argument("--keep", default="", help="build the demo project in this directory and keep it")
    ap.add_argument("--pages", nargs="*", default=None, metavar="PATH",
                    help="shoot these paths (desktop and phone, full page) instead of the default set; "
                         "also: board, needs-phone, queue, review, dark for the older shots")
    args = ap.parse_args()
    from playwright.sync_api import sync_playwright

    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    tmp = None if args.keep else tempfile.TemporaryDirectory()
    root = Path(args.keep) if args.keep else Path(tmp.name)
    settings, crit, ids = build_demo_root(root)
    app = server.App(settings, settings.data_dir, worker=DemoWorker(), criteria_loader=lambda s: crit)
    _dev, token = app.devices.add("Demo browser")
    srv = server.make_server(app, "127.0.0.1", 0)
    port = srv.server_address[1]
    server.serve_in_thread(srv)
    base = f"http://127.0.0.1:{port}"
    ref = board.job_ref(ids["review"])
    try:
        with sync_playwright() as p:
            br = p.chromium.launch()

            def shot(name, path, vw, vh, *, dark=False, full=False):
                ctx = br.new_context(viewport={"width": vw, "height": vh}, device_scale_factor=2,
                                     color_scheme="dark" if dark else "light")
                ctx.add_cookies([{"name": "ja_session", "value": token, "url": base}])
                page = ctx.new_page()
                page.goto(base + path, wait_until="networkidle")
                page.wait_for_timeout(600)
                f = out / name
                page.screenshot(path=str(f), full_page=full)
                ctx.close()
                shrink(f, vw * 2 if vw < 800 else vw)

            # the fake "filled form" the review page shows
            raw = root / "fake-form.png"
            ctx = br.new_context(viewport={"width": 760, "height": 640})
            pg = ctx.new_page()
            pg.set_content(FORM_HTML)
            pg.screenshot(path=str(raw))
            ctx.close()
            write_review_packet(settings, ids["review"], raw)

            def fullshots(label, path):
                shot(f"{label}-desktop.png", path, 1440, 900, full=True)
                shot(f"{label}-phone.png", path, 390, 844, full=True)

            old = {"board": lambda: (shot("board-desktop.png", "/", 1440, 900), shot("board-phone.png", "/", 390, 844)),
                   "needs-phone": lambda: shot("needs-phone.png", "/needs", 390, 844),
                   "queue": lambda: shot("queue-desktop.png", "/queue", 1440, 900),
                   "review": lambda: shot("review-desktop.png", f"/review/{ref}", 1440, 1100),
                   "dark": lambda: shot("board-phone-dark.png", "/", 390, 844, dark=True)}
            if args.pages is None:
                for label, path in DEFAULT_PAGES:
                    fullshots(label, path)
            for p_ in args.pages or []:
                if p_ in old:
                    old[p_]()
                else:
                    fullshots(page_name(p_), p_)
            br.close()
    finally:
        srv.shutdown()
        srv.server_close()
        if tmp:
            tmp.cleanup()
    print(f"wrote screenshots to {out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
