"""Read-only probe: how many real application pages can the form automation handle?

For a sample of open jobs it opens each application page in headless Playwright and runs the SAME discovery
steps as the unattended apply (login wall check, the Apply button that reveals the form, frame search, field
extraction, mapping to a fill plan), then STOPS. Contract, enforced by construction:

* nothing is typed, selected, uploaded or submitted; custom dropdowns are NOT opened (so their option lists
  are unknown: see ``ready_dropdown_unverified``);
* the only clicks are a cookie/consent banner button and the Apply entry button the real flow also clicks;
* no sign-in, no model call (``llm=None``: free-text questions are reported as ``needs_model``);
* sequential, 2-3 s pause between jobs, 60 s cap per job, one browser context, closed at the end.

Output never contains field values or profile data: company names, refs, reason codes and field LABELS only.
"""

from __future__ import annotations

import json
import random
import re
import time
from collections import Counter, defaultdict
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Callable, Iterable
from urllib.parse import urlsplit

from .. import browser_launch
from . import browser as _b
from .fields import FillPlan, FormSnapshot

MAX_LIMIT = 60
DEFAULT_LIMIT = 30
PER_JOB_CAP = 60.0
PAUSE_RANGE = (2.0, 3.0)
BUCKETS = ("ready", "human_expected", "partial", "broken")
ATS_ORDER = ("greenhouse", "lever", "ashby", "workday", "smartrecruiters", "workable", "browser")
_ATS_HOSTS = (("greenhouse.io", "greenhouse"), ("lever.co", "lever"), ("ashbyhq.com", "ashby"),
              ("myworkdayjobs.com", "workday"), ("myworkdaysite.com", "workday"),
              ("smartrecruiters.com", "smartrecruiters"), ("workable.com", "workable"))
_KNOWN_HOSTS = tuple(h for h, _ in _ATS_HOSTS) + ("icims.com", "jobvite.com", "taleo.net", "bamboohr.com")

_COOKIE_BOX = ('#onetrust-banner-sdk, [id*="cookie" i], [class*="cookie" i], [id*="consent" i], '
               '[class*="consent" i], [id*="onetrust" i], [aria-label*="cookie" i]')
_COOKIE_BTN = re.compile(r"^\s*(accept( all)?( cookies)?|allow all( cookies)?|i accept|i agree|got it|"
                         r"ok(ay)?|reject all|decline( all)?|dismiss)\s*$", re.I)
_EMAIL_CODE = re.compile(r"verification code|we (have )?sent (you )?(a|an) (code|email)|one-?time (code|passcode)|"
                         r"enter the code|check your (email|inbox)", re.I)
_CREATE_ACCOUNT = re.compile(r"create (an )?account|sign up|register|new user", re.I)
_RESUME_UPLOAD = re.compile(r"^upload your resume", re.I)

_PROFILE_MISSING = re.compile(r"in fixed_answers|not stored in the profile|profile has no|profile location|"
                              r"profile name has no|no username for this site|no phone type", re.I)
# labels that are extractor/UI noise, not a real question
_NOISE_LABEL = re.compile(r"svgs? not supported|^\W*(type|enter) your (response|answer)\W*$|^\W*(select|choose)\W*(one|\.+)?\W*$|"
                          r"^\(unlabelled\)$|^[\W\d_]*$", re.I)

# Owner input: facts or decisions only the owner can supply at review (decision D44 for acknowledgements).
# A required checkbox that only acknowledges / consents:
_ACK_LABEL = re.compile(r"\b(acknowledg\w*|consent\w*|agree\w*|terms|privacy|certify|i have read|i understand|"
                        r"i confirm|accept)\b|^\W*this (role|position|job) is (a |an )?(hybrid|on-?site|remote|in-office)", re.I)
# a question the owner answers: facts missing from the profile and personal decisions
_OWNER_LABEL = re.compile(r"\b(gpa|sat|act|gre|gmat|lsat|mcat|toefl|ielts)\b( score)?|\b(test|exam) scores?\b|security clearance|essential (job )?functions|citizenship|authori[sz]ed to work|work authori[sz]ation|right to work|eligible to work|\baddress\b|travel|relocat|hybrid|on-?site|in-office|"
                          r"personal relationships?|family members?|relatives?|conflicts? of interest|"
                          r"your own call|availab\w*|notice period|start date|visa", re.I)
