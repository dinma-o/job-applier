"""Generate samples/companies_sample.xlsx and samples/companies_sample.csv.

The company list below is hard-coded (each board was checked live when this file
was written), so generating the files works offline:

    PYTHONPATH=src python3 scripts/make_sample_data.py
    PYTHONPATH=src python3 scripts/make_sample_data.py --verify   # optional live check

The rows deliberately include broken links (to exercise link recovery) and rows
whose careers link is EMBEDDED as a hyperlink on the company-name cell, which is
how the real sheet is laid out. A CSV cannot hold hyperlinks, so the CSV carries
those URLs in the "Careers URL" column instead.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

from job_applier.sheets import csvio, xlsx  # noqa: E402
from job_applier.sheets.xlsx import Link  # noqa: E402

HEADER = ["Company", "Careers URL", "Priority", "Industry", "Why Interested", "Notes"]

# (name, careers url, priority, industry, why interested, notes, embed_link_in_name)
GH = "https://job-boards.greenhouse.io/"
ROWS: list[tuple[str, str, str, str, str, str, bool]] = [
    # Greenhouse
    ("Stripe", "https://boards.greenhouse.io/stripe", "A", "Fintech", "Payments infrastructure and API design", "Greenhouse board redirects to stripe.com/careers", False),
    ("Airbnb", GH + "airbnb", "B", "Travel", "Large-scale marketplace engineering", "Link embedded on name cell", True),
    ("Databricks", GH + "databricks", "A", "Data / AI", "Data platform and ML tooling", "", False),
    ("Figma", GH + "figma", "B", "Design software", "Browser-based graphics performance", "", False),
    ("Cloudflare", GH + "cloudflare", "B", "Infrastructure", "Networking and edge compute", "", False),
    ("GitLab", GH + "gitlab", "C", "Developer tools", "All-remote company", "", False),
    # Lever
    ("Palantir", "https://jobs.lever.co/palantir", "B", "Data analytics", "", "", False),
    ("Spotify", "https://jobs.lever.co/spotify", "B", "Media", "Recommendation systems", "Link embedded on name cell", True),
    ("Zoox", "https://jobs.lever.co/zoox", "C", "Autonomous vehicles", "", "", False),
    ("Outreach", "https://jobs.lever.co/outreach", "C", "Sales software", "", "", False),
    # Ashby
    ("Ramp", "https://jobs.ashbyhq.com/ramp", "A", "Fintech", "Fast-moving product engineering", "", False),
    ("Linear", "https://jobs.ashbyhq.com/linear", "B", "Developer tools", "Product craft", "Link embedded on name cell", True),
    ("OpenAI", "https://jobs.ashbyhq.com/openai", "B", "AI", "", "", False),
    ("Supabase", "https://jobs.ashbyhq.com/supabase", "C", "Developer tools", "Open source Postgres platform", "", False),
    # Workday
    ("NVIDIA", "https://nvidia.wd5.myworkdayjobs.com/NVIDIAExternalCareerSite", "B", "Semiconductors", "GPU computing", "", False),
    ("Salesforce", "https://salesforce.wd12.myworkdayjobs.com/External_Career_Site", "C", "Enterprise software", "", "Link embedded on name cell", True),
    ("Adobe", "https://adobe.wd5.myworkdayjobs.com/external_experienced", "C", "Software", "", "", False),
    # Company-hosted careers pages (no ATS)
    ("IBM", "https://www.ibm.com/careers", "C", "Technology", "", "Company-hosted page", False),
    ("Shopify", "https://www.shopify.com/careers", "B", "E-commerce", "Remote-first commerce platform", "Company-hosted page", False),
    # Deliberately broken rows
    ("Notion", GH + "notion", "B", "Productivity", "", "BROKEN ON PURPOSE: dead Greenhouse board, company is on Ashby (slug probe should recover it)", False),
    ("No Such Company ZZQQ", "https://careers.no-such-company-zzqq.invalid/", "C", "Test", "", "BROKEN ON PURPOSE: host does not resolve (expect stale)", False),
    ("Cohere", "", "B", "AI", "", "BROKEN ON PURPOSE: empty URL, name matches an Ashby slug", False),
]


def build() -> tuple[list[list[object]], list[list[str]]]:
    xlsx_rows: list[list[object]] = [list(HEADER)]
    csv_rows: list[list[str]] = []
    for name, url, prio, industry, why, notes, embed in ROWS:
        if embed:  # real-sheet layout: link lives on the name cell, URL column empty
            xlsx_rows.append([Link(name, url), "", prio, industry, why, notes])
        else:
            xlsx_rows.append([name, url, prio, industry, why, notes])
        csv_rows.append([name, url, prio, industry, why, notes])
    return xlsx_rows, csv_rows


def verify() -> int:
    """Optional live check: every non-broken row should answer 2xx (or 3xx to a 2xx)."""
    from job_applier.net import HttpClient, HttpError

    http = HttpClient(min_interval_per_host=0.3, retries=1)
    bad = 0
    for name, url, *_rest, notes, _embed in ROWS:
        if not url or "BROKEN ON PURPOSE" in notes:
            continue
        try:
            status = http.get(url, max_bytes=3_000_000).status
        except HttpError as e:
            status = f"error {e}"
        ok = isinstance(status, int) and status < 400
        bad += not ok
        print(f"{'ok ' if ok else 'BAD'} {status}  {name}  {url}")
    return 1 if bad else 0


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--verify", action="store_true", help="live-check the URLs (uses HttpClient)")
    args = ap.parse_args()
    out = ROOT / "samples"
    xlsx_rows, csv_rows = build()
    xlsx.write_xlsx(out / "companies_sample.xlsx", {"Companies": xlsx_rows})
    csvio.write_csv(out / "companies_sample.csv", HEADER, csv_rows)
    print(f"wrote {out / 'companies_sample.xlsx'} and {out / 'companies_sample.csv'} ({len(ROWS)} rows)")
    return verify() if args.verify else 0


if __name__ == "__main__":
    raise SystemExit(main())
