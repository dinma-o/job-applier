# job-applier

A local job-search pipeline. It reads a list of companies, fetches their open jobs every day, filters and scores them against your resume, prepares a tailored application, and fills in the form in a real browser. **It never submits an application: you review the filled form and type `submit` yourself.**

Sign-in, account creation, CAPTCHAs and emailed codes always stay with you. Everything runs on your machine, and the pipeline itself uses only the Python standard library.

Employer account passwords the tool generates are saved only in the macOS Keychain (never in files or the database). Turning on iCloud Keychain backup is a good idea so you can still sign in if this Mac is lost.

**Keychain sign-in (`[accounts] keychain_signin = true`, on by default).** At a sign-in page or modal the tool looks up the login for that exact employer host in the macOS Keychain (lookalike hosts never match), fills it, presses Sign In and carries on, and reuses the saved browser session for that host until the site rejects it. With no saved login the job waits in Needs you ("Save your login for <host>") and you type it once. A rejected login is never retried: the saved session and login are deleted and the job waits ("<host> rejected the saved login"). Creating an account (`[accounts] auto_create`, on by default) saves a generated password to the Keychain before filling the form, ticks only the required terms/privacy boxes, presses Create, never ticks marketing or data-sharing boxes, never solves a CAPTCHA, and hands emailed codes to you. With `auto_create = false` it asks first ("Create an account on <host>?", or `./run accounts allow <host>`) and stops at the consent boxes. `[accounts] max_new_per_day` (default 10) caps new accounts per 24 hours. Passwords never reach a log, a note, the audit file or any model. Set `keychain_signin = false` to switch all of it off.

```text
companies sheet ──► validate ──► fetch ──► rule filter ──► score (Fit / Stretch / Skip)
                                                              │
        dashboard ◄── daily run        review queue ◄── autoapply (fills forms, stops at review)
                                                              │
                                              you review and type "submit"
```

## Screenshots

The local web app (`./run web`), shown with demo data only: fictional companies and a made-up applicant.

![Board on desktop: new roles, application progress, coverage and a today timeline](assets/screenshots/board-desktop.png)

The board: this week's new roles, where each application stands, and what needs you.

<p>
  <img src="assets/screenshots/board-phone.png" alt="Board on a phone" width="260">
  <img src="assets/screenshots/needs-phone.png" alt="Needs you list on a phone" width="260">
  <img src="assets/screenshots/board-phone-dark.png" alt="Board on a phone in dark mode" width="260">
</p>

The same app on a phone: the board, the short list of steps only you can do (sign-in, email checks, questions), and dark mode.

![Queue on desktop: each pick with its progress from selected to sent](assets/screenshots/queue-desktop.png)

The queue: every role you picked, and how far it has got.

![Review page: the filled form, the values filled, and what is left for you](assets/screenshots/review-desktop.png)

Review: the filled form, each value and where it came from, and what is left for you. Nothing is sent until you type `submit`. Regenerate these with `python3 scripts/make_demo_screenshots.py`.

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

## Browser window

`[apply] browser_window` in `config/settings.toml` decides where Chromium lives, so the tool never takes over your screen. `"hidden"` (the default) runs the new headless Chromium; if a bot wall or CAPTCHA appears, that one job is retried once in a window parked off screen. `"offscreen"` always uses an off-screen window, and `"visible"` is the old behaviour (a normal window). It covers form filling, the web app's worker, the probe and the page fetcher. The live hand-off view uses screenshots, so it works in every mode. A plain terminal run of `./run autoapply` (not `--unattended`), where you review the page in the window yourself, stays visible.

## Safety and privacy

- **No automatic submit.** The only click on a submit button happens after you type `submit`.
- **No bot evasion.** The tool uses a normal browser profile, never solves CAPTCHAs, and never signs in for you.
- **Your data stays local.** The database, browser profile, resumes and logs live in git-ignored folders (`data/`, `resume/`). Only job text and your profile summary go to the model provider you choose.
- **Truthfulness checks.** Tailored resume bullets are checked against your profile so the tool cannot invent experience.
- **Git guard.** `python3 scripts/install_git_hooks.py` installs pre-commit and pre-push hooks that block personal data, secrets and private folders from ever being committed or pushed. `python3 scripts/pii_check.py --audit` runs the same checks on demand. Hooks can be bypassed with `--no-verify`, so do not use it.

## Private web app

Pick jobs from the full board on your phone or Mac; the Mac tailors and fills them and parks each one at review. Nothing is submitted until you type `submit` for that application. The server listens on 127.0.0.1 only; the phone reaches it through Tailscale Serve (your tailnet only, never the internet).

One-time setup:

1. Install Tailscale on the Mac and on the iPhone and sign in to the same account.
2. On the Mac: `tailscale serve --bg 8765` (never `tailscale funnel`). The `tailscale` command may be at `/Applications/Tailscale.app/Contents/MacOS/Tailscale`.
3. Start the app: `./run web` (or `./run web --no-worker` to only look).
4. On the iPhone open your `https://<mac-name>.<tailnet>.ts.net` address in Safari.
5. Pair it: run `./run web pair` on the Mac and type the 6-digit code on the phone (valid 10 minutes, one use; 5 wrong tries lock pairing for 10 minutes). On the Mac itself you can also use `http://127.0.0.1:8765/pair/new`.

`./run web setup` checks Tailscale (read only) and prints these steps and your address. `./run web devices` lists paired devices; `--revoke ID` or `--revoke-all` signs them out. Sessions last 30 days and renew when used. Settings: `[web]` (port, app_url, max_open_reviews, worker) and `[pace] mode = "selected"` (only picked jobs are tailored; `"auto"` keeps the old tailor-everything behaviour). Pairing data, tokens (hashed) and the audit log live under `data/` (private).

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
- Lead lists: public GitHub lead lists (new-grad and internship repositories) are never added to your company list automatically. An optional importer (`./run leads fetch`, off by default) reads lists you name in the private `config/settings.local.toml` and only suggests companies with Canada roles on the Suggestions page; you press Add or Dismiss. See "Lead lists" in the setup notes below.

## Lead lists (optional suggestions)

The importer only suggests companies. It never writes your company sheet or the companies table. The repository ships no source URLs: you add them to the private, git-ignored `config/settings.local.toml`:

```toml
[leads]
enabled = true     # default false; nothing is fetched while this is false
weekly = false     # true: the daily run reads the sources at most once every 7 days
sources = [
  # raw Markdown or JSON URLs of public lists you chose; only raw.githubusercontent.com and api.github.com are allowed
]
```

```bash
./run leads fetch          # the only network step: one request per source, 2 MB and 5,000-row caps
./run leads list           # open suggestions
./run leads dismiss "Name" # never suggest it again
```

Check each list's own terms before using it. Requests carry only the public URL and a generic User-Agent.