OWNER_REASON = "owner_input"

# job-level reason priority when several required fields are unfilled (a model would fix needs_model, so last)
_REASON_PRIORITY = ("profile_missing", "option_mismatch", "consent_checkbox", "demographic", "file_other",
                    "unsupported_type", "no_answer", "other_manual", "label_noise")


@dataclass
class ProbeJob:
    ats: str
    company: str
    ref: str
    url: str
    tier: str = ""


@dataclass
class ProbeResult:
    ats: str
    company: str
    ref: str
    bucket: str
    reason: str
    unfilled: list[str] = field(default_factory=list)  # first 3 required-field labels with no value
    seconds: float = 0.0
    notes: list[str] = field(default_factory=list)  # reason codes of the other unfilled fields, flags
    profile_missing_labels: list[str] = field(default_factory=list)  # labels only: facts to add to the profile
    noise_labels: list[str] = field(default_factory=list)  # raw labels that look like extractor noise


# ----------------------------------------------------------------------------- sampling


def ats_key(source: str, company_ats: str, url: str) -> str:
    """Which of the probe's ATS groups a job belongs to."""
    for key in (source, company_ats):
        if key in ATS_ORDER[:-1]:
            return key
    host = (urlsplit(url or "").hostname or "").lower()
    for suffix, key in _ATS_HOSTS:
        if host == suffix or host.endswith("." + suffix):
            return key
    return "browser"


def choose(candidates: Iterable[ProbeJob], n: int, *, ats: str = "", seed: int = 0) -> list[ProbeJob]:
    """Up to ``n`` (hard max 60) jobs spread round-robin over the ATS groups, shuffled by ``seed``."""
    n = max(0, min(int(n), MAX_LIMIT))
    groups: dict[str, list[ProbeJob]] = defaultdict(list)
    for c in candidates:
        if ats and c.ats != ats:
            continue
        groups[c.ats].append(c)
    rng = random.Random(seed)
    order = [k for k in ATS_ORDER if k in groups] + sorted(k for k in groups if k not in ATS_ORDER)
    for k in order:
        groups[k].sort(key=lambda j: j.ref)  # stable base so the same seed gives the same sample
        rng.shuffle(groups[k])
    out: list[ProbeJob] = []
    while len(out) < n and any(groups[k] for k in order):
        for k in order:
            if groups[k] and len(out) < n:
                out.append(groups[k].pop())
    return out


def candidates_from_db(db, ref_of: Callable[[str], str], tier: str = "any") -> list[ProbeJob]:
    """Open, not-yet-applied jobs with an application URL (same URL choice as the real apply)."""
    from .. import autoapply as aa
    from ..models import Stage

    out: list[ProbeJob] = []
    for st in db.list_jobs(stages=[Stage.SCORED, Stage.SHORTLISTED, Stage.PASSED_FILTER]):
        t = str(st.tier.value if st.tier else "")
        if tier in ("fit", "stretch") and t != tier:
            continue
        if db.get_application(st.job.job_id):
            continue
        company = db.get_company(st.job.company_id)
        url = aa.application_url(st.job, company)
        if not url:
            continue
        cats = str(company.ats_type.value if company and company.ats_type else "")
        out.append(ProbeJob(ats_key(st.job.source, cats, url), company.name if company else st.job.company_id,
                            ref_of(st.job.job_id), url, t))
    return out


# ------------------------------------------------------------------------- page probe


def _host_root(url: str) -> str:
    host = (urlsplit(url or "").hostname or "").lower()
    return ".".join(host.split(".")[-2:])


def _dismiss_cookie_banner(page) -> None:
    """Click one consent-banner button (the only non-Apply click the probe may make)."""
    try:
        loc = page.locator(_COOKIE_BOX).get_by_role("button", name=_COOKIE_BTN)
        if loc.count() and loc.first.is_visible():
            loc.first.click(timeout=2000)
            page.wait_for_timeout(300)
    except Exception:  # noqa: BLE001 - a banner we cannot close is not a failure
        pass


