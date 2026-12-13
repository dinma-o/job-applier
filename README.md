# job-applier

A personal, local job search pipeline. It researches your list of companies, finds new postings that match your criteria every day, ranks them as **Fit**, **Stretch** or **Skip** against your master resume, writes a tailored application packet for the jobs you pick, helps fill application forms, and tracks everything you applied to.

**You stay in control.** The tool never submits an application, never solves a CAPTCHA, and never sends your data to a cloud AI service unless you switch that on.

**Nothing to install** for the pipeline itself: everything runs on the Python 3.11+ standard library. Optional installs: the Claude SDK (`pip install anthropic`), and a LaTeX engine if you want the PDF resume built for you (see [LaTeX resume](#latex-resume)). Google Sheets sync and a Playwright browser driver exist only as unfinished starting points (see [Extending it](#extending-it)).

---

## Contents

1. [How it works](#how-it-works)
2. [Quick start (15 minutes)](#quick-start)
3. [What you fill in by hand](#what-you-fill-in-by-hand)
4. [Daily workflow](#daily-workflow)
5. [Choosing an AI model](#choosing-an-ai-model)
6. [Writing guidance and feedback](#writing-guidance-and-feedback)
7. [LaTeX resume](#latex-resume)
8. [Filling application forms](#filling-application-forms)
9. [The workbook (your spreadsheet view)](#the-workbook)
10. [Command reference](#command-reference)
11. [Scheduling the daily run](#scheduling-the-daily-run)
12. [Safety and privacy](#safety-and-privacy)
13. [Project layout](#project-layout)
14. [Testing and verification](#testing-and-verification)
15. [Limitations](#limitations)
16. [Extending it](#extending-it)

---


## Automated apply (`./run autoapply`)

Fully automatic until the submit button; you approve each submission.

```
./run autoapply --prepare-only      # packets + critique + named resumes for every open FIT job, no browser
./run autoapply                     # same, then opens a browser per job, fills it, asks you
./run autoapply <ref> <ref>         # only these jobs
```

Per job: shortlist (the model rated it FIT) -> tailored packet -> a critic scores it and the writer redrafts
(`[auto] critique_rounds`, best round kept) -> LaTeX resume compiled and trimmed to one page -> copied to `resume/`
as `Your-Name_Company_Role.pdf` (plus `.tex` and `_cover-note.txt`) -> Chromium opens the application (dedicated
profile in `data/browser-profile`), fills fields, uploads the PDF, screenshots the form
(`data/applications/.../filled.png`), lists required fields still empty, and waits.

You then type `submit`, `hold` (finish by hand) or `skip`. Nothing is submitted without the typed word `submit`.
Solve CAPTCHAs, log in and create accounts yourself in the opened window. The result is tracked as applied only
when a confirmation page is detected or you confirm it.

Safety rules that still apply: the fact check blocks invented numbers/tech, EEO answers come only from
`[fixed_answers]`, jobs with no posting text are never scored or applied to.

## How it works

```text
 your companies sheet (.xlsx / .csv, links embedded or in a column)
        │  ./run import
        ▼
 ┌──────────────┐  ./run validate   checks every careers link, detects the ATS
 │  companies   │ ───────────────►  (Greenhouse, Lever, Ashby, Workday, ...),
 └──────┬───────┘                   recovers stale links by probing ATS boards
        │  ./run fetch
        ▼
 ┌──────────────┐  free, no AI:     title / location / remote / age / keyword rules
 │    jobs      │ ───────────────►  → passed_filter or filtered_out (with a reason)
 └──────┬───────┘
        │  ./run score              one AI call per new job that passed the filter
        ▼
  Fit / Stretch / Skip + requirement-by-requirement evidence from your resume
        │  you decide (workbook "decision" column, or ./run shortlist)
        ▼
  ./run packet   tailored resume (HTML + LaTeX/PDF, bullets fact-checked), cover
                 note, talking points, interview prep, gap plan
        │
  ./run apply    form helper: fills fields in Chrome, YOU review and submit
        │
  ./run applied  tracker with follow-up dates → daily digest
```

All data lives in `data/` (a SQLite database plus generated files). The workbook `data/workbook.xlsx` is a view you can open in Excel, Numbers or Google Sheets, and the `decision` column is how you steer the pipeline without the terminal.

Three design rules keep costs at or near zero:

1. **APIs before scraping.** Most tech companies use Greenhouse, Lever, Ashby or Workday, which publish free JSON job feeds. No browser or scraping is needed for them.
2. **Rules before AI.** Plain code filters out most postings for free. Only survivors reach the model.
3. **Every AI result is cached.** A job is scored once. Re-running costs nothing unless the job, your profile or the prompt changes.

---

## Quick start

Requirements: macOS or Linux, Python 3.11 or newer (`python3 --version`).

```bash
cd ~/Desktop/job-applier
./run init                 # creates config/profile.toml (a FICTIONAL sample) and data/
./run doctor               # checks configuration
./run import               # loads samples/companies_sample.xlsx (22 real companies)
./run validate             # checks links and detects each company's ATS (about 1 minute)
./run fetch                # pulls jobs and applies the rule filter (about 3-4 minutes for the sample)
./run score                # scores with the FAKE model (placeholder results, see below)
./run sync                 # writes data/workbook.xlsx; open it
```

That run uses the **fake** model, so scores are placeholders. It proves the pipeline works end to end. To get real results:

1. Replace `config/profile.toml` with your real experience (see below).
2. Edit `config/criteria.toml` with the roles and locations you want.
3. Point `[paths] companies_source` in `config/settings.toml` at your own sheet, then `./run import` and `./run validate`.
4. Pick a real model in [Choosing an AI model](#choosing-an-ai-model).

---

## What you fill in by hand

These are the only manual inputs. Everything else is generated.

| What | Where | Notes |
|---|---|---|
| Master profile | `config/profile.toml` | Every job, project and bullet you might use. Give each bullet a unique `id`, put real numbers in `metrics` and the technologies in `tags`. The AI may only reword what is here, and every rewrite cites the bullet `id` it came from. |
| Fixed form answers | `[fixed_answers]` in the profile | Work authorization, sponsorship, start date, salary expectation, relocation, pronouns and EEO answers. Copied into forms exactly; the AI never writes these. |
| Search criteria | `config/criteria.toml` | Title include/exclude words, locations, remote types, excluded keywords, maximum posting age, Fit/Stretch thresholds, Workday search terms. |
| Writing preferences and guides (optional) | `config/writing_guidance.md`, `[guidance] urls` | How you want bullets and cover notes written, plus links to resume guides. See [Writing guidance and feedback](#writing-guidance-and-feedback). |
| Companies | your sheet (`.xlsx` or `.csv`) | One row per company. Columns are matched loosely: `Company`, `Careers URL` (or a link embedded on the company name cell), and optionally `Priority` (A/B/C), `Industry`, `Why Interested`, `Notes`, `Active`. |
| Why you like a company | `Why Interested` column | Used in cover notes and "why us" answers. One honest sentence is enough. |
| Decisions | `decision` column in `data/workbook.xlsx` | `shortlist`, `skip` or `applied`. Then run `./run sync`. |
| Answer bank | `config/answer_bank.csv` | Reusable answers to common questions. Placeholders `{company}`, `{role}`, `{why_interested}` are filled in. Only rows with `approved=yes` are used. |
| API keys (optional) | `.env` (copy `.env.example`) | Only for cloud models or Brave search. The file is git-ignored. |
| Application status | `Applications` tab or `./run status` | screen, interview, offer, rejected, ghosted, withdrawn. |

Using your real Google Sheet: in Google Sheets choose **File → Download → Microsoft Excel (.xlsx)**. Save the file anywhere and point `companies_source` at it. The importer reads links from a URL column or embedded on a cell (tested with Excel-style files; a real Google Sheets export has not been tested yet). After `./run import`, run `./run validate` and check the Companies tab: any company with an empty `careers_url` lost its link in the export, so add the URL as a column.

---

## Daily workflow

```bash
./run daily          # fetch → score → sync → digest (or schedule it, see below)
open data/workbook.xlsx
```

1. **Read the digest** in `data/digests/digest-YYYY-MM-DD.md`: new Fit and Stretch roles, top gaps, follow-ups due, broken boards.
2. **Decide** in the workbook's `Jobs` tab: type `shortlist` or `skip` in the `decision` column, save, then `./run sync`. (Or `./run shortlist <job_id>`.)
3. **Generate a packet** for each shortlisted job: `./run packet <job_id>`. Open `packet.md` and the resume in the printed folder (`resume.pdf` when LaTeX is set up, otherwise `resume.html`).
4. **Review the packet.** The resume already uses every suggested bullet that passed the fact check; bullets marked ⚠️ failed it and were left as your original wording. There is no separate accept step: to change anything, edit `resume.tex` (then `./run resume <ref>`) or `resume.html` by hand, or improve the bullet in `config/profile.toml` and re-run `./run packet <ref>` (or `./run resume <ref> --regenerate` for the LaTeX resume only). Without LaTeX, open `resume.html` in Chrome and print it to PDF. See [LaTeX resume](#latex-resume). To steer the wording, use `--feedback` or your writing preferences ([Writing guidance and feedback](#writing-guidance-and-feedback)).
5. **Apply**, using the form helper below for long forms.
6. **Record it**: `./run applied <job_id>` (or type `applied` in the workbook). A follow-up date is set 7 days out.
7. **Update status** as replies arrive: `./run status <job_id> interview --next-action "Prep for call" --next-date 2026-12-10`.

Useful extras: `./run list --tier fit`, `./run show <ref>` (requirement breakdown), `./run refilter` after editing criteria.

**Job refs.** Some job IDs are long (Workday IDs are whole URL paths), so `./run list` shows an 8-character `ref` such as `564dc306`. Every command that takes a job accepts either the ref or the full `job_id` from the workbook.

---

## Choosing an AI model

Set `[llm] provider` in `config/settings.toml`. You can also route tasks differently in `[llm.tasks]` (for example a free local model for scoring and a stronger model only for the few packets you generate), or override one run with `--provider`.

| Provider | Cost | Privacy | Setup |
|---|---|---|---|
| `fake` | free | local | Default. Placeholder output for testing only. |
| `ollama` | free | local, private | Install [Ollama](https://ollama.com), `ollama pull <model>`, set `[llm.ollama] model`. Good enough for scoring; weaker at writing. |
| `openai_compat` | free tiers exist | depends on host | Any OpenAI-style endpoint: Groq, OpenRouter, LM Studio, llama.cpp server. Set `base_url`, `model`, and the key in `.env`. |
| `gemini` | free tier exists | cloud | Key from Google AI Studio in `.env` as `GEMINI_API_KEY`; set a current model ID. Check whether the free tier may use your data for training. |
| `anthropic` | paid | cloud | `pip install anthropic`, key in `.env` as `ANTHROPIC_API_KEY`. Default model `claude-opus-5-5`; `claude-haiku-5-5` is far cheaper. |

**Local default: LM Studio.** This project is configured for [LM Studio](https://lmstudio.ai) on `http://localhost:1234/v1`. Install it (`brew install --cask lm-studio`), download a model (e.g. `lms get qwen/qwen3.5-9b`), start the local server (LM Studio → Developer, or `lms server start`), and keep the model id matching `[llm.openai_compat] model`. No API key is needed. `provider = "openai_compat"` in `config/settings.toml` selects it.

**Cloud gate.** `gemini`, `anthropic` and any non-localhost `openai_compat` endpoint receive your resume text, so they are blocked until you set `allow_cloud_providers = true` in `[llm]`. This is deliberate.

**Cost control.** `[llm.limits]` caps requests per minute and per day for **cloud** providers. Local providers (`fake`, `ollama`, an `openai_compat` server on localhost) are free and have no quota, so they are not throttled. When the daily budget is used, remaining jobs wait until tomorrow. `data/llm_usage.jsonl` logs token counts per call (never prompt text). A rough guide: scoring is one call per new job that passed the filter; a packet is three calls.

Run `./run doctor` after any change; it reports which model each task will use and what is missing.

---

## Writing guidance and feedback

You can steer how the resume bullets and cover note are written, in three layers. Higher layers win when they disagree.

| Priority | What | Where |
|---|---|---|
| 1 | Your standing preferences (tone, length, verbs to use or avoid) | `config/writing_guidance.md`, in plain lines such as "Lead with the outcome" or "No buzzwords". It ships with examples inside a comment, which are ignored until you write your own. |
| 2 | Feedback for one application | `./run packet <ref> --feedback "shorter bullets, stress testing and reliability"` |
| 3 | Public resume-writing guides | Links in `[guidance] urls` in `config/settings.toml`, fetched with `./run guidance fetch` |

### Adding your two guides

1. In `config/settings.toml`, replace the two `PLACEHOLDER` links under `[guidance] urls` with your real URLs.
2. Run `./run guidance fetch`. Each page is downloaded once, converted to text and saved in `data/guidance/`. Nothing is fetched at any other time.
3. Open the saved files and delete anything that is not advice (menus, cookie notices, ads). Short, focused excerpts work best, especially with small local models.
4. Run `./run guidance show` to see exactly what the model will be given. Add `--feedback "..."` to preview a feedback line too.

PDF guides and pages that only load with JavaScript cannot be fetched (the project uses only the Python standard library). `fetch` tells you when that happens. Copy the advice into a text file such as `data/guidance/harvard.md` instead; every `.txt` and `.md` file in that folder is used, whether fetched or written by hand.

### Regenerating with feedback

```bash
./run packet <ref> --feedback "make the bullets more concise and lead with results"
```

This makes new AI calls (feedback changes the request, so the cache is not reused), rewrites the packet, and rebuilds `resume.tex` and `resume.pdf`. The packet's Notes line records which guidance was used. To change only the layout or fix a word by hand, edit `resume.tex` and run `./run resume <ref>` instead; that costs nothing.

### What guidance can and cannot do

- **It changes style only**: tone, length, structure, verbs, and what to emphasize.
- **It cannot add facts.** The code-level fact check is unchanged and runs on every rewrite. Feedback such as "mention Kubernetes" or "say I served 50 million users" cannot get an invented tool or number onto the resume: such a rewrite is marked ⚠️ and your original wording is used. If you really have that experience, add it to the bullet in `config/profile.toml`.
- **Guide text is treated as untrusted.** It is wrapped in a labelled block, cannot close that block, is size-capped (`max_chars_per_source`, `max_total_chars`), and the prompt tells the model to ignore any instruction inside it. Only the bullets and the cover note use it; scoring and interview prep do not.
- **Privacy.** With a cloud model, your preferences, feedback and guide excerpts are sent along with the packet request, so keep private details out of `writing_guidance.md`. Fetching a guide is a plain download and sends nothing about you.
- **Not tested with a real model yet.** The wiring, limits and safety checks are tested with a stand-in model. How well a given model follows the guidance is unverified: run one `./run packet <ref> --feedback "..."` and compare the bullets.

---

## LaTeX resume

Each packet can also produce a one-page LaTeX resume (`resume.tex`) and a PDF built from it (`resume.pdf`). The PDF is what you upload. The tool fills a template with your profile, using only the AI rewrites that passed the fact check, so the output is the same wording as `resume.html` in a typeset layout.

> **Status.** The generator, the escaping, the template checks and the compile step are tested here with a stand-in for the LaTeX program (the tests that run a real engine are skipped on this machine because none is installed). The real compile has **not** been run yet. Run `./run latex-check` once on your laptop (step 3 below) before relying on it.

### Set it up on your laptop

1. **Copy the project** to the laptop (the whole `job-applier` folder, including `config/profile.toml` and `.env` if you made them). Python 3.11+ is the only requirement for everything except the PDF step.
2. **Install one LaTeX engine.** Pick one:

   | Option | Install (macOS, Homebrew) | Notes |
   |---|---|---|
   | Tectonic | `brew install tectonic` | Smallest. Downloads the packages it needs the first time it runs, so it needs internet then. Uses XeTeX, so accented and non-Latin characters work. |
   | BasicTeX | `brew install --cask basictex` | Small TeX Live. Open a new terminal afterwards so `/Library/TeX/texbin` is on your PATH. Missing packages are added with `sudo tlmgr install <name>`. |
   | MacTeX | `brew install --cask mactex-no-gui` | Full TeX Live. Large download, nothing to add later. |

   Linux: `sudo apt install texlive-latex-recommended texlive-fonts-recommended lmodern` (or `tectonic` from your package manager). These install commands are standard but have not been run here.
3. **Verify the setup** (about 10 seconds):

   ```bash
   cd job-applier
   ./run doctor          # shows the engine it found, or says none was found
   ./run latex-check     # builds YOUR profile plus a deliberately nasty test entry
   open data/latex-check/resume.pdf
   ```

   `latex-check` passes when it prints `OK: built resume.pdf with ...`. In the PDF, the last entry should show symbols such as `% # _ { } \` as plain text. If it fails, the message names the cause; see the table below.
4. **Use it.** Nothing else to configure: `./run packet <ref>` now writes `resume.tex` and builds `resume.pdf` in the packet folder.

### Everyday use

```bash
./run packet <ref>               # writes packet.md, resume.html, resume.tex, resume.pdf
open data/applications/<folder>/resume.pdf
./run resume <ref>               # rebuild the PDF after you edit resume.tex by hand
./run resume <ref> --regenerate  # rebuild resume.tex from the packet and your CURRENT profile (no AI call)
./run applied <ref>              # records which PDF you sent (path plus a short hash)
```

- **Hand edits are safe.** `./run resume <ref>` compiles your edited `resume.tex` as it is. If a regenerate (or re-running `packet`) would overwrite a hand-edited file, the old one is first copied to `resume.prev.tex` (one generation back).
- **Changing your profile.** Edit `config/profile.toml`, then `./run resume <ref> --regenerate`. The fact check is re-run against the new profile, so a rewrite that no longer matches your bullet is dropped.
- **Upload.** `./run apply map` points the form helper at `resume.pdf` when it exists, otherwise `resume.html`. `./run applied` stores the PDF's path and hash so you can tell later exactly which version you sent.
- **Page limit.** If the PDF is longer than `page_limit` pages you get a warning with the page count. Shorten bullets in the profile or tighten the template.

### Settings (`[resume]` in `config/settings.toml`)

| Setting | Default | Meaning |
|---|---|---|
| `latex` | `true` | Write `resume.tex` with each packet. `false` turns the feature off (HTML resume only). |
| `template` | `config/resume_template.tex` | The template to fill. Your own design goes here. |
| `engine` | `auto` | `auto` uses the first of `pdflatex`, `xelatex`, `lualatex`, `tectonic` found on PATH. Or name one. Per run: `./run resume <ref> --engine xelatex`. |
| `compile` | `true` | `false` writes `resume.tex` only (compile it yourself or elsewhere). |
| `timeout` | `120.0` | Seconds before a compile is stopped. Tectonic's first run may need longer while it downloads packages. |
| `page_limit` | `1` | Warn above this many pages. `0` disables the warning. |

### Using your own resume design

Keep your own preamble and layout. The program only needs the template to define the macros below and to contain one line that is exactly `%%JA_BODY%%` (it is replaced by the generated body). `./run latex-check` tells you precisely what is missing.

| Macro | Arguments | Used for |
|---|---|---|
| `\JAname` | name | Heading |
| `\JAcontact` | one line | Email, phone, location, links |
| `\JAsep` | none | Separator between contact items |
| `\JAlink` | url, label | A link (print only the label if `hyperref` is not loaded) |
| `\JAsection` | title | Section heading (Summary, Skills, Experience, Education) |
| `\JAsummary` | text | Summary paragraph |
| `\JAskill` | category, items | One skills line |
| `\JArole` | title, organisation, dates | Header of a job, project or school entry |
| `JAbullets` environment | none | Wraps the bullets of one entry |
| `\JAbullet` | text | One bullet inside `JAbullets` |

Define each in terms of your own commands. Example: if your design has `\resumeSubheading`, write `\newcommand{\JArole}[3]{\resumeSubheading{#1}{#3}{#2}{}}`. Do not put `\input`, `\write18` or other file or shell commands in the template: it is trusted code that you own. The text the program inserts is never trusted.

### Why this is safe

- **The AI never writes LaTeX.** It only suggests reworded bullets as plain text. The existing fact check decides which are used.
- **All text is escaped.** Every `\ { } $ & # _ % ~ ^ < > |` is turned into literal text, whitespace and control characters are flattened, and emoji are dropped, so a profile or posting cannot inject a command such as `\input{/etc/passwd}` or `\write18{...}`. The tests include a randomised check that no raw special character survives.
- **Text is only ever a macro argument** of the fixed macros above, never part of the document structure.
- **Links** are made clickable only when the URL matches a strict pattern (letters, digits, dots, hyphens, slashes). Anything else is printed as plain text.
- **The compile is locked down.** The engine runs with a fixed command (no shell), shell escape disabled (`-no-shell-escape`, or `--untrusted` for Tectonic), a timeout, no stdin, and the packet folder as its working directory. A leftover PDF from an earlier run is never mistaken for a fresh build.

### If something fails

| Message | Fix |
|---|---|
| `No LaTeX engine found on PATH` | Install one (step 2). With BasicTeX, open a new terminal. `resume.tex` was still written. |
| `File 'xyz.sty' not found` | `sudo tlmgr install xyz` (BasicTeX or MacTeX). Tectonic fetches packages itself. |
| `Unicode character ... not set up` | Set `engine = "xelatex"` (or install Tectonic). `pdflatex` cannot typeset every character. |
| `template needs exactly one line containing only %%JA_BODY%%` | Restore the marker line in your template. |
| `these macros are not defined: ...` | Define the listed macros in your template (table above). |
| `timed out` | Raise `timeout`. The first Tectonic run downloads packages. |
| `resume is 2 pages (limit 1)` | Shorten bullets in `config/profile.toml`, then `./run resume <ref> --regenerate`. |
| Any other compile error | Open `resume.log` in the packet folder (the first line starting with `!` is the cause). |

The `latex-check` PDF and log are kept in `data/latex-check/` so you can inspect them.

---

## Filling application forms

Nothing can be installed here, so the form helper uses Chrome's own DevTools Console. It works on any site, including company-hosted forms with no ATS.

```bash
./run apply extract-script --copy        # 1. copies a small script to the clipboard
#   In Chrome on the application page: Cmd+Option+J, paste, Enter
#   (Chrome may ask you to type "allow pasting" once). The field list is copied.
pbpaste | ./run apply map <ref>          # 2. maps fields to answers, prints a review table
./run apply fill-script <ref> --copy     # 3. copies the fill script; paste it into the console
```

The fill script fills and highlights fields: **green** came from your profile or approved answer bank, **orange** is an AI draft you must read. Then **you** upload the resume PDF (`resume.pdf` from the packet folder; the review table prints its path), complete any CAPTCHA, and click Submit. Finally:

```bash
./run applied <job_id>
./run apply learn <job_id>     # adds AI-drafted answers to answer_bank.csv as approved=no
```

How each field is answered, in order:

1. **Your profile**: name, email, phone, links, location, school, current role, and every `fixed_answers` item. EEO questions (gender, ethnicity, veteran, disability) are answered **only** from `fixed_answers` and are never sent to an AI.
2. **Answer bank**: approved answers whose question closely matches.
3. **AI draft**: remaining free-text questions (at most 8 per form), written only from your profile bullets and flagged for review.
4. **You**: file uploads, dropdowns with no confident match, and anything unclear are listed under "You must do".

The job must already be in the tool (found by `fetch`). For a job found elsewhere, add the company to your sheet and fetch, or fill that form by hand using the packet.

If the console says the field list was not copied, the result is still printed in the console: right-click it, choose **Copy object**, then run `pbpaste | ./run apply map <ref>`.

Embedded forms: if the form sits inside an iframe from another site (common with Greenhouse embeds), the extract script lists the iframe URL. Open that URL directly and run the script there.

---

## The workbook

`./run sync` always **reads your edits first**, then rewrites `data/workbook.xlsx`, so edits are never lost. Close the file in Excel before syncing.

| Tab | You edit | Generated |
|---|---|---|
| Jobs | `decision` (shortlist / skip / applied), `user_notes` | tier, match %, title, company, location, link, top gaps, summary, packet path |
| Applications | status, referral, contact, next_action, next_action_date, notes | company, role, link, date applied, packet |
| Companies | nothing (edit your source sheet instead, then `./run import`) | detected ATS, link status, resolved URL |

Every value written to the workbook is protected against spreadsheet formula injection (a job title such as `=HYPERLINK(...)` is stored as text).

---

## Command reference

| Command | What it does |
|---|---|
| `./run init` | Create `config/profile.toml` from the example and the `data/` folder. |
| `./run doctor` | Check Python, profile, companies, model setup per task, optional packages. |
| `./run import [--file X]` | Import companies from your sheet. Re-importing updates rows; a changed URL resets detection for that company. |
| `./run validate [--only-unchecked] [--company ID]` | Check links, detect the ATS, recover stale links. |
| `./run fetch [--company ID]` | Fetch jobs, record new and closed postings, apply the rule filter. |
| `./run refilter` | Re-apply `criteria.toml` to unscored jobs. |
| `./run score [--limit N] [--provider P]` | Score jobs that passed the filter. |
| `./run sync [--include-filtered]` | Read workbook decisions, then rewrite the workbook. |
| `./run list [--tier fit] [--stage scored] [--all]` | List jobs with their short `ref`. Filtered-out jobs are hidden unless you pass `--stage filtered_out`. |
| `./run show <job_id> [--description]` | Score breakdown for one job. |
| `./run shortlist <job_id>...` / `./run skip <job_id>...` | Decide from the terminal. |
| `./run packet <job_id> [--force] [--feedback TEXT]` | Build the packet and tailored resume (HTML, plus LaTeX and PDF when enabled). `--feedback` adds style feedback for this packet only. |
| `./run guidance [show\|fetch] [--feedback TEXT]` | `fetch` downloads the guide links in settings into `data/guidance/`; `show` prints exactly the guidance the model will see. |
| `./run resume <job_id> [--regenerate] [--engine E]` | Rebuild `resume.pdf` from `resume.tex`; with `--regenerate`, rebuild `resume.tex` first from the packet and your current profile. |
| `./run latex-check [--engine E]` | Verify the LaTeX setup on this machine. |
| `./run applied <job_id> [--notes ...] [--resume X]` | Add to the tracker with a follow-up date. Records the PDF path and hash as the resume version unless you pass `--resume`. |
| `./run status <job_id> <status> [--next-action ...] [--next-date ...]` | Update an application. |
| `./run digest [--since ISO] [--email]` | Write (and optionally email) the digest. |
| `./run daily` | fetch, score, sync, digest. |
| `./run apply extract-script / map / fill-script / learn` | Form helper steps. |

Add `-v` before the command for debug logs, for example `./run -v fetch`.

---

## Scheduling the daily run

Optional. `scripts/com.local.job-applier.daily.plist.example` is a launchd template with instructions at the top. Nothing is scheduled until you copy and load it yourself. It runs `./run daily` at 08:30, or at the next wake if the Mac was asleep, and logs to `data/daily.log`.

A cron alternative: `30 8 * * * /ABSOLUTE/PATH/TO/job-applier/run daily >> /ABSOLUTE/PATH/TO/job-applier/data/daily.log 2>&1`.

---

## Safety and privacy

| Risk | Protection |
|---|---|
| Accidental submission | No code path submits forms, clicks submit buttons or sends key presses. Tests check the generated scripts for these calls. |
| CAPTCHAs | Never touched. CAPTCHA fields and iframes are skipped. |
| Resume sent to a cloud AI | Cloud providers are blocked until `allow_cloud_providers = true`. The local `fake` and `ollama` providers keep data on your machine. |
| Invented experience | The AI may only reword your bullets. Each rewrite cites its source bullet, and a code check flags any number or technology that is not in that bullet (⚠️ in the packet). Only passing rewrites go into the tailored resume. Evidence that cites a non-existent bullet is discarded, and an unsupported "met" is downgraded. |
| Prompt injection from job postings | Postings and form labels are wrapped as untrusted data, and the model is told to ignore instructions inside them. Model output only becomes validated data or text in local files; it never chooses URLs, file paths or code. |
| Prompt injection or invented facts via writing guidance | Guide text and your notes sit in a labelled, size-capped block that cannot close itself, the prompt limits them to style advice, and the fact check still rejects any added number or tool. Guides are downloaded only when you run `./run guidance fetch`. |
| Spreadsheet formula injection | Every cell written to xlsx or CSV is escaped. |
| Malicious or huge web pages | Only http/https URLs. Requests to private, loopback and link-local addresses are blocked (including via redirects). Response size is capped. Requests to the same host are spaced out. |
| API keys | Read from environment variables or `.env` only. Never logged, never written to usage logs or error messages. |
| Path traversal | Generated file names are slugified and checked to stay inside `data/`. |
| SQL injection | All queries are parameterized. |
| Your personal data in git | `config/profile.toml`, `.env` and `data/` are in `.gitignore`. |

Please also respect each site's terms. The ATS feeds used here are the public job board APIs that companies publish for this purpose, and requests are rate limited.

---

## Project layout

```text
job-applier/
├── run                         entry point (./run <command>)
├── config/
│   ├── settings.toml           providers, paths, limits
│   ├── criteria.toml           rule filter + tier thresholds
│   ├── profile.example.toml    fictional master profile (copy to profile.toml)
│   └── answer_bank.csv         reusable answers
├── samples/                    sample companies sheet (.xlsx with embedded links, .csv)
├── scripts/                    sample-data generator, launchd template
├── src/job_applier/
│   ├── models.py               shared dataclasses (the contracts between modules)
│   ├── validation.py           typed parsing + strict JSON schema for AI output
│   ├── net.py                  the only HTTP client (URL safety, size caps, retries)
│   ├── db.py                   SQLite storage
│   ├── config.py               settings / criteria / profile loading, secrets
│   ├── textutil.py             HTML to text, slugs, remote detection
│   ├── cli.py                  commands
│   ├── sheets/                 xlsx + csv read/write, workbook sync, formula escaping
│   ├── discovery/              link validation, ATS detection, stale-link recovery
│   ├── fetchers/               Greenhouse, Lever, Ashby, Workday, JSON-LD
│   ├── pipeline/               rule filter, ingest (new / closed jobs, canaries)
│   ├── llm/                    provider interface, cache, rate limits, providers
│   ├── scoring/                prompts, scorer, tier computation
│   ├── packet/                 packet prompts, fact check, rendering, LaTeX resume (latex.py), writing guidance (guidance.py)
│   ├── apply/                  form extract/fill scripts, field mapping, answer bank
│   ├── tracker.py              applications
│   └── digest.py               daily digest
└── tests/                      unittest suite + trimmed real API fixtures
```

---

## Testing and verification

```bash
cd ~/Desktop/job-applier
PYTHONPATH=src python3 -m unittest discover -s tests       # whole suite, no network
```

The tests use saved, trimmed responses from the real ATS APIs, so they run offline. Three LaTeX tests compile a real PDF and are skipped when no engine is installed, so they run automatically on your laptop after you install one. Add `-W error::ResourceWarning` after `python3` to also fail on unclosed files. To verify against live data, follow the quick start: `validate` and `fetch` call the real public APIs.

Checks worth doing by hand once:

1. Open `data/workbook.xlsx` in Excel or Numbers and confirm the tabs and links work.
2. Type `shortlist` on one row, `./run sync`, and confirm `./run list --stage shortlisted` shows it.
3. `./run packet <job_id> --provider fake` and confirm the files appear (with the FAKE banner).
4. Run the extract script on any public application form and confirm the field list looks right.
5. On the laptop with LaTeX installed: `./run latex-check`, open the PDF, then `./run packet <ref>` on a shortlisted job and compare `resume.pdf` with `resume.html`.

---

## Limitations

- **Company-hosted career pages** (no ATS, `ats_type = none`) only work when the page publishes schema.org `JobPosting` data. Many do not: in testing, IBM and Shopify both fetched successfully but returned **0 jobs**, with no warning. Treat every `none` company as "check by hand" until it has shown jobs at least once.
- **Workday**: fetching works. Applying usually needs an account per company and a multi-step form; expect to do those by hand with the packet ready.
- **Unsupported ATS** (iCIMS, Taleo, SmartRecruiters, Workable and others) are detected and labelled but not fetched yet. See [Extending it](#extending-it).
- **Model quality**: small local models score reasonably but write weaker text. The fact check catches invented facts, not dull writing.
- **Location is Canada only.** A job passes if its location names Canada, a province or a listed Canadian city, so "Remote - Canada" passes and a bare "Remote" or "Remote - US" is dropped. Limits: a remote role listed only as "Remote - North America" or "Worldwide" is dropped even if it accepts Canadians (add `"north america"` to `locations_include` if you want those); a Canadian city missing from the list is dropped unless the posting also says Canada or a province (add it to `locations_include`); and postings with no location, or a placeholder such as "2 Locations", are kept because they cannot be judged. Short ALL-CAPS entries such as `ON` and `BC` are province codes and match case-sensitively.
- **Re-filtering never touches scored jobs.** After tightening `criteria.toml`, already-scored jobs stay; mark the ones you do not want as `skip`.
- **Scores are a sorting aid**, not a verdict. Read the requirement breakdown (`./run show`).
- **LaTeX is not verified on a real engine yet.** The compile flags (`-no-shell-escape`, Tectonic `--untrusted`), the install commands above and the default template's package list were written from documentation and tested only against a stand-in. `./run latex-check` is the check. The page count is read from the engine's log, so Tectonic builds report no page count and get no page-limit warning.
- **Writing guidance has not been tried with a real model.** The guidance reaches the prompts and the fact check still applies, but how closely a model follows it is unverified. Small local models may ignore long guide excerpts, so keep them short.
- **The HTML and LaTeX resumes are separate files.** Editing one does not change the other; both come from the profile.
- The form scripts were syntax-checked with Node and unit tested, but have not yet been run on a real application page. Try them on one form and check every field before relying on them.
- The Gemini and Claude request shapes follow the public documentation as of November 2026 but have not been run against the live APIs here (no keys). Run `./run doctor` and one `./run score --limit 1` after configuring.

---

## Extending it

- **New ATS**: add `src/job_applier/fetchers/<name>.py` implementing `Fetcher.fetch` (and `enrich` if the list has no descriptions), register it in `fetchers/registry.py`, add URL patterns in `discovery/detect.py`, add a fixture and a test.
- **New model provider**: add `src/job_applier/llm/providers/<name>.py` with `name`, `model`, `is_local` and `complete(LLMRequest) -> LLMResponse`, then add it to `llm/factory.py` and a `[llm.<name>]` section in settings.
- **Google Sheets instead of a local workbook**: not implemented. `src/job_applier/sheets/gsheets.py` holds the class outline and commented example code, but every method raises `NotImplementedError`. Installing the packages alone does not enable it.
- **Browser automation**: built. `src/job_applier/apply/browser.py` drives Playwright; see the `autoapply` and `review` commands.
