# job-applier

A local job-search pipeline. It reads a list of companies, fetches their open jobs every day, filters and scores them against your resume, prepares a tailored application, and fills in the form in a real browser. **It never submits an application: you review the filled form and type `submit` yourself.**

Sign-in, account creation, CAPTCHAs and emailed codes always stay with you. Everything runs on your machine, and the pipeline itself uses only the Python standard library.

```text
companies sheet ──► validate ──► fetch ──► rule filter ──► score (Fit / Stretch / Skip)
                                                              │
        dashboard ◄── daily run        review queue ◄── autoapply (fills forms, stops at review)
                                                              │
                                              you review and type "submit"
```

## Requirements

- macOS or Linux, Python 3.11 or newer
- Optional: `pip install playwright && playwright install chromium` (form filling and JavaScript-heavy career sites)
- Optional: a LaTeX engine such as `pdflatex` or `xelatex` (PDF resume)
- An API key for a model provider, unless you use the offline fake model for a trial run

## Quick start

```bash
git clone https://github.com/<your-username>/job-applier.git && cd job-applier
./run init       # creates config/profile.toml (a fictional sample) and data/
./run doctor     # checks your setup
./run import --file samples/companies_sample.xlsx   # a small public company list
./run validate   # checks each careers link and detects its job-board system
./run fetch      # pulls jobs and applies the rule filter
./run score      # scores jobs (placeholder results until you pick a real model)
./run dashboard  # opens a local page with today's matches and what needs you
```

To get real results:

1. Replace `config/profile.toml` with your own experience. It is git-ignored, so it never leaves your machine.
2. Edit `config/criteria.toml`: roles, locations, keywords to exclude, and `max_required_years`.
3. Point `[paths] companies_source` in `config/settings.toml` at your own company sheet, then run `./run import` and `./run validate`.
4. Choose a model in `config/settings.toml` under `[llm]` (`gemini`, `anthropic`, `openai_compat`, `ollama` or `fake`). Put the key in `.env`. See `.env.example` for the variable names.

## Daily use

```bash
./run daily        # fetch, check jobs are still open, score, refresh the dashboard
./run dashboard    # open data/dashboard/index.html
./run list --tier fit          # see matches with their short refs
./run packet <ref>             # tailored resume, cover note, interview prep for one job
./run autoapply                # fill forms for your best matches, one at a time
./run autoapply --unattended   # fill forms with no one watching; never submits, parks anything that needs you
./run review                   # go through what is ready or waiting for you
```

`autoapply` applies to Fit jobs at or above `min_match_pct` and, if `include_stretch` is on, to Stretch jobs at or above `stretch_min_match_pct`. Postings that require more years of experience than `max_required_years` are dropped before scoring.

`./run daily` can run on a schedule. `scripts/com.local.job-applier.daily.plist.example.xml` is a macOS launchd template with instructions at the top. Nothing is scheduled until you copy and load it yourself.

## What you fill in

| File | Purpose | Committed? |
|---|---|---|
| `config/profile.toml` | Your experience, education, links and fixed answers | No (private) |
| `config/criteria.toml` | What jobs you want | Yes |
| `config/settings.toml` | Paths, model choice, apply limits, scheduling | Yes |
| `config/answer_bank.csv` | Answers the tool learns from forms you fix | No (private) |
| `config/writing_guidance.md` | Optional notes on your writing voice | No (private) |
| `.env` | API keys | No (private) |

## Safety and privacy

- **No automatic submit.** The only click on a submit button happens after you type `submit`.
- **No bot evasion.** The tool uses a normal browser profile, never solves CAPTCHAs, and never signs in for you.
- **Your data stays local.** The database, browser profile, resumes and logs live in git-ignored folders (`data/`, `resume/`). Only job text and your profile summary go to the model provider you choose.
- **Truthfulness checks.** Tailored resume bullets are checked against your profile so the tool cannot invent experience.
- **Git guard.** `python3 scripts/install_git_hooks.py` installs pre-commit and pre-push hooks that block personal data, secrets and private folders from ever being committed or pushed. `python3 scripts/pii_check.py --audit` runs the same checks on demand. Hooks can be bypassed with `--no-verify`, so do not use it.

## Commands

| Command | What it does |
|---|---|
| `init`, `doctor` | Create config and data folders; check the setup |
| `import`, `validate` | Load companies; check links and detect the job-board system |
| `fetch [--force]`, `refilter` | Pull jobs and apply rules; re-apply `criteria.toml` |
| `score [--limit N]` | Score jobs that passed the filter |
| `list`, `show <ref>` | Browse jobs; see one job's score breakdown |
| `shortlist`, `skip <ref>` | Decide from the terminal |
| `packet <ref>` | Build the tailored resume, cover note and prep |
| `autoapply [--unattended]`, `review` | Fill forms; go through the review queue |
| `applied`, `status` | Track applications and follow-ups |
| `dashboard`, `digest` | Local summary page; text digest |
| `daily` | The whole morning routine |
| `latex-check`, `resume <ref>` | Check LaTeX; rebuild one resume PDF |

Add `-v` before a command for debug logs, for example `./run -v fetch`.

## Layout

```text
src/job_applier/   fetchers/ (one per job-board system), pipeline/ (filter, ingest), scoring/,
                   packet/ (resume and cover note), apply/ (browser form filling), llm/ (providers)
config/            settings, criteria, profile example, resume template
scripts/           git hooks, sample-data builder, launchd template
samples/           a small public company list
tests/             unit and offline browser tests
```

## Tests

```bash
PYTHONPATH=src python3 -m unittest discover -s tests -t .
```

Tests run offline, use fake data, and run browsers in the background.

## Limitations

- Supported job boards: Greenhouse, Lever, Ashby, Workday, SmartRecruiters and Workable, plus a generic browser fallback. Other systems may need a new fetcher.
- Complex form widgets and some multi-step flows still stop for you to finish.
- Scores are a guide, not a guarantee. Read a job before you submit.
- Known gap: public GitHub lead lists (for example the Canada internship and new-grad 2027 repositories, grind-fyi, Zapply, Simplify) are not read. Roles only reach the dashboard through the companies you track. Building that source is out of scope for now.