class _Timeout(Exception):
    pass


def _label(text: str) -> str:
    return " ".join((text or "").split())[:60] or "(unlabelled)"


def _manual_reason(note: str, kind: str, has_options: bool) -> str:
    n = (note or "").lower()
    if n.startswith("upload your resume"):
        return "resume_upload"
    if _PROFILE_MISSING.search(n):
        return "profile_missing"
    if "free-text question" in n or "llm" in n:
        return "needs_model"
    if n.startswith("no matching option"):
        return "dropdown_unverified" if kind == "combobox" and not has_options else "option_mismatch"
    if "consent checkbox" in n:
        return "consent_checkbox"
    if "demographic" in n:
        return "demographic"
    if "upload this file" in n:
        return "file_other"
    if "unsupported field type" in n:
        return "unsupported_type"
    if "no answer available" in n:
        return "no_answer"
    if n.startswith(("date field", "number field", "answer longer", "checkbox;")):
        return "other_manual"
    return "other_manual"


def _is_owner_item(kind: str, raw: str, reason: str) -> bool:
    """An unfilled required field only the owner can answer. option_mismatch stays a failure."""
    if reason in ("profile_missing", "consent_checkbox"):
        return True
    if reason in ("no_answer", "other_manual") and not _NOISE_LABEL.search(raw or ""):
        if kind == "checkbox" and _ACK_LABEL.search(raw or ""):
            return True
        return bool(_OWNER_LABEL.search(raw or ""))
    return False


def judge_form(snapshot: FormSnapshot, plan: FillPlan) -> tuple[str, str, list[str], list[str], list[str], list[str]]:
    """(bucket, reason, first-3 unfilled labels, notes, profile_missing labels, noise labels) for one form. Pure.

    A required field that only the model would answer does not block: the job is ``ready`` with reason
    ``needs_model`` (the model is not called here)."""
    filled = {f.selector for f in plan.fills}
    manual = {m.selector: m for m in plan.manual}
    opts = {f.selector: bool(f.options) for f in snapshot.fields}
    unfilled: list[tuple[str, str]] = []
    unverified = model = 0
    pm_labels: list[str] = []
    noise: list[str] = []
    ack: list[str] = []
    blank_choice: list[str] = []
    for f in snapshot.fields:
        if not f.required or f.selector in filled:
            continue
        m = manual.get(f.selector)
        reason = _manual_reason(m.note if m else "", f.kind, opts.get(f.selector, False)) if m else "no_answer"
        if reason == "resume_upload":
            continue  # a file upload the tool provides
        if reason == "dropdown_unverified":
            unverified += 1  # the real run opens the menu; the probe may not, so this is unknown, not a miss
            continue
        raw = f.label or f.name
        if _is_owner_item(f.kind, raw, reason):
            if reason == "profile_missing":
                pm_labels.append(_label(raw))
            ack.append(_label(raw) if not _NOISE_LABEL.search(raw or "") else "(unlabelled question)")
            continue
        if reason == "needs_model" and not _NOISE_LABEL.search(raw or ""):
            model += 1
            continue
        if f.kind in ("radio", "checkbox") and f.options and _NOISE_LABEL.search(raw or ""):
            blank_choice.append((raw or "")[:80])  # an unlabelled Yes/No: judged after the loop
            continue
        if _NOISE_LABEL.search(raw or "") and reason != "profile_missing":
            noise.append((raw or "")[:80])
            unfilled.append(("(noise label)", "label_noise"))
            continue
        if reason == "profile_missing":
            pm_labels.append(_label(raw))
        unfilled.append((_label(raw), reason))
    for raw in blank_choice:
        if ack:  # the owner is answering a question on this form anyway; an unlabelled Yes/No sits beside it
            ack.append("(unlabelled question)")
        else:
            noise.append(raw)
            unfilled.append(("(noise label)", "label_noise"))
    notes = []
    if ack:
        notes.append(f"owner_input x{len(ack)}")
        notes += [f"owner: {lb}" for lb in ack]
    if unverified:
        notes.append(f"dropdown_unverified x{unverified}")
    if model:
        notes.append(f"needs_model x{model}")
    if unfilled:
        codes = {r for _, r in unfilled}
        primary = next((r for r in _REASON_PRIORITY if r in codes), sorted(codes)[0])
        notes += sorted(codes - {primary})
        return "partial", primary, [lb for lb, _ in unfilled][:3], notes, pm_labels, noise
    if model:
        return "ready", "needs_model", [], notes, pm_labels, noise
    if ack:
        return "ready", OWNER_REASON, [], notes, pm_labels, noise
    return "ready", "ready_dropdown_unverified" if unverified else "ready", [], notes, pm_labels, noise


def probe_page(page, url: str, make_plan: Callable[[FormSnapshot], FillPlan], *,
               cap: float = PER_JOB_CAP, clock: Callable[[], float] = time.monotonic) -> tuple:
    """Open ``url`` and classify it. Returns (bucket, reason, unfilled labels, notes). Read-only."""
    end = clock() + cap

    def check() -> float:
        left = end - clock()
        if left <= 0:
            raise _Timeout()
        return left

    page.on("dialog", lambda d: d.dismiss())
    try:
        resp = None
        for attempt in (1, 2):  # one retry for a transient early failure; the per-job cap still bounds it all
            started = clock()
            try:
                resp = page.goto(url, wait_until="domcontentloaded", timeout=int(min(30.0, check()) * 1000))
                break
            except _Timeout:
                raise
            except Exception as exc:  # noqa: BLE001
                name = type(exc).__name__
                if attempt == 1 and clock() - started < 10.0 and end - clock() > 25.0:
                    page.wait_for_timeout(2000)
                    continue
                return "broken", "timeout" if "Timeout" in name else "site_error", [], []
        status = resp.status if resp is not None else 0
        _b._settle(page, int(min(6.0, check()) * 1000))
        _dismiss_cookie_banner(page)
        body0 = _b._safe_text(page)
        kind, why = _b.page_verdict(status, page.title(), body0, page.url)
        if kind == "human":
            return "human_expected", why, [], ["bot wall: a human must clear it, the probe does not try"]
        if kind == "blocked":
            return "broken", why, [], ["blocked by the site (not a missing form)"]
        if kind == "closed" and status in (404, 410):
            return "broken", why, [], []
        slow_cap = _b.settle_cap_seconds(url)

        found = None
        clicks = 0
        waited = False  # one stable-DOM wait per page state (initial load, after each Apply click)
        while True:
            check()
            if _b._login_wall(page):
                text = _b._safe_text(page)
                return "human_expected", "account_creation" if _CREATE_ACCOUNT.search(text[:1500]) else "login", [], []
            found = _b._locate_form(page)
            if found is None and not waited:
                waited = True
                _b.wait_dom_stable(page, min(slow_cap, check()), check=check)
                continue
            if found is None and clicks < 3 and _b._click_apply_entry(page):  # the real flow's reveal click
                clicks += 1
                waited = False
                _b._settle(page, int(min(6.0, check()) * 1000))
                continue
            if found is None:
                for _ in range(int(slow_cap * 2)):  # a single-page app may still be drawing
                    check()
                    page.wait_for_timeout(500)
                    if _b._login_wall(page):
                        break
                    found = _b._locate_form(page)
                    if found is not None:
                        break
                if found is None and _b._login_wall(page):
                    continue
            break
        if found is None:
            text = _b._safe_text(page)
            kind, why = _b.page_verdict(200, page.title(), text, page.url)
            if kind == "human":
                return "human_expected", why, [], ["bot wall: a human must clear it, the probe does not try"]
            if kind == "blocked":
                return "broken", why, [], ["blocked by the site (not a missing form)"]
            if kind == "closed":
                return "broken", why, [], []
            if _b.html_bot_wall(page):
                return "human_expected", "captcha", [], ["bot wall: a human must clear it, the probe does not try"]
            if _EMAIL_CODE.search(text):
                return "human_expected", "email_code", [], []
            host = (urlsplit(page.url).hostname or "").lower()
            if _host_root(page.url) != _host_root(url) and not any(host.endswith(k) for k in _KNOWN_HOSTS):
                return "broken", "offsite_redirect", [], []
            if _b.looks_like_listing(page.url, text):
                return "broken", "listing_page", [], ["stored URL is a careers list, not one posting"]
            return "broken", "no_form", [], []

        frame, snapshot = found
        check()
        multistep = _b._find_next(page) is not None  # looked at, never clicked
        plan = make_plan(snapshot)
        bucket, reason, unfilled, notes, pm, noise = judge_form(snapshot, plan)
        if multistep:
            notes.append("multi_step_first_page_only")
        if page.locator(_b._CAPTCHA_SELECTOR).count() > 0:
            notes.append("captcha_at_submit")  # by design the human solves it when reviewing the filled form
            if bucket == "ready" and reason == "ready":
                reason = "captcha_at_submit"
        return bucket, reason, unfilled, notes, pm, noise
    except _Timeout:
        return "broken", "timeout_60s", [], []


# ----------------------------------------------------------------------------- the run


def run_probe(jobs: list[ProbeJob], probe_one: Callable[[ProbeJob], tuple[str, str, list[str], list[str]]], *,
              sleep: Callable[[float], None] = time.sleep, rng: random.Random | None = None,
              log: Callable[[str], None] = print, clock: Callable[[], float] = time.monotonic) -> list[ProbeResult]:
    """Probe each job in turn with a polite pause between jobs. One job's failure never stops the run."""
    rng = rng or random.Random()
    results: list[ProbeResult] = []
    try:
        for i, job in enumerate(jobs, 1):
            if i > 1:
                sleep(rng.uniform(*PAUSE_RANGE))
            t0 = clock()
            try:
                out = tuple(probe_one(job)) + ([], [])
                bucket, reason, unfilled, notes, pm, noise = out[:6]
            except Exception as exc:  # noqa: BLE001
                bucket, reason, unfilled, notes, pm, noise = "broken", "probe_error", [], [type(exc).__name__], [], []
            res = ProbeResult(job.ats, job.company, job.ref, bucket, reason, unfilled[:3], round(clock() - t0, 1),
                              notes, pm, noise)
            results.append(res)
            log(f"[{i}/{len(jobs)}] {job.ats:15} {job.company[:28]:28} {job.ref}  {bucket}/{reason}  ({res.seconds}s)")
    except KeyboardInterrupt:
        log("interrupted; summarising the jobs probed so far")
    return results


def _pct(n: int, total: int) -> str:
    return f"{100 * n / total:.0f}%" if total else "-"


def _is_owner(r: ProbeResult) -> bool:
    return r.bucket == "ready" and r.reason in (OWNER_REASON, "ack_tick_at_review")  # old name from earlier runs


def _owner_labels(r: ProbeResult) -> list[str]:
    return [n[7:] for n in r.notes if n.startswith("owner: ")] + [n[5:] for n in r.notes if n.startswith("ack: ")]


def summarize(results: list[ProbeResult], pages_visited: int | None = None) -> str:
    total = len(results)
    pages = total if pages_visited is None else pages_visited
    lines = [f"Probe summary: {total} job(s), {pages} page(s) visited (read-only: nothing typed, uploaded or submitted)", ""]
    by_ats: dict[str, Counter] = defaultdict(Counter)
    for r in results:
        by_ats[r.ats][r.bucket] += 1
    keys = [k for k in ATS_ORDER if k in by_ats] + sorted(k for k in by_ats if k not in ATS_ORDER)
    head = ["ATS", "jobs", *BUCKETS, "of which owner_input", "reached review", "zero-touch"]
    rows = []
    for k in keys + ["ALL"]:
        sub = results if k == "ALL" else [r for r in results if r.ats == k]
        c = Counter(r.bucket for r in sub)
        n = len(sub)
        own = sum(_is_owner(r) for r in sub)
        reached = sum(r.bucket in ("ready", "human_expected") for r in sub)
        zero = sum(r.bucket == "ready" and not _is_owner(r) for r in sub)
        rows.append([k, str(n), *[f"{c[b]} ({_pct(c[b], n)})" for b in BUCKETS], str(own),
                     f"{reached} ({_pct(reached, n)})", f"{zero} ({_pct(zero, n)})"])
    widths = [max(len(x[i]) for x in [head, *rows]) for i in range(len(head))]
    for row in [head, *rows]:
        lines.append("  ".join(cell.ljust(w) for cell, w in zip(row, widths)))
    good = sum(r.bucket in ("ready", "human_expected") for r in results)
    zero_all = sum(r.bucket == "ready" and not _is_owner(r) for r in results)
    lines += ["", f"Reached review (ready + human_expected + owner_input): {good}/{total} = {_pct(good, total)}  (target >= 90%)",
              f"Zero-touch (ready without owner_input; needs_model counts as ready): {zero_all}/{total} = {_pct(zero_all, total)}",
              "  (owner_input = the form is filled except facts or decisions only the owner can give; failures are "
              "broken / partial)"]
    unv = sum(r.reason == "ready_dropdown_unverified" for r in results)
    if unv:
        lines.append(f"  caveat: {unv} 'ready' job(s) have custom dropdowns the probe does not open; "
                     "their options are unverified.")
    ready_model = sum(r.bucket == "ready" and r.reason == "needs_model" for r in results)
    lines.append(f"  ready_if_model_answers: {sum(r.bucket == 'ready' for r in results)}   "
                 f"ready_without_model: {sum(r.bucket == 'ready' for r in results) - ready_model}   "
                 f"(model never called; {ready_model} job(s) need it for free-text questions)")
    owner = Counter(lb for r in results for lb in _owner_labels(r))
    if owner:
        lines += ["", "Owner input needed at review (label: jobs), the owner's to-do list:"]
        lines += [f"  {n:3}  {lb}" for lb, n in sorted(owner.items(), key=lambda kv: (-kv[1], kv[0]))]
    pm = Counter(lb for r in results for lb in r.profile_missing_labels)
    if pm:
        lines += ["", "Profile facts missing (label: jobs it blocks fill-once candidates):"]
        lines += [f"  {n:3}  {lb}" for lb, n in pm.most_common(15)]
    raw = Counter(lb for r in results for lb in r.noise_labels)
    if raw:
        lines += ["", f"label_noise: {sum(raw.values())} field(s); raw labels (for the extractor owner):"]
        lines += [f"  {n:3}  {lb!r}" for lb, n in raw.most_common(15)]
    fails: dict[str, list[ProbeResult]] = defaultdict(list)
    for r in results:
        if r.bucket in ("partial", "broken", "human_expected") or r.reason in ("captcha_at_submit", "needs_model"):
            fails[f"{r.bucket}/{r.reason}"].append(r)
    if fails:
        lines += ["", "Top reasons (bucket/reason: count, example refs; captcha_at_submit and needs_model are ready):"]
        for key, rs in sorted(fails.items(), key=lambda kv: (-len(kv[1]), kv[0])):
            ex = ", ".join(f"{x.ref} {x.company[:18]}" for x in rs[:3])
            lines.append(f"  {len(rs):3}  {key:34} e.g. {ex}")
    return "\n".join(lines)


_RANK = {"broken": 0, "partial": 1, "human_expected": 2, "owner_input": 2.5, "ready": 3}


def _rank(bucket: str, reason: str) -> float:
    if bucket == "ready" and reason in (OWNER_REASON, "ack_tick_at_review"):
        return _RANK["owner_input"]
    return _RANK.get(bucket, 0)


def compare(old: dict, new: list[ProbeResult]) -> str:
    """Diff this run against a previous JSON: improved / regressed / unchanged per ref and per ATS."""
    prev = {r["ref"]: r for r in old.get("results", [])}
    lines = ["Compared with the previous run (jobs in both):"]
    per_ats: dict[str, Counter] = defaultdict(Counter)
    for r in new:
        o = prev.get(r.ref)
        if o is None:
            continue
        d = _rank(r.bucket, r.reason) - _rank(o.get("bucket", ""), o.get("reason", ""))
        kind = "improved" if d > 0 else "regressed" if d < 0 else "unchanged"
        per_ats[r.ats][kind] += 1
        if kind != "unchanged":
            lines.append(f"  {kind:9} {r.ref} {r.company[:22]:22} {o['bucket']}/{o['reason']} -> {r.bucket}/{r.reason}")
    for k, c in sorted(per_ats.items()):
        lines.append(f"  {k:16} improved {c['improved']}, regressed {c['regressed']}, unchanged {c['unchanged']}")
    if not per_ats:
        lines.append("  no jobs in common")
    return "\n".join(lines)


def results_json(results: list[ProbeResult], pages_visited: int, seed: int) -> dict:
    """Company names, refs, reason codes and field labels only."""
    return {"pages_visited": pages_visited, "seed": seed, "jobs": len(results),
            "ready_or_human_pct": round(100 * sum(r.bucket in ("ready", "human_expected") for r in results)
                                        / max(1, len(results)), 1),
            "zero_touch_pct": round(100 * sum(r.bucket == "ready" and not _is_owner(r) for r in results)
                                    / max(1, len(results)), 1),
            "results": [asdict(r) for r in results]}


def run_command(db, profile, bank, *, ref_of: Callable[[str], str], limit: int = DEFAULT_LIMIT, ats: str = "",
                tier: str = "any", seed: int = 0, json_path: str = "", compare_path: str = "", refs: str = "",
                out: Callable[[str], None] = print) -> int:
    """The `./run probe` command: sample, visit read-only, print the table, optionally write JSON."""
    import logging

    from .mapper import build_plan

    logging.getLogger("job_applier.apply.mapper").setLevel(logging.WARNING)  # one line per plan is noise here
    if limit > MAX_LIMIT:
        out(f"--limit capped at {MAX_LIMIT} per run")
    cands = candidates_from_db(db, ref_of, tier)
    old = json.loads(Path(compare_path).read_text()) if compare_path else None
    if refs:  # re-probe the same jobs: "prev" = the compare file, or a comma list of refs
        want = ([r["ref"] for r in json.loads(Path(refs).read_text()).get("results", [])] if Path(refs).is_file()
                else [x.strip() for x in refs.split(",") if x.strip()])
        jobs = [c for c in cands if c.ref in set(want)][:MAX_LIMIT]
    else:
        jobs = choose(cands, limit, ats=ats, seed=seed)
    if not jobs:
        out("No open jobs with an application URL match those filters.")
        return 0
    states = {ref_of(s.job.job_id): s for s in db.list_jobs()}  # for the mapper's job/company context
    out(f"Probing {len(jobs)} job(s), read-only, ~{len(jobs) * 10 // 60 + 1}+ min. Nothing is typed or submitted.")
    pages = 0
    results: list[ProbeResult] = []
    with _b._sync_playwright()() as pw:
        browser = pw.chromium.launch(**browser_launch.launch_kwargs())
        ctx = browser.new_context()  # default (generic) user agent; one context for the whole run
        try:
            def probe_one(j: ProbeJob):
                nonlocal pages
                st = states[j.ref]
                company = db.get_company(st.job.company_id)

                def make_plan(snapshot):
                    return build_plan(snapshot, job=st.job, company=company, profile=profile, bank=bank,
                                      llm=None, resume_path="")

                page = ctx.new_page()
                try:
                    pages += 1
                    return probe_page(page, j.url, make_plan)
                finally:
                    page.close()

            results = run_probe(jobs, probe_one, log=out)
        finally:
            ctx.close()
            browser.close()
    out("")
    out(summarize(results, pages))
    if old is not None:
        out("")
        out(compare(old, results))
    if json_path:
        p = Path(json_path)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(results_json(results, pages, seed), indent=2))
        out(f"\nJSON written to {p}")
    return 0

