"""Playwright driver: open the application, fill it, upload the resume, wait for approval.

Flow: open page -> find the frame holding the form (embedded Greenhouse/Ashby
forms live in iframes) -> extract fields -> map to answers -> fill -> upload the
resume -> list what is still empty -> screenshot -> ask for approval.

The ONLY click on a submit control happens after ``approve()`` returns "submit",
which the CLI wires to an explicit typed confirmation. Uses a dedicated browser
profile, never your real Chrome. CAPTCHAs are never solved; accounts are created automatically only when [accounts] auto_create is on (D44 reversed).
"""

from __future__ import annotations

import json
import dataclasses
import logging
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

from .. import browser_launch
from . import combobox
from .extract_js import extract_script
from .fields import FieldFill, FillPlan, FormField, FormSnapshot, parse_snapshot
from .fill_js import fill_script
from .handoff import HANDOFF_REASONS, Handoff

log = logging.getLogger("job_applier")

_REAL_CHROME_MARKERS = ("Google/Chrome", "google-chrome", "chromium")
MIN_FORM_FIELDS = 3
_RESUME_LABEL = re.compile(r"resume|\bcv\b|curriculum", re.I)
_COVER_LABEL = re.compile(r"cover", re.I)
_CONFIRM_TEXT = re.compile(
    r"thank you for (applying|your application)|application (has been |was )?(submitted|received)|"
    r"successfully (submitted|applied)|we('| ha)ve received your application", re.I)
# Buttons that only move to the next step. Deliberately narrow: a bare "Continue" can be a final
# submit on some sites, so it is never clicked automatically (you are asked to do it).
_NEXT_RE = re.compile(r"^\s*(next|next step|save (and|&) continue|continue to [\w ]{2,30})\s*$", re.I)
_SUBMIT_RE = re.compile(r"submit|send application|finish|complete application|\bapply\b", re.I)
try:
    from playwright.sync_api import Error as PlaywrightError
except ImportError:  # Playwright is optional until a browser run
    PlaywrightError = Exception  # type: ignore[assignment,misc]

# what a site says while a file is going in / once it is in (see _wait_uploaded)
_UPLOAD_DONE = re.compile(r"successfully uploaded|upload(ed)? (complete|successful)|uploaded successfully", re.I)
_UPLOAD_BUSY = re.compile(r"loading|uploading|processing|scanning", re.I)
# Lever and others: a truncated file name plus "Success!" beside the file input
_UPLOAD_OK = re.compile(r"\bsuccess(ful(ly)?)?\b|\buploaded\b|upload(ed)? (complete|successful)", re.I)
BLOCK_BACKOFF_MS = 20000  # wait before the one retry of a CloudFront "request could not be satisfied" page
_CLOUDFRONT = re.compile(r"the request could not be satisfied|request blocked\.? we can'?t connect", re.I)
MAX_STEPS = 12
MAX_ASSISTS = 6
_CAPTCHA_SELECTOR = ('iframe[src*="recaptcha"], iframe[src*="hcaptcha"], iframe[src*="turnstile"], '
                     '.g-recaptcha, .h-captcha, .cf-turnstile')

_EMPTY_JS = r"""
(function (specs) {
  var out = [];
  var SELECTED = /(^|[\s_-])(selected|active|checked|pressed)([\s_-]|$)/i;
  function pressed(n) {
    return n.getAttribute("aria-pressed") === "true" || n.getAttribute("aria-checked") === "true" ||
      n.getAttribute("aria-selected") === "true" || n.checked === true ||
      SELECTED.test(typeof n.className === "string" ? n.className : "");
  }
  // A file box that re-rendered after the upload (Ashby): the file name or a Replace/Remove button shows in its container.
  function fileChip(inp) {
    var c = inp.parentElement, best = null, hops = 0;
    while (c && c !== document.body && hops < 5) {
      if (c.querySelector('input:not([type="hidden"]):not([type="file"]), select, textarea')) { break; }
      best = c; c = c.parentElement; hops++;
    }
    if (!best) { return false; }
    var name = /[\w)\]-]\.(pdf|docx?|rtf|odt|txt)\b/i;
    if (String(best.innerText || "").split("\n").some(function (l) { return name.test(l); })) { return true; }
    return Array.prototype.some.call(best.querySelectorAll('button, [role="button"], a'), function (b) {
      var t = String(b.innerText || "").replace(/\s+/g, " ").trim(), a = b.getAttribute("aria-label") || b.getAttribute("title") || "";
      return /^(replace|remove|delete|clear)( (file|resume|cv))?$/i.test(t) || /^(replace|remove|delete)\b/i.test(a);
    });
  }
  specs.forEach(function (s) {
    if (s.done) { return; }
    var nodes;
    try { nodes = Array.prototype.slice.call(document.querySelectorAll(s.selector)); } catch (e) { nodes = []; }
    if (!nodes.length) { return; }
    var first = nodes[0], empty;
    var isBtn = first.tagName === "BUTTON" || first.getAttribute("role") === "button";
    if (isBtn && first.getAttribute("aria-haspopup") !== "listbox") {
      empty = !nodes.some(pressed);  // a Yes/No button group: one of them has to be on
    } else if (first.tagName === "BUTTON") {
      empty = !String(first.innerText || "").trim() || /^select one$/i.test(String(first.innerText).trim());
    } else if (first.closest('[data-automation-id="multiselectInputContainer"]')) {
      var mc = first.closest('[data-automation-id="multiSelectContainer"]');
      empty = !mc || /^\s*0 items selected/i.test(mc.innerText || "");
    } else if (first.getAttribute("role") === "combobox") {
      var box = first.closest(".select__control");
      if (!box && !/^(INPUT|TEXTAREA)$/.test(first.tagName)) {
        empty = !String(first.innerText || first.getAttribute("aria-valuetext") || "").trim();  // a custom, non-input dropdown
      } else {
        empty = !(box && box.querySelector(".select__single-value"));
      }
    } else if (first.type === "radio" || first.type === "checkbox") {
      empty = !nodes.some(function (n) { return n.checked; });
    } else if (first.type === "file") {
      empty = !(first.files && first.files.length) && !fileChip(first);
    } else {
      empty = !String(first.value || "").trim();
    }
    if (empty) { out.push(s.label); }
  });
  return out;
})
"""


@dataclass
class Summary:
    url: str
    filled: int = 0
    needs_review: list[str] = field(default_factory=list)
    manual: list[str] = field(default_factory=list)
    required_empty: list[str] = field(default_factory=list)
    uploaded: list[str] = field(default_factory=list)
    captcha: bool = False
    screenshot: str = ""
    notes: list[str] = field(default_factory=list)
    held_pages: list = field(default_factory=list, repr=False)  # pages a ``park`` callback asked to keep open


@dataclass
class Parked:
    """The review page of a filled application, handed to a ``park`` callback (web app). The callback sets
    ``keep`` to leave the page open for later, or returns "submit" to go through the guarded submit now."""

    page: object
    frame: object
    snapshot: FormSnapshot
    plan: FillPlan
    acc: Summary
    learn: Callable | None = None
    keep: bool = False


@dataclass
class BrowserResult:
    status: str  # submitted | submit_unconfirmed | failed | held | skipped | no_form | closed | needs_login | needs_human | ready_to_review
    summary: Summary
    plan: FillPlan | None = None
    reason: str = ""  # with needs_human: login | captcha | needs_input | form_errors | no_form | stuck


class NeedsHuman(Exception):
    """Raised in unattended mode where an attended run would block waiting for a person."""

    def __init__(self, reason: str, message: str):
        super().__init__(message)
        self.reason = reason


def classify_assist(message: str) -> str:
    """Why we need a person, from the message the step loop would have shown."""
    m = message.lower()
    if "bot check" in m or "captcha" in m:
        return "captcha"
    if m.startswith("sign in") or "create the account" in m:
        return "login"
    if "did not advance" in m:
        return "form_errors"
    if "still needs you" in m:
        return "needs_input"
    if "can't find the application form" in m:
        return "no_form"
    return "stuck"


def _sync_playwright():
    try:
        from playwright.sync_api import sync_playwright
    except ImportError as e:
        raise RuntimeError("Playwright is required: pip install playwright && playwright install chromium") from e
    return sync_playwright


def _best_frame(page, min_fields: int = MIN_FORM_FIELDS) -> tuple[object, FormSnapshot] | None:
    best: tuple[object, FormSnapshot] | None = None
    for frame in page.frames:
        try:
            snap = parse_snapshot(json.dumps(frame.evaluate(extract_script())))
        except Exception:  # detached or cross-origin-blocked frame
            continue
        if best is None or len(snap.fields) > len(best[1].fields):
            best = (frame, snap)
    return best if best and len(best[1].fields) >= min_fields else None


def _safe_text(page) -> str:
    try:
        return page.inner_text("body", timeout=3000)[:4000]
    except Exception:
        return ""


def _page_text(page, timeout: int = 3000) -> str:
    """Visible text of the page AND its iframes (an embedded form's text is not in the parent's body).
    Raises PlaywrightError only when the main document itself cannot be read."""
    body = page.inner_text("body", timeout=timeout)
    for frame in page.frames:
        if frame is page.main_frame:
            continue
        try:
            body += "\n" + frame.inner_text("body", timeout=1000)
        except Exception:  # a detached or still-loading frame
            continue
    return body


# ------------------------------------------------------------------ cookie / consent banners

_CONSENT_JS = r"""
(function (mode) {
  var KNOWN_REJECT = ['#onetrust-reject-all-handler', '#CybotCookiebotDialogBodyButtonDecline',
    '#didomi-notice-disagree-button', '.osano-cm-denyAll', '[data-testid="uc-deny-all-button"]',
    '.iubenda-cs-reject-btn', '#truste-consent-required', '#cookie-reject', '#reject-cookies'];
  var REJECT = /^(reject all( cookies)?|decline all( cookies)?|deny all( cookies)?|reject( non[- ]essential( cookies)?)?|decline( cookies)?|deny|necessary( cookies)? only|only (strictly )?(necessary|essential)( cookies)?|essential( cookies)? only|use necessary cookies only|continue without accepting)$/i;
  var KNOWN = ['#onetrust-accept-btn-handler', '#accept-recommended-btn-handler',
    '#CybotCookiebotDialogBodyLevelButtonLevelOptinAllowAll', '#CybotCookiebotDialogBodyButtonAccept',
    '#truste-consent-button', '#didomi-notice-agree-button', '.osano-cm-accept-all', 'button.cc-allow',
    'button.cc-dismiss', '[data-testid="uc-accept-all-button"]', '#cookie-accept', '#accept-cookies',
    '#cmpwrapper .cmpboxbtnyes', '.iubenda-cs-accept-btn', '#ccc-notify-accept'];
  var CTX = /cookie|consent|gdpr|onetrust|cookiebot|trustarc|truste|osano|didomi|usercentrics|iubenda|cmp|privacy[-_ ]?(banner|notice|settings|preferences)/i;
  var STRONG = /^(accept all( cookies)?|allow all( cookies)?|accept (all )?(and|&) (close|continue)|accept cookies|allow cookies|i accept( all)?( cookies)?|agree (and|&) (close|continue|proceed))$/i;
  var WEAK = /^(accept|i agree|agree|got it|ok|okay|allow|accept & close)$/i;
  var NOT = /reject|decline|deny|manage|settings|preferences|customi[sz]e|necessary only|more|learn|policy|terms|submit|application/i;
  function text(s) { return String(s == null ? "" : s).replace(/\s+/g, " ").trim(); }
  function shown(el) {
    var r = el.getBoundingClientRect(), cs = getComputedStyle(el);
    return cs.visibility !== "hidden" && cs.display !== "none" && r.width > 0 && r.height > 0;
  }
  // a control inside a form that has real inputs belongs to the application, never to a cookie banner
  function inRealForm(el) {
    var f = el.closest("form");
    return !!f && f.querySelectorAll('input:not([type=hidden]):not([type=checkbox]):not([type=submit]):not([type=button]), select, textarea').length > 0;
  }
  function inConsentBox(el) {
    var n = el, hops = 0;
    while (n && n.nodeType === 1 && hops < 10) {
      var sig = (n.id || "") + " " + (typeof n.className === "string" ? n.className : "") + " " +
        (n.getAttribute("aria-label") || "") + " " + (n.getAttribute("data-testid") || "");
      if (CTX.test(sig)) { return true; }
      if ((n.getAttribute("role") === "dialog" || n.getAttribute("role") === "alertdialog") &&
          /cookie/i.test(n.innerText || "")) { return true; }
      n = n.parentElement; hops++;
    }
    return false;
  }
  var chosen = null;
  var known = mode === "reject" ? KNOWN_REJECT : KNOWN;
  for (var i = 0; i < known.length && !chosen; i++) {
    var k = document.querySelector(known[i]);
    if (k && shown(k) && !inRealForm(k)) { chosen = k; }
  }
  if (!chosen) {
    var els = document.querySelectorAll('button, [role="button"], a[role="button"], input[type="button"]');
    for (var j = 0; j < els.length && !chosen; j++) {
      var el = els[j];
      if (el.type === "submit" || !shown(el) || inRealForm(el)) { continue; }
      var t = text(el.innerText || el.value || el.getAttribute("aria-label"));
      if (!t || t.length > 40) { continue; }
      if (mode === "reject") {
        if (REJECT.test(t) && inConsentBox(el)) { chosen = el; }
        continue;
      }
      if (NOT.test(t)) { continue; }
      if (STRONG.test(t) || (WEAK.test(t) && inConsentBox(el))) { chosen = el; }
    }
  }
  if (!chosen) { return false; }
  chosen.setAttribute("data-ja-consent", "1");
  return true;
})
"""


def _dismiss_consent(page, rounds: int = 3, accept_fallback: bool = False) -> int:
    """Dismiss cookie/consent banners (page and iframes), preferring "Reject all" / "Necessary only" (decision
    A14). Only when ``accept_fallback`` is set and no reject-style button exists is an "Accept all" clicked:
    callers set it only after the form could not be found, i.e. the banner really blocks the page. Returns
    how many banners were dismissed. Only clearly cookie-consent controls match; nothing inside a form with
    inputs, and never a submit control. Never raises."""
    done = 0
    modes = ["reject"] + (["accept"] if accept_fallback else [])
    for _ in range(rounds):
        clicked = False
        try:
            frames = list(page.frames)
        except Exception:
            return done
        for mode in modes:
            for frame in frames:
                try:
                    if not frame.evaluate(_CONSENT_JS, mode):
                        continue
                    loc = frame.locator('[data-ja-consent="1"]').first
                    try:
                        loc.click(timeout=3000)
                    except Exception:
                        loc.evaluate("el => el.click()")  # an overlay or animation in the way
                    try:
                        loc.evaluate("el => el.removeAttribute('data-ja-consent')", timeout=500)
                    except Exception:
                        pass
                    clicked = True
                    done += 1
                except Exception:
                    continue
            if clicked:
                break  # a reject click is enough; accept is only tried when nothing was rejectable
        if not clicked:
            break
        try:
            page.wait_for_timeout(600)  # the banner animates away; a second layer may follow
        except Exception:
            break
    return done


# ------------------------------------------------------------------ embedded / hosted forms

_ATS_HOST = re.compile(
    r"(^|\.)(greenhouse\.io|lever\.co|ashbyhq\.com|workable\.com|smartrecruiters\.com|"
    r"myworkdayjobs\.com|icims\.com|jobvite\.com|bamboohr\.com|recruitee\.com|teamtailor\.com)$", re.I)


def _hosted_form_url(page, tried: set[str]) -> str | None:
    """The hosted application page of an embedded ATS form: an ATS iframe's source (a Greenhouse
    ``embed/job_app?for=X&token=N`` becomes ``job-boards.greenhouse.io/X/jobs/N``), else a link to an ATS host."""
    from urllib.parse import parse_qs, urlsplit
    cands: list[str] = []
    try:
        srcs = page.eval_on_selector_all(
            "iframe[src], a[href]", "els => els.map(e => e.src || e.href || '')")
    except Exception:
        srcs = []
    for src in srcs + [f.url for f in page.frames]:
        try:
            u = urlsplit(src)
        except ValueError:
            continue
        if u.scheme not in ("http", "https") or not _ATS_HOST.search(u.hostname or ""):
            continue
        q = parse_qs(u.query)
        if (u.hostname or "").endswith("greenhouse.io") and "/embed/job_app" in u.path and q.get("for") and q.get("token"):
            cands.append(f"https://job-boards.greenhouse.io/{q['for'][0]}/jobs/{q['token'][0]}")
        elif u.path.strip("/"):
            cands.append(src)
    current = page.url.split("#")[0]
    for c in cands:
        if c not in tried and c.split("#")[0] != current:
            return c
    return None


def _nudge_iframes(page) -> None:
    """Lazy-loaded iframes only load when scrolled into view. Scrolling is all this does."""
    try:
        page.evaluate("() => document.querySelectorAll('iframe').forEach(f => f.scrollIntoView({block: 'center'}))")
    except Exception:
        pass


def _frame_report(page) -> str:
    """For the no_form note: which embedded frames exist and what an empty ATS frame says."""
    from urllib.parse import urlsplit
    bits: list[str] = []
    for frame in page.frames:
        if frame is page.main_frame:
            continue
        host = urlsplit(frame.url).hostname or ""
        if not host:
            continue
        if _ATS_HOST.search(host):
            try:
                said = " ".join(frame.inner_text("body", timeout=1000).split())[:60]
            except Exception:
                said = ""
            bits.append(f"{host} (form frame, no fields found{': ' + said if said else ''})")
        else:
            bits.append(host)
    return "; ".join(bits[:5])


_APPLY_NAME = re.compile(
    r"^\s*(apply|apply now|apply here|apply online|apply today|easy apply|apply externally|apply manually|"
    r"apply (for|to) (this |the |a )?(job|role|position|opening|vacancy|posting|post)|"
    r"apply (for )?this role|i'?m interested|i am interested|interested in this (job|role)\?*|"
    r"start (your )?application|begin (your )?application|(continue|resume) (your )?application)\s*$", re.I)
_APPLY_HREF_TEXT = re.compile(r"\bappl(y|ication)\b", re.I)
_APPLY_HREF_NOT = re.compile(r"submit|sign ?in|log ?in|status|track|saved|withdraw|already|policy|privacy|"
                             r"faq|help|process|tips|how to|learn", re.I)


def _click_apply_entry(page) -> bool:
    """Landing pages often hide the form behind an Apply button or link. A visible one is clicked; when a link's
    click is blocked (a banner overlay, a new-tab link) its address is opened instead. Role locators see into
    OPEN shadow roots (SmartRecruiters' "I'm interested" link lives in one). A last resort is a short visible
    link whose address has an apply path segment (``/apply``, ``?apply=1``)."""
    _dismiss_consent(page)
    attempts = [page.get_by_role(role, name=_APPLY_NAME) for role in ("link", "button")]
    attempts.append(page.locator('a[href*="/apply" i], a[href*="apply=" i], a[href*="/application" i]'))
    attempts.append(page.get_by_text(_APPLY_NAME))  # an <a> with no href is neither a link nor a button to the role locators
    for idx, loc in enumerate(attempts):
        is_link = idx in (0, 2)
        try:
            n = min(loc.count(), 6)
        except Exception:
            continue
        for i in range(n):
            item = loc.nth(i)
            try:
                if not item.is_visible():
                    continue
                if idx == 2:  # the href fallback: only short apply-ish link text, never a submit/sign-in link
                    label = " ".join((item.inner_text(timeout=1000) or "").split())
                    if not label or len(label) > 40 or _APPLY_HREF_NOT.search(label) or not _APPLY_HREF_TEXT.search(label):
                        continue
                href = item.get_attribute("href", timeout=1000) if is_link else None
                try:
                    item.click(timeout=5000)
                except Exception:
                    if not (href and re.match(r"https?://", page.evaluate("h => new URL(h, location.href).href", href))):
                        raise
                    page.goto(page.evaluate("h => new URL(h, location.href).href", href),
                              wait_until="domcontentloaded", timeout=30000)
                page.wait_for_load_state("domcontentloaded", timeout=15000)
                return True
            except Exception:
                continue
    return False


def _follow_new_tab(ctx, page, before: list, wait_ms: int = 1500):
    """The page to carry on with after an Apply click: a tab the click opened, else the same page."""
    for _ in range(wait_ms // 250):
        fresh = [p for p in ctx.pages if p not in before]
        if fresh:
            np = fresh[-1]
            try:
                np.on("dialog", lambda d: d.dismiss())
                np.wait_for_load_state("domcontentloaded", timeout=20000)
            except Exception:  # noqa: BLE001
                pass
            return np
        page.wait_for_timeout(250)
    return page


def _settle(page, ms: int = 8000) -> None:
    try:
        page.wait_for_load_state("networkidle", timeout=ms)
    except Exception:
        pass


# ------------------------------------------------------------------ page verdicts and bounded waiting

_CLOSED = re.compile(
    r"error=true|no longer (open|available|accepting)|not (currently )?accepting (any )?applications|"
    r"position (has been|is|was) (filled|closed)|(job|role|posting|vacancy|requisition) (is |has been |was )?"
    r"(closed|not found|filled|removed|expired)|this job has (expired|been (closed|removed))|"
    r"page (you are looking for )?(does not|doesn't) exist|posting (is )?(closed|unavailable)|"
    r"(job|position|role) (is )?(no longer|not) (open|available|active)", re.I)
_BOT_WALL = re.compile(r"just a moment|security check|verify (that )?you are (a )?human|checking your browser|"
                       r"are you a robot|performing security verification|attention required|unusual traffic", re.I)
_DENIED = re.compile(r"access denied|forbidden|request blocked|you (have been|are) blocked", re.I)
_LISTING = re.compile(r"current openings|open positions|browse jobs|view all (jobs|openings)|"
                      r"search (for )?jobs|jobs? by department|all (jobs|openings)", re.I)
_SLOW_ATS = ("myworkdayjobs.com", "myworkdaysite.com", "smartrecruiters.com", "smartr.me", "icims.com", "taleo.net")


def page_verdict(status: int, title: str, text: str, url: str = "") -> tuple[str, str]:
    """Classify a loaded page that has no form. Returns ("", "") when nothing special, else (kind, reason) with
    kind in {"human", "blocked", "closed", "listing"}: a bot wall is ``human``/``captcha`` (never bypassed), an
    HTTP 403/429 or an Access Denied page is ``blocked``, 404/410 or closed-posting text is ``closed``."""
    head = (title or "") + " " + (text or "")[:600]
    if _CLOUDFRONT.search((text or "")[:400]) and len((text or "").strip()) < 1500:
        return "blocked", "blocked_cloudfront"
    if _BOT_WALL.search(head):
        return "human", "captcha"
    if status in (403, 429):
        return "blocked", f"blocked_http_{status}"
    if _DENIED.search((title or "") + " " + (text or "")[:300]) and len((text or "").strip()) < 600:
        return "blocked", "blocked"
    if status in (404, 410):
        return "closed", "closed_posting"
    if status >= 400:
        return "blocked", f"http_{status}"
    if _CLOSED.search((url or "") + " " + (text or "")[:4000]):
        return "closed", "closed_posting"
    return "", ""


_HTML_WALL = re.compile(r"captcha-delivery\.com|datadome|challenges\.cloudflare\.com|px-captcha|perimeterx", re.I)


def html_bot_wall(page) -> bool:
    """A bot-wall challenge drawn with no visible text (DataDome, PerimeterX, Cloudflare): the page markup names
    the vendor while the body is empty. A human clears it; it is never worked around."""
    try:
        if len((_safe_text(page) or "").strip()) > 200:
            return False
        return bool(_HTML_WALL.search(page.content()[:20000]))
    except Exception:  # noqa: BLE001
        return False


def looks_like_listing(url: str, text: str) -> bool:
    """A careers home / search-results page rather than one posting: no Apply entry, a list of openings."""
    from urllib.parse import urlsplit
    path = urlsplit(url or "").path.strip("/")
    return len(path.split("/")) <= 1 and bool(_LISTING.search((text or "")[:1500]))


def settle_cap_seconds(url: str) -> float:
    """How long a page may keep drawing before we call it empty: slow ATS apps get longer."""
    host = (re.sub(r"^https?://", "", url or "").split("/")[0]).lower()
    return 16.0 if any(host.endswith(h) for h in _SLOW_ATS) else 8.0


_COUNT_JS = r"""
(function () {
  var n = 0;
  function walk(root) {
    n += root.querySelectorAll('input:not([type=hidden]), select, textarea, button, a[href]').length;
    root.querySelectorAll('*').forEach(function (e) { if (e.shadowRoot) { walk(e.shadowRoot); } });
  }
  walk(document);
  return n;
})()
"""


def _element_count(page) -> int:
    total = 0
    for frame in list(page.frames):
        try:
            total += int(frame.evaluate(_COUNT_JS))
        except Exception:
            continue
    return total


def _scroll_lazy(page) -> None:
    """Lazy content and lazy iframes load when scrolled to. Scrolling to the bottom and back is all this does."""
    _nudge_iframes(page)
    try:
        page.evaluate("() => { window.scrollTo(0, document.body.scrollHeight); window.scrollTo(0, 0); }")
    except Exception:
        pass


def wait_dom_stable(page, seconds: float = 8.0, interval_ms: int = 500, check: Callable[[], object] | None = None) -> bool:
    """Bounded wait until the page stops changing: two consecutive element counts (inputs, buttons, links; open
    shadow roots and frames included) taken ``interval_ms`` apart are identical. Returns True when stable,
    False at the cap. ``check`` is called each tick (the probe's per-job deadline raises from it)."""
    ticks = max(1, int(seconds * 1000 / interval_ms))
    prev = None
    for tick in range(ticks):
        if check is not None:
            check()
        try:
            cur = _element_count(page)
        except Exception:
            cur = -1
        if prev is not None and cur == prev and cur >= 0:
            return True
        prev = cur
        if tick == 1:
            _scroll_lazy(page)
        try:
            page.wait_for_timeout(interval_ms)
        except Exception:
            return False
    return False


def _already_attached(page, resume_pdf: str) -> bool:
    """True when the page already lists this resume file (so uploading again would add a duplicate)."""
    try:
        body = _page_text(page)
    except PlaywrightError:
        return False
    return bool(resume_pdf) and Path(resume_pdf).name in body


def _upload_landed(page, resume_pdf: str, tries: int = 8) -> bool:
    """Did the file go in even though the call errored? Workday re-renders its file box and the call can hang."""
    name = Path(resume_pdf).name
    for _ in range(tries):
        try:
            body = _page_text(page, 2000)
            if _UPLOAD_DONE.search(body) or name in body:
                return True
        except PlaywrightError:
            pass
        page.wait_for_timeout(500)
    return False


def _cover_only(f: FormField) -> bool:
    """A cover-letter slot. A combined slot ("Resume, Cover Letter and Transcript") is the resume's."""
    text = f.label + " " + f.name
    return bool(_COVER_LABEL.search(text)) and not _RESUME_LABEL.search(text)


def _upload_cover(frame, snapshot: FormSnapshot, cover_path: str, ok: set[str] | None = None) -> list[str]:
    """Attach the cover note file to a slot that is only for a cover letter (never twice)."""
    done: list[str] = []
    if not cover_path or not Path(cover_path).is_file():
        return done
    for k, f in enumerate(snapshot.fields):
        if f.kind != "file" or not _cover_only(f):
            continue
        if Path(cover_path).name in _page_text(frame.page, 2000):
            continue
        try:
            frame.locator(f.selector).set_input_files(cover_path, timeout=8000)
        except PlaywrightError:
            continue
        done.append(f.label or f.name or f.selector)
        if ok is not None:
            ok.add(f.selector)
    return done


def _upload(frame, snapshot: FormSnapshot, resume_pdf: str, problems: list[str] | None = None,
            ok: set[str] | None = None) -> list[str]:
    done: list[str] = []
    files = [f for f in snapshot.fields if f.kind == "file"]
    candidates = [f for f in files if not _cover_only(f)]
    explicit = [f for f in candidates if _RESUME_LABEL.search(f.label + " " + f.name)]
    chosen = explicit[:1] or candidates[:1]  # no label says "resume": the first non-cover file box is it
    for k, f in enumerate(files):
        if not resume_pdf or f not in chosen:
            continue
        name = f.label or f.name or f.selector
        if _already_attached(frame.page, resume_pdf):  # a revisited step, or a retry: never attach a second copy
            done.append(name)
            if ok is not None:
                ok.add(f.selector)
            continue
        # recorded selector first, then "the k-th file input on the page" (a position path can go stale)
        for loc in (frame.locator(f.selector), frame.locator('input[type="file"]').nth(k)):
            try:
                loc.set_input_files(resume_pdf, timeout=8000)
                done.append(name)
                if ok is not None:
                    ok.add(f.selector)
                break
            except PlaywrightError as e:
                last = str(e).splitlines()[0][:120]
                if _upload_landed(frame.page, resume_pdf):
                    done.append(name)  # it went in despite the error; attaching again would add a second copy
                    if ok is not None:
                        ok.add(f.selector)
                    break
        else:
            if problems is not None:
                problems.append(f"could not attach the resume to {name}: {last}")
    return done


_UPLOAD_BOX_JS = r"""
(function () {
  var inputs = Array.prototype.slice.call(document.querySelectorAll('input[type="file"]'));
  var cover = /cover/i, pick = null;
  for (var i = 0; i < inputs.length; i++) {
    var t = (inputs[i].name || "") + " " + (inputs[i].id || "") + " " + (inputs[i].getAttribute("aria-label") || "");
    if (!cover.test(t)) { pick = inputs[i]; break; }
  }
  if (!pick) { return null; }
  var sel = 'li, fieldset, [class*="form-group"], [class*="question"], [class*="upload"], [class*="field"], [data-automation-id*="file"]';
  var box = pick.closest(sel) || pick.parentElement;
  if (box && box.parentElement && String(box.innerText || "").trim().length < 3) { box = box.parentElement; }
  return String(box ? box.innerText || "" : "").slice(0, 1500);
})()
"""


def _upload_box_text(page) -> str | None:
    """Text of the resume file input's own container (not the page), or None when no file input is found."""
    for frame in page.frames:
        try:
            got = frame.evaluate(_UPLOAD_BOX_JS)
        except PlaywrightError:
            continue
        if got is not None:
            return got
    return None


def _wait_uploaded(page, resume_pdf: str, seconds: int = 30) -> bool:
    """Wait until the site is done taking the file. Workday shows the name at once with 'loading' beside it;
    clicking Next then leaves a 'file required' error. Lever shows a truncated name plus 'Success!'.
    Busy words are looked for only inside the upload widget's own container, never the whole page (a location
    widget elsewhere can say 'Loading'). Sites that never echo the name are not held up: with no busy sign
    after a few seconds the upload is assumed to be in."""
    name = Path(resume_pdf).name
    stem = Path(resume_pdf).stem.lower()[:8]
    marker_since: int | None = None
    for tick in range(seconds * 2):
        try:
            box = _upload_box_text(page)
            body = box if box is not None else _page_text(page, 2000)
            low = body.lower()
            if _UPLOAD_DONE.search(body):
                return True
            marked = bool(_UPLOAD_OK.search(body)) or name.lower() in low or (len(stem) >= 4 and stem in low)
            if marked and box is not None:
                if marker_since is None:
                    marker_since = tick
                if not _UPLOAD_BUSY.search(body):
                    return True
                # a success/file-name marker with a busy word inside the widget: give it a few seconds, no more
                if re.search(r"\bsuccess", body, re.I) or tick - marker_since >= 16:
                    return True
            elif marked:
                i = low.find(name.lower())
                after = body[i + len(name): i + len(name) + 40] if i >= 0 else ""
                if not _UPLOAD_BUSY.search(after):
                    page.wait_for_timeout(800)  # settled; make sure it was not just a flicker
                    again = _page_text(page, 2000)
                    j = again.lower().find(name.lower())
                    if j < 0 or not _UPLOAD_BUSY.search(again[j + len(name): j + len(name) + 40]):
                        return True
            elif tick >= 6 and not _UPLOAD_BUSY.search(body):
                return True  # the page never shows file names and nothing says it is still working
        except PlaywrightError:  # a page that is navigating can fail one read; try again
            pass
        page.wait_for_timeout(500)
    return False


def _required_empty(frame, snapshot: FormSnapshot, uploaded: set[str] | None = None) -> list[str]:
    """Labels of required fields still empty. A file box the tool attached to counts as filled."""
    specs = [{"selector": f.selector, "label": f.label or f.name, "done": f.kind == "file" and f.selector in (uploaded or ())}
             for f in snapshot.fields if f.required]
    if not specs:
        return []
    try:
        return list(frame.evaluate(_EMPTY_JS + "(" + json.dumps(specs) + ")"))
    except Exception:
        return []


def _learn(learn, frame, snapshot: FormSnapshot, plan: FillPlan) -> None:
    if learn is None:
        return
    try:
        learn(snapshot, plan, combobox.read_values(frame, snapshot))
    except Exception:  # learning must never get in the way of an application
        pass


_SUBMIT_LABEL = re.compile(r"^\s*(submit( (my )?application)?|send application|complete application|finish|apply now)\s*$", re.I)
_SUBMIT_REJECT = re.compile(r"\b(with|using|via|linkedin|indeed|google|facebook|seek|resume|autofill)\b", re.I)


def _control_label(loc) -> str:
    try:
        label = (loc.inner_text(timeout=1000) or "").strip()
        if not label:
            label = loc.get_attribute("value", timeout=1000) or loc.get_attribute("aria-label", timeout=1000) or ""
        return label.strip()
    except Exception:
        return ""


def _in_filled_form(loc) -> bool:
    try:
        return bool(loc.evaluate(
            "el => { const f = el.closest('form'); return !!f && f.querySelectorAll("
            "'input:not([type=hidden]):not([type=submit]):not([type=button]), select, textarea').length > 0; }"))
    except Exception:
        return False


def _pick_submit(candidates: list):
    if len(candidates) == 1:
        return candidates[0]
    in_form = [c for c in candidates if _in_filled_form(c)]
    return in_form[0] if len(in_form) == 1 else None  # ambiguous: the caller holds and you finish by hand


def _find_submit(frame):
    """Only a control that clearly means final submission; ambiguity or login-style buttons give None."""
    typed = []
    for sel in ('button[type="submit"]', 'input[type="submit"]'):
        loc = frame.locator(sel)
        for i in range(loc.count()):
            item = loc.nth(i)
            if item.is_visible() and not _SUBMIT_REJECT.search(_control_label(item)):
                typed.append(item)
    if typed:
        return _pick_submit(typed)
    named = []
    loc = frame.get_by_role("button")
    for i in range(loc.count()):
        item = loc.nth(i)
        label = _control_label(item)
        if item.is_visible() and _SUBMIT_LABEL.match(label) and not _SUBMIT_REJECT.search(label):
            named.append(item)
    return _pick_submit(named) if named else None


def _login_wall(page) -> bool:
    """A visible password box means a sign-in / create-account page; that stays manual."""
    for frame in page.frames:
        try:
            if frame.locator('input[type="password"]:visible').count():
                return True
        except Exception:
            continue
    return False


_CONTINUE_RE = re.compile(r"^\s*continue\s*$", re.I)


def _find_next(page, resume_step: bool = False):
    """A visible, enabled button that only advances a multi-step form. Never a submit button.
    A bare "Continue" counts only on a resume-first step (the page's one field is the file box)."""
    for frame in page.frames:
        try:
            cands = frame.locator('button, input[type="button"], input[type="submit"], [role="button"]')
            for i in range(min(cands.count(), 80)):
                c = cands.nth(i)
                if not c.is_visible() or not c.is_enabled():
                    continue
                text = (c.inner_text() or c.get_attribute("value") or c.get_attribute("aria-label") or "").strip()
                if text and (_NEXT_RE.match(text) or (resume_step and _CONTINUE_RE.match(text))) and not _SUBMIT_RE.search(text):
                    return c
        except PlaywrightError:
            continue
    return None


def _click_next(page, resume_step: bool = False) -> bool:
    """Find the Next button afresh and click it. The page shifts while you edit it, so a button found
    earlier can be gone by now: look again, and report failure instead of raising."""
    try:
        page.keyboard.press("Escape")  # an open dropdown menu can swallow the click
    except PlaywrightError:
        pass
    for _ in range(3):
        btn = _find_next(page, resume_step)
        if btn is None:
            return False
        try:
            btn.click(timeout=5000)
            return True
        except PlaywrightError:
            page.wait_for_timeout(500)
    return False


def _block_reason(page, status: int = 200) -> str:
    """Why the page is a block page (CloudFront 'request could not be satisfied', Access Denied, HTTP 403/429,
    an invisible bot wall), or "" when it is not. Never worked around."""
    try:
        if _login_wall(page):
            return ""
        kind, why = page_verdict(status, page.title(), _safe_text(page), page.url)
        if kind == "blocked":
            return why
        if html_bot_wall(page):
            return "bot_wall"
    except PlaywrightError:
        pass
    return ""


def _handoff_cleared(page, why: str, acc: Summary) -> bool:
    """Has the human step been done? Reuses the loop's own detectors; a page mid-navigation counts as not yet."""
    try:
        if why == "captcha":
            text = page.title() + " " + _safe_text(page)[:1500]
            return not (_BOT_WALL.search(text) or html_bot_wall(page) or any(_has_captcha(f) for f in page.frames))
        if why in ("login", "consent", "sign_in_needed", "sign_in_failed", "create_account_confirm", "consent_boxes"):
            text = page.title() + " " + _safe_text(page)[:1500]
            return not (_login_wall(page) or _OTP_PROMPT.search(text) or _BOT_WALL.search(text) or html_bot_wall(page))
        if why in ("verify", "email_code"):  # the page moved on by itself: signed in, or the application form is showing
            text = page.title() + " " + _safe_text(page)[:1500]
            return _locate_form(page) is not None or not (_login_wall(page) or _VERIFY_RE.search(text))
        if why == "needs_input":
            found = _locate_form(page)
            return found is not None and not _required_empty(found[0], found[1], set(acc.uploaded)) \
                and not any(_has_captcha(f) for f in page.frames)
    except PlaywrightError:
        pass
    return False


def _wall_kind(page) -> str:
    """sign-in, create-account or bot wall, for the needs_login note."""
    try:
        text = page.title() + " " + _safe_text(page)[:1500]
        if _BOT_WALL.search(text) or html_bot_wall(page):
            return "bot wall"
        pw = sum(f.locator('input[type="password"]:visible').count() for f in page.frames)
        if pw > 1 or re.search(r"create (an )?account|sign up|register|confirm password", text, re.I):
            return "create-account"
    except PlaywrightError:
        pass
    return "sign-in"


def _login_note(page, host: str, apply_clicked: bool, unattended: bool) -> str:
    head = (f"needs a saved login for {host}: sign in during ./run review" if unattended
            else "Sign in or create the account in the browser window (and enter any verification code)")
    return (f"{head}. Reached: {_describe(page)[:160]}; apply clicked: {'yes' if apply_clicked else 'no'}; "
            f"wall: {_wall_kind(page)}")


def _describe(page) -> str:
    """A one-line description of what the page shows, for the messages that ask you to step in."""
    try:
        buttons = []
        for frame in page.frames:
            for b in frame.locator("button:visible, [role=button]:visible").all()[:30]:
                t = (b.inner_text(timeout=500) or "").strip().replace("\n", " ")
                if t and t not in buttons:
                    buttons.append(t[:25])
        frames = _frame_report(page)
        return (f"{page.title()[:40]!r}, {page.url[-50:]}, buttons: {', '.join(buttons[:8])}"
                + (f", frames: {frames}" if frames else ""))
    except PlaywrightError:
        return "unreadable"


def _locate_form(page):
    """The form on the current page, if any (same rules the main loop uses)."""
    if _login_wall(page):
        return None
    found = _best_frame(page)
    if found is None and _find_next(page) is not None:
        found = _best_frame(page, min_fields=1)
    if found is None:  # a resume-first step: one file box and a Continue button
        one = _best_frame(page, min_fields=1)
        if one is not None and all(f.kind == "file" for f in one[1].fields) and _find_next(page, True) is not None:
            found = one
    return found


def _await_form(page, seconds: int = 15):
    """Single-page apps render a moment after the URL changes. Look for a few seconds before giving up."""
    for tick in range(seconds * 2):
        try:
            found = _locate_form(page)
        except PlaywrightError:
            found = None
        if found is not None:
            return found
        if tick % 4 == 1:  # a consent banner can appear late; a lazy iframe needs to be scrolled to
            _dismiss_consent(page, accept_fallback=tick >= 5)  # accept only once the form stayed missing
            _nudge_iframes(page)
        page.wait_for_timeout(500)
    return None


def _wait_step_change(page, sig: tuple, seconds: int = 12) -> None:
    """After Next, wait for a different page or the site's error list. Judging too early looks like 'did not advance'."""
    for _ in range(seconds * 2):
        page.wait_for_timeout(500)
        if _page_errors(page):
            return
        try:
            now = _best_frame(page, min_fields=1)
        except PlaywrightError:
            continue
        if now is None or _signature(now[1]) != sig:
            return


def _page_errors(page) -> list[str]:
    """The site's own validation messages ("Error - Upload a file ... is required"), for the pause prompts."""
    try:
        body = _page_text(page)
    except PlaywrightError:
        return []
    out: list[str] = []
    for line in body.splitlines():
        line = line.strip()
        if re.match(r"^Error\s*[-:\u2013]", line) and line not in out:
            out.append(line[:140])
    return out[:6]


def _frame_with_submit(page):
    for frame in page.frames:
        try:
            if _find_submit(frame) is not None:
                return frame
        except Exception:
            continue
    return None


def _signature(snapshot: FormSnapshot) -> tuple:
    return tuple((f.kind, f.label) for f in snapshot.fields)


_EMPTYISH = re.compile(r"^(|select( one)?\.*|choose.*|please select.*|[mdy]{2,4}([/\-.][mdy]{2,4})*|0 items? selected)$", re.I)


def _without_filled(frame, snapshot: FormSnapshot, plan: FillPlan, acc: Summary) -> FillPlan:
    """A copy of ``plan`` minus the fields that already hold a value (a saved draft, or something you typed).

    Re-filling them is slow and would overwrite your own edits. The full ``plan`` is kept for learning."""
    try:
        current = combobox.read_values(frame, snapshot)
    except Exception:
        return plan
    keep, skipped = [], 0
    for f in plan.fills:
        have = " ".join((current.get(f.selector) or "").split())
        if have and not _EMPTYISH.match(have) and f.kind != "file":
            skipped += 1
        else:
            keep.append(f)
    if skipped:
        acc.notes.append(f"kept {skipped} value(s) already on this page")
    return dataclasses.replace(plan, fills=keep)


def _has_captcha(frame) -> bool:
    try:
        return frame.locator(_CAPTCHA_SELECTOR).count() > 0
    except Exception:
        return False


_COVER_MANUAL_JS = r"""
(function () {
  var out = null;
  var btns = Array.prototype.slice.call(document.querySelectorAll('button, [role="button"]'))
    .filter(function (b) { return /^\s*enter manually\s*$/i.test(b.innerText || ""); });
  btns.forEach(function (b) {
    var box = b.parentElement;
    for (var i = 0; i < 6 && box; i++, box = box.parentElement) {
      var n = Array.prototype.filter.call(box.querySelectorAll('button, [role="button"]'),
        function (x) { return /^\s*enter manually\s*$/i.test(x.innerText || ""); }).length;
      if (n > 1) { box = null; break; }
      if (/cover\s*(letter|note)/i.test(String(box.innerText || "").slice(0, 200))) { break; }
    }
    if (box && /cover\s*(letter|note)/i.test(String(box.innerText || "").slice(0, 200)) && !out) {
      b.setAttribute("data-ja-cover-btn", "1"); box.setAttribute("data-ja-cover-box", "1"); out = true;
    }
  });
  return !!out;
})()
"""


def _paste_cover_note(frame, cover_note: str, acc: Summary) -> bool:
    """Greenhouse's Cover Letter field offers Attach / Dropbox / Google Drive / Enter manually: choose the last
    and paste the note into the textarea it opens. Returns True when the note went in."""
    if not cover_note.strip():
        return False
    try:
        if not frame.evaluate(_COVER_MANUAL_JS):
            return False
        box = frame.locator('[data-ja-cover-box="1"]').first
        area = box.locator("textarea").first
        if not area.count() or not area.is_visible():
            frame.locator('[data-ja-cover-btn="1"]').first.click(timeout=5000)
            area = box.locator("textarea").first
            area.wait_for(state="visible", timeout=5000)
        if not (area.input_value() or "").strip():
            area.fill(cover_note.strip(), timeout=5000)
        acc.notes.append("cover note pasted via Enter manually")
        return True
    except Exception as e:  # noqa: BLE001
        acc.notes.append(f"could not paste the cover note: {str(e).splitlines()[0][:100] if str(e) else type(e).__name__}")
        return False


_AUTOFILL_JS = r"""
(function () {
  var PRESENT = /autofill (from|with|using)( your| my)? (resume|cv)|parse (your )?(resume|cv) to (fill|autofill)/i;
  var BUSY = /autofilling|(analy[sz]ing|parsing|processing|reading|scanning) (your |the )?(resume|cv)/i;
  var DONE = /autofill (completed|complete|successful|done|finished)|successfully (parsed|autofilled)|resume (parsed|analy[sz]ed)|we('| ha)ve autofilled/i;
  function vis(e) {
    for (var n = e; n && n.nodeType === 1; n = n.parentElement) {
      var cs = getComputedStyle(n);
      if (cs.display === "none" || cs.visibility === "hidden" || parseFloat(cs.opacity) === 0) { return false; }
    }
    var r = e.getBoundingClientRect();
    return r.width > 0 && r.height > 0;
  }
  var st = { present: false, busy: false, done: false };
  Array.prototype.forEach.call(document.querySelectorAll("body *"), function (e) {
    if (e.children.length || /^(SCRIPT|STYLE|NOSCRIPT|OPTION)$/.test(e.tagName)) { return; }
    var t = (e.textContent || "").replace(/\s+/g, " ");
    if (!t || t.length > 200) { return; }
    var p = PRESENT.test(t), b = BUSY.test(t), d = DONE.test(t);
    if (!(p || b || d) || !vis(e)) { return; }
    st.present = st.present || p; st.busy = st.busy || b; st.done = st.done || d;
  });
  return st;
})()
"""
AUTOFILL_WAIT_SECONDS = 25


def _autofill_state(frame) -> dict:
    try:
        st = frame.evaluate(_AUTOFILL_JS)
        return st if isinstance(st, dict) else {}
    except Exception:  # noqa: BLE001
        return {}


def _wait_autofill(frame, seconds: float = AUTOFILL_WAIT_SECONDS) -> str:
    """After the resume went in, wait (bounded) for the site's resume parsing to finish: ``completed`` (its
    marker showed), ``finished`` (the busy text went away), ``none`` (nothing started) or ``timeout``."""
    page = frame.page
    saw_busy, quiet = False, 0
    for tick in range(int(seconds * 2)):
        st = _autofill_state(frame)
        if st.get("done"):
            page.wait_for_timeout(800)  # the site writes its values a beat after the marker
            return "completed"
        if st.get("busy"):
            saw_busy, quiet = True, 0
        elif saw_busy:
            quiet += 1
            if quiet >= 3:
                return "finished"
        elif tick >= 8:
            return "none"
        page.wait_for_timeout(500)
    return "timeout"


_TEXTISH = ("text", "email", "tel", "url", "number", "date", "textarea")
_REFILL_KINDS = _TEXTISH + ("select", "radio")


def _not_fillable(frame, selector: str) -> bool:
    """The element exists but is not an <input>/<textarea> (a custom dropdown the extractor took for text)."""
    try:
        return bool(frame.locator(selector).first.evaluate(
            "e => !/^(INPUT|TEXTAREA)$/.test(e.tagName)", timeout=1500))
    except Exception:  # noqa: BLE001
        return False


def _refill_empty(page, frame, snapshot: FormSnapshot, plan: FillPlan, empty: list[str], ok: set[str],
                  acc: Summary) -> list[str]:
    """Required fields that came out empty after everything (a resume parser or a re-render cleared them):
    put the plan's value back once and look again."""
    want = set(empty)
    again = [f for f in plan.fills if f.label in want and f.kind in _REFILL_KINDS and f.value]
    if not again:
        return empty
    try:
        frame.evaluate(fill_script(dataclasses.replace(plan, fills=again), alert=False))
    except Exception:  # noqa: BLE001
        return empty
    _settle(page, 1000)
    now = _required_empty(frame, snapshot, ok)
    acc.notes.append(f"re-filled {len(again)} required field(s) the page had cleared")
    return now


def _fill_step(page, frame, snapshot, make_plan, resume_pdf: str, acc: Summary, cover_note: str = "",
               profile_city: str = "", profile_location: str = "", cover_path: str = "") -> FillPlan:
    """Fill one page of the form and fold what happened into ``acc``."""
    uploaded: list[str] = []
    upload_problems: list[str] = []
    ok_sel: set[str] = set()
    _wait_ok = True
    resume_first = bool(resume_pdf) and any(f.kind == "file" for f in snapshot.fields) and bool(
        _autofill_state(frame).get("present"))
    if resume_first:
        # "Autofill from resume": the site fills and CLEARS fields once the file is parsed. Upload first, let it
        # finish, and only then type our answers.
        uploaded = _upload(frame, snapshot, resume_pdf, upload_problems, ok_sel)
        acc.notes += upload_problems
        if uploaded:
            if not _wait_uploaded(page, resume_pdf):
                _wait_ok = False
                acc.notes.append("the resume upload did not finish; check it before continuing")
            outcome = _wait_autofill(frame)
            if outcome == "timeout":
                acc.notes.append(f"the site's resume autofill had not finished after {AUTOFILL_WAIT_SECONDS}s; continued")
    combobox.populate_options(frame, snapshot)  # custom dropdowns: read their real options
    plan = make_plan(snapshot)
    todo = _without_filled(frame, snapshot, plan, acc)  # resumed drafts: leave what is already there alone
    todo = dataclasses.replace(todo, fills=list(todo.fills))
    rows = frame.evaluate(fill_script(todo, alert=False))
    missing = {r.get("field") for r in rows if isinstance(r, dict) and r.get("status") == "NOT FOUND"} if isinstance(rows, list) else set()
    if missing:  # a "text" field that is really a custom dropdown: fill() cannot type into it, so click and pick
        for i, f in enumerate(todo.fills):
            if f.kind in _TEXTISH and f.label in missing and _not_fillable(frame, f.selector):
                todo.fills[i] = dataclasses.replace(f, kind="combobox")
    _settle(page, 2000)
    _, combo_failed = combobox.fill_comboboxes(frame, todo, profile_city, profile_location)
    if combo_failed:
        acc.notes.append("dropdowns left for you: " + "; ".join(combo_failed))
    if not resume_first:
        uploaded = _upload(frame, snapshot, resume_pdf, upload_problems, ok_sel)
        acc.notes += upload_problems
        if uploaded and not _wait_uploaded(page, resume_pdf):
            _wait_ok = False
            acc.notes.append("the resume upload did not finish; check it before continuing")
    cover_done = _paste_cover_note(frame, cover_note, acc)
    uploaded += _upload_cover(frame, snapshot, cover_path, ok_sel)
    acc.uploaded += uploaded
    acc.filled += len(todo.fills)
    # the plan must say what really happened: uploaded files and the pasted cover note are done, not manual
    is_done = lambda m: m.kind == "file" and (m.label in uploaded or (cover_done and _COVER_LABEL.search(m.label)))  # noqa: E731
    done_items = [dataclasses.replace(m, source="profile", needs_review=False,
                                      note="uploaded" if m.label in uploaded else "cover note pasted")
                  for m in plan.manual if is_done(m)]
    if done_items:
        plan = dataclasses.replace(plan, fills=plan.fills + done_items,
                                   manual=[m for m in plan.manual if not is_done(m)])
    log.info("step filled: %s | left manual: %s | uploaded: %s | dropdowns failed: %s",
             [f.label[:40] for f in plan.fills], [m.label[:40] for m in plan.manual], uploaded,
             [c[:120] for c in (combo_failed or [])])  # labels only, never values
    acc.needs_review += [f.label for f in plan.fills if f.needs_review]
    acc.manual += [f"{m.label}: {m.note}" for m in plan.manual]
    acc.required_empty = _required_empty(frame, snapshot, ok_sel)  # the current page only
    if acc.required_empty:
        acc.required_empty = _refill_empty(page, frame, snapshot, plan, acc.required_empty, ok_sel, acc)
    if cover_done:
        acc.required_empty = [r for r in acc.required_empty if not _COVER_LABEL.search(r)]
    if upload_problems or (uploaded and not _wait_ok):
        acc.required_empty.append("the resume upload (attach it yourself)")
    acc.captcha = acc.captcha or any(_has_captcha(f) for f in page.frames)
    return plan


# ---------------------------------------------------------------- saved logins (D44 / D45)
# Only for hosts the owner consented to (./run account-consent). Values are typed into the page and never
# logged or put in a note. CAPTCHA, OTP, email links and consent boxes are always the owner's own action.


@dataclass
class LoginConfig:
    """What the login flow may use. ``vault`` is a job_applier.apply.vault.Vault; ``email`` is the profile email."""

    vault: object
    email: str
    name: str = ""
    phone: str = ""
    auto_create: bool = False  # D44 reversed: create the account, tick required terms, press Create (needs allowed)
    allowed: bool = True
    keychain_signin: bool = True  # A112: false = no Keychain sign-in, no saved sessions, plain hand-off only
    max_new_per_day: int = 10


@dataclass
class _LoginOutcome:
    ok: bool = False
    reason: str = "login"  # needs_human reason when ok is False
    note: str = ""
    kind: str = ""  # the needs-you kind (sign_in_needed, sign_in_failed, create_account_confirm, consent_boxes, email_code, captcha)


_SIGNIN_LABEL = re.compile(r"^\s*(sign[\s-]?in|log[\s-]?in|login)\s*$", re.I)
_CREATE_LABEL = re.compile(r"^\s*(create( an)? account|sign[\s-]?up|register)\s*$", re.I)
_BAD_CREDS = re.compile(
    r"invalid (user ?name|e-?mail|password|credentials|login)|incorrect (user ?name|e-?mail|password)|wrong password|"
    r"(e-?mail|user ?name)( address)? (or|and) password (is|are|was)? ?(incorrect|invalid|not (correct|valid|recognized))|"
    r"(did not|didn'?t|does not|doesn'?t) match|authentication failed|(unable|not able) to (sign|log) ?in|"
    r"login failed|sign[- ]?in failed|account (not found|does not exist)", re.I)
_OTP_PROMPT = re.compile(
    r"verification code|one[- ]time (code|password|passcode)|security code|two[- ]factor|2[- ]?step|"
    r"authenticator app|enter the (6|six)[- ]digit|we (have )?(sent|emailed) (you )?(a|an|the)? ?(code|link|email)|"
    r"verify your (e-?mail|identity|account)|check your (e-?mail|inbox)|confirm your e-?mail", re.I)
_CAPTCHA_TEXT = re.compile(r"verify (that )?you are (a )?human|i'?m not a robot|are you a robot|security check|captcha", re.I)
_USER_SEL = ('input[autocomplete="username"], input[autocomplete="email"], [data-automation-id="email"], '
             '[data-automation-id="userName"], input[type="email"], input[name*="email" i], '
             'input[id*="email" i], input[name*="user" i], input[id*="user" i], input[name*="login" i]')
_VERIFY_PW_SEL = ('[data-automation-id="verifyPassword"], input[autocomplete="new-password"] ~ input[type="password"], '
                  'input[name*="confirm" i], input[name*="verify" i], input[id*="confirm" i], input[id*="verify" i], '
                  'input[name*="repeat" i], input[name*="retype" i]')
LOGIN_WAIT_SECONDS = 15
KIND_REASONS = frozenset({"sign_in_needed", "sign_in_failed", "create_account_confirm", "consent_boxes", "email_code", "captcha"})
MAX_LOGIN_RESUMES = 3  # owner-driven re-attempts per host in one job (a rejected login is never retried on its own)


def _host_of(url: str) -> str:
    """Exact lowercase host valid for the vault, or "" (file://, IPs, junk)."""
    from urllib.parse import urlsplit
    try:
        from .vault import normalize_domain
        return normalize_domain(urlsplit(url).hostname or "")
    except Exception:  # noqa: BLE001 - DomainError, ValueError
        return ""


def _password_inputs(page) -> list:
    out = []
    for frame in page.frames:
        try:
            loc = frame.locator('input[type="password"]:visible')
            out += [loc.nth(i) for i in range(loc.count())]
        except PlaywrightError:
            continue
    return out


def _vis_first(root, selector: str):
    try:
        loc = root.locator(selector)
        for i in range(min(loc.count(), 12)):
            item = loc.nth(i)
            if item.is_visible() and item.is_enabled():
                t = (item.get_attribute("type") or "text").lower()
                if t in ("text", "email", "tel", ""):
                    return item
    except PlaywrightError:
        pass
    return None


def _fill_quiet(loc, value: str) -> bool:
    """Type a value. The failure text is dropped on purpose: Playwright's call log can echo the value."""
    try:
        loc.fill(value, timeout=5000)
        return True
    except Exception:  # noqa: BLE001
        return False


def _wall_frame(page):
    for frame in page.frames:
        try:
            if frame.locator('input[type="password"]:visible').count():
                return frame
        except PlaywrightError:
            continue
    return None


def _signin_button(frame, pw):
    """A visible control labelled only Sign In / Log In. Never an application Submit, never Create Account."""
    found = []
    for sel in ('button, input[type="submit"], input[type="button"], [role="button"], a[role="button"]',):
        loc = frame.locator(sel)
        for i in range(min(loc.count(), 60)):
            item = loc.nth(i)
            try:
                if not item.is_visible() or not item.is_enabled():
                    continue
                label = _control_label(item)
                if _SIGNIN_LABEL.match(label) and not _SUBMIT_REJECT.search(label):
                    found.append(item)
            except PlaywrightError:
                continue
    if len(found) > 1:
        # Workday overlays a click-filter div on the real button; prefer the one inside the password's form
        near = [c for c in found if _in_filled_form(c)]
        found = near or found
    return found[0] if found else None


def _post_login_state(page) -> _LoginOutcome | None:
    """What the page says after Sign In, or None while it is still undecided."""
    try:
        text = _safe_text(page)[:4000]
        if any(_has_captcha(f) for f in page.frames) or _CAPTCHA_TEXT.search(text) or html_bot_wall(page):
            return _LoginOutcome(False, "captcha", "bot check or CAPTCHA after sign-in: solve it yourself in the browser, then rerun",
                                 "captcha")
        if _OTP_PROMPT.search(text):
            return _LoginOutcome(False, "login", "the site asks for a verification code or email link after sign-in: that is yours to enter",
                                 "email_code")
        if _BAD_CREDS.search(text):
            return _LoginOutcome(False, "login", "REJECTED")
        if not _password_inputs(page):
            return _LoginOutcome(True)
    except PlaywrightError:
        pass
    return None


def _scope_state(state: dict, host: str) -> dict:
    """Keep only this exact host's cookies and localStorage (a browser context holds every site's)."""
    def mine(domain: str) -> bool:
        d = str(domain).lstrip(".").lower()
        return bool(d) and (host == d or host.endswith("." + d)) and d.count(".") >= 1
    return {
        "cookies": [c for c in state.get("cookies", []) if mine(c.get("domain", ""))],
        "origins": [o for o in state.get("origins", []) if _host_of(o.get("origin", "")) == host],
    }


def _load_saved_session(ctx, vault, host: str) -> bool:
    """Put the stored cookies and localStorage for exactly this host into the browser context."""
    try:
        state = vault.load_session(host)
    except Exception:  # noqa: BLE001
        return False
    if not state:
        return False
    try:
        state = _scope_state(state, host)
        cookies = state["cookies"]
        if cookies:
            ctx.add_cookies(cookies)
        for origin in state.get("origins", []):
            if (_host_of(origin.get("origin", "")) != host):
                continue
            items = {i["name"]: i["value"] for i in origin.get("localStorage", []) if "name" in i}
            if items:
                ctx.add_init_script(
                    "if (location.origin === %s) { var d = %s; for (var k in d) { try { localStorage.setItem(k, d[k]); } catch (e) {} } }"
                    % (json.dumps(origin["origin"]), json.dumps(items)))
        return True
    except Exception:  # noqa: BLE001
        return False


def _sign_in(ctx, page, login: LoginConfig, host: str, cred) -> _LoginOutcome:
    root, pw = _login_scope(page)
    if root is None:
        return _LoginOutcome(False, "login", f"sign-in form for {host} not recognised (expected one password box); sign in yourself")
    user = _vis_first(root, _USER_SEL)
    if user is None or not _fill_quiet(user, cred.email) or not _fill_quiet(pw, cred.password):
        return _LoginOutcome(False, "login", f"could not fill the sign-in form for {host}; sign in yourself")
    btn = _signin_button(root, pw)
    if btn is None:
        return _LoginOutcome(False, "login", f"no Sign In button found on {host}; click it yourself")
    try:
        btn.click(timeout=5000)
    except Exception:  # noqa: BLE001
        return _LoginOutcome(False, "login", f"could not click Sign In on {host}; click it yourself")
    for _ in range(LOGIN_WAIT_SECONDS * 2):
        page.wait_for_timeout(500)
        state = _post_login_state(page)
        if state is not None:
            if state.note == "REJECTED":
                login.vault.mark_rejected(host)
                tail = "a new account is created on the next visit" if login.auto_create else f"re-run ./run account-consent {host} to start over"
                return _LoginOutcome(False, "login", f"{host} rejected the saved login; the saved session and login were deleted ({tail})",
                                     "sign_in_failed")
            if state.ok:
                if getattr(cred, "pending", False):
                    try:
                        login.vault.confirm_account(host)
                    except Exception:  # noqa: BLE001
                        pass
                try:
                    login.vault.save_session(host, _scope_state(ctx.storage_state(), host))
                except Exception:  # noqa: BLE001
                    pass
            return state
    return _LoginOutcome(False, "login", f"signed in on {host} but the page did not move on within {LOGIN_WAIT_SECONDS}s; check it yourself")


def _click_create_link(page) -> bool:
    """On a sign-in view, follow the 'Create Account' link to the separate create form (navigation only)."""
    for frame in page.frames:
        try:
            if frame.locator('input[type="password"]:visible').count() != 1:
                continue
            loc = frame.locator('a, button, [role="button"], [data-automation-id="createAccountLink"]')
            for i in range(min(loc.count(), 60)):
                item = loc.nth(i)
                if item.is_visible() and _CREATE_LABEL.match(_control_label(item)) and item.evaluate("e => !e.closest('form') || e.tagName === 'A' || e.hasAttribute('data-automation-id')"):
                    item.click(timeout=5000)
                    page.wait_for_timeout(1000)
                    return True
        except PlaywrightError:
            continue
    return False


def _fill_account_form(page, login: LoginConfig, host: str) -> _LoginOutcome:
    """Fill email, password, confirm password (and names). Never ticks a box, never presses Create."""
    vault = login.vault
    cred = vault.get_credential(host)
    if cred is not None and not cred.pending:
        return _LoginOutcome(False, "login", f"{host} shows a create-account form but a confirmed login is already saved; sign in or reset it yourself")
    password = cred.password if cred is not None and cred.email == login.email else None
    if password is None:
        if vault.created_today() >= max(0, int(login.max_new_per_day)):
            return _LoginOutcome(False, "login", f"daily limit of {login.max_new_per_day} new accounts reached "
                                 f"([accounts] max_new_per_day); create the account on {host} yourself or wait")
        password = vault.create_pending_credential(host, login.email)  # saved to the Keychain FIRST (D44)
        vault.record_creation(host)  # one attempt against the daily cap
    frame = _wall_frame(page)
    pws = _password_inputs(page)
    if frame is None or len(pws) < 2:
        return _LoginOutcome(False, "login", f"create-account form for {host} not recognised; create the account yourself, then run ./run account-confirm {host}")
    ok = True
    user = _vis_first(frame, _USER_SEL)
    ok &= user is not None and _fill_quiet(user, login.email)
    ok &= _fill_quiet(pws[0], password) and _fill_quiet(pws[1], password)
    first, _, last = (login.name or "").strip().partition(" ")
    last = last.strip().split(" ")[-1] if last.strip() else ""
    for sel, val in (('input[autocomplete="given-name"], input[name*="first" i], input[id*="first" i], [data-automation-id="firstName"]', first),
                     ('input[autocomplete="family-name"], input[name*="last" i], input[id*="last" i], [data-automation-id="lastName"]', last)):
        box = _vis_first(frame, sel)
        if box is not None and val:
            _fill_quiet(box, val)
    if not ok:
        return _LoginOutcome(False, "login", f"could not fill the account form for {host}; the generated password is saved in the Keychain (service job-applier:{host}); finish by hand")
    if any(_has_captcha(f) for f in page.frames):  # never solved: the owner clears it
        return _LoginOutcome(False, "captcha", f"account form filled for {host}; a CAPTCHA is showing: complete it yourself", "captcha")
    return _LoginOutcome(False, "login", f"account form filled for {host}: tick the consent boxes and press Create yourself, then run ./run account-confirm {host}",
                         "consent_boxes")


# ------------------------------------------------------- automatic account creation (D44 reversed, 2026-12-17)
# Order of events: generate a password that fits the form's visible rules, SAVE IT TO THE KEYCHAIN, then fill,
# tick required terms only, press Create and read the outcome. The password is typed into the page only; it is
# never logged, never in a note, never in a screenshot of ours. CAPTCHAs are handed over, never solved.

_NEVER_TICK = re.compile(
    r"market|newsletter|promotion|promo\b|special offers?|receive[^.]{0,40}(e-?mails?|messages?|updates?|offers?|communications?|texts?)|"
    r"(e-?mails?|updates?|news|offers?)[^.]{0,30}(from us|about (other|new|our|similar))|stay (in touch|informed|connected|up to date)|keep me (posted|informed|updated|in the loop)|"
    r"share (my|your|the)?\s*(personal )?(data|information|details|profile|resume|cv)|(partners?|third[- ]parties|third parties|affiliates?|vendors?)\b|"
    r"talent (community|network|pool)|join (our|the) (talent|community)|\bsms\b|text (messages?|alerts?)|whatsapp|"
    r"job alerts?|opt[- ]?in|subscribe", re.I)
_TERMS_LABEL = re.compile(
    r"terms (of (use|service)|(and|&) conditions?|(and|&) privacy)|terms\b|privacy (policy|notice|statement)|"
    r"\bi (agree|accept|have read|acknowledge|understand)\b|\bagree to\b|user agreement|candidate (agreement|privacy)", re.I)
_CREATE_STRONG = re.compile(r"^\s*(create( an| my| your)?( new)? account|sign[\s-]?up|register( now)?|create|join( now)?)\s*$", re.I)
_CREATE_WEAK = re.compile(r"^\s*continue( to (create|register|sign[\s-]?up)[\w ]{0,20})?\s*$", re.I)
_NOT_CREATE = re.compile(r"\b(sign[\s-]?in|log[\s-]?in|with|using|via|google|linkedin|apple|facebook|indeed|microsoft)\b", re.I)
_VERIFY_RE = re.compile(
    r"verify your (e-?mail|account)|confirm your e-?mail|confirmation (link|e-?mail|code)|check your (e-?mail|inbox)|"
    r"(sent|emailed)( you)? (a |an |the )?(verification|confirmation|code|link|e-?mail)|one[- ]time (code|password|passcode)|"
    r"verification code|activate your account|activation (link|e-?mail)", re.I)
_EXISTS_RE = re.compile(
    r"already (exists|registered|in use|taken|been (registered|used))|an account with (this|that|the same) e-?mail|"
    r"e-?mail (address )?(is )?already|user already exists|account already exists", re.I)
_CREATED_RE = re.compile(r"(account|registration) (was |has been |is )?(successfully )?(created|successful|complete)|"
                         r"created (your |the )?account|thank you for (registering|signing up)", re.I)
_ERROR_JS = """() => {
  const sel = '[role=alert], [aria-live=assertive], .error, .errors, .error-message, .invalid-feedback, .field-error, '
    + '[class*=error i], [id*=error i], [data-automation-id*=error i], [class*=invalid i]';
  const out = [];
  for (const e of document.querySelectorAll(sel)) {
    if (!(e.getClientRects().length)) continue;
    const t = (e.innerText || '').trim();
    if (t && t.length < 300 && !out.includes(t)) out.push(t);
  }
  return out.slice(0, 8);
}"""
_FIELDS_JS = """() => Array.from(document.querySelectorAll('input')).map((e, i) => {
  const lab = (e.labels && e.labels[0] ? e.labels[0].innerText : '') || e.getAttribute('aria-label') || '';
  return {i: i, type: (e.type || 'text').toLowerCase(), name: e.name || '', id: e.id || '', auto: e.autocomplete || '',
          label: (lab + ' ' + (e.placeholder || '')).trim(), value: e.value || '',
          visible: !!(e.getClientRects().length) && !e.disabled && !e.readOnly,
          auto_id: e.getAttribute('data-automation-id') || ''};
})"""
_CHECKS_JS = """() => Array.from(document.querySelectorAll('input[type=checkbox], [role=checkbox]')).map((e, i) => {
  let lab = (e.labels && e.labels[0] ? e.labels[0].innerText : '');
  if (!lab) { const l = e.closest('label'); lab = l ? l.innerText : ''; }
  if (!lab) lab = e.getAttribute('aria-label') || '';
  if (!lab && e.getAttribute('aria-labelledby')) {
    lab = e.getAttribute('aria-labelledby').split(' ').map(x => (document.getElementById(x) || {}).innerText || '').join(' ');
  }
  if (!lab && e.parentElement) lab = e.parentElement.innerText || '';
  lab = lab.replace(/\\s+/g, ' ').trim().slice(0, 400);
  const req = !!(e.required || e.getAttribute('aria-required') === 'true' || e.getAttribute('data-required') === 'true' || /\\*/.test(lab));
  const lbl = e.closest('label');
  const vis = !!(e.getClientRects().length) || !!(lbl && lbl.getClientRects().length) || e.getAttribute('role') === 'checkbox';
  const checked = e.checked === true || e.getAttribute('aria-checked') === 'true';
  return {i: i, label: lab, required: req, visible: vis, checked: checked};
})"""
_HINT_JS = """() => {
  const pw = document.querySelector('input[type=password]');
  if (!pw) return null;
  let desc = '';
  (pw.getAttribute('aria-describedby') || '').split(' ').forEach(id => { const d = document.getElementById(id); if (d) desc += ' ' + d.innerText; });
  const form = pw.closest('form') || pw.parentElement;
  return {pattern: pw.getAttribute('pattern') || '', minlength: pw.minLength > 0 ? pw.minLength : 0,
          maxlength: pw.maxLength > 0 && pw.maxLength < 1000 ? pw.maxLength : 0,
          text: ((pw.title || '') + ' ' + (pw.placeholder || '') + ' ' + desc + ' ' + (form ? form.innerText : '')).slice(0, 3000)};
}"""


def _scrub(text: str, *secrets: str) -> str:
    """Page text made safe for a note: no password, no email address, no URL."""
    out = text or ""
    for sec in secrets:
        if sec:
            out = out.replace(sec, "***")
    out = re.sub(r"\S+@\S+", "<email>", out)
    out = re.sub(r"https?://\S+", "<url>", out)
    return re.sub(r"\s+", " ", out).strip()[:140]


def _consent_decision(label: str, required: bool) -> bool:
    """Tick only a required box or a clear terms / privacy / 'I agree' box, and never marketing, data sharing,
    talent community or SMS boxes (the never-list wins even over 'required')."""
    text = (label or "").strip()
    if _NEVER_TICK.search(text):
        return False
    return bool(required or _TERMS_LABEL.search(text))


def _unclassified_boxes(frame) -> int:
    """Visible unticked boxes that are neither required, nor clearly terms/privacy, nor on the never-tick list:
    the tool cannot tell a legal box from a marketing one, so the owner decides (consent_boxes)."""
    try:
        boxes = frame.evaluate(_CHECKS_JS)
    except PlaywrightError:
        return 0
    consenty = re.compile(r"consent|agree|accept|acknowledg|authori[sz]e|permission|certif|\bopt\b|\bpolic|\bterms\b", re.I)
    return sum(1 for b in boxes if b.get("visible") and not b.get("checked") and not b.get("required")
               and consenty.search(b.get("label", "") or "")
               and not _NEVER_TICK.search(b.get("label", "") or "") and not _TERMS_LABEL.search(b.get("label", "") or ""))


def _tick_consents(frame) -> tuple[int, int]:
    """Tick the allowed boxes in this frame. Returns (ticked, left_unticked); labels are never logged."""
    ticked = left = 0
    try:
        boxes = frame.evaluate(_CHECKS_JS)
    except PlaywrightError:
        return 0, 0
    for b in boxes:
        if not b.get("visible"):
            continue
        if b.get("checked"):
            continue
        if not _consent_decision(b.get("label", ""), bool(b.get("required"))):
            left += 1
            continue
        loc = frame.locator('input[type=checkbox], [role=checkbox]').nth(b["i"])
        try:
            loc.check(timeout=3000)
            ticked += 1
        except Exception:  # noqa: BLE001 - a custom checkbox: a plain click on it, then on its label
            try:
                loc.click(timeout=3000, force=True)
                ticked += 1
            except Exception:  # noqa: BLE001
                left += 1
    return ticked, left


def _fill_account_fields(frame, login: LoginConfig, password: str) -> bool:
    """Name, email, phone, password and confirm-password from the profile. Returns False if a password box failed.
    Text fields that already hold something are left alone (except email, which must match)."""
    try:
        fields = frame.evaluate(_FIELDS_JS)
    except PlaywrightError:
        return False
    first, _, rest = (login.name or "").strip().partition(" ")
    last = rest.strip().split(" ")[-1] if rest.strip() else ""
    pw_seen, ok = 0, True
    for f in fields:
        if not f["visible"] or f["type"] in ("checkbox", "radio", "hidden", "submit", "button", "file", "image"):
            continue
        loc = frame.locator("input").nth(f["i"])
        desc = " ".join((f["name"], f["id"], f["auto"], f["label"], f["auto_id"])).lower()
        if f["type"] == "password":
            pw_seen += 1
            ok &= _fill_quiet(loc, password)  # first box = new password, later boxes = confirm
            continue
        if f["type"] == "email" or re.search(r"e-?mail|user ?name|login", desc):
            if login.email:
                _fill_quiet(loc, login.email)
        elif f["value"]:
            continue
        elif f["type"] == "tel" or re.search(r"phone|mobile|\btel\b", desc):
            if login.phone:
                _fill_quiet(loc, login.phone)
        elif re.search(r"first|given|fname|forename", desc):
            if first:
                _fill_quiet(loc, first)
        elif re.search(r"last|family|surname|lname", desc):
            if last:
                _fill_quiet(loc, last)
        elif re.search(r"\bname\b", desc) and not re.search(r"company|employer|school|user", desc):
            if login.name:
                _fill_quiet(loc, login.name)
    return ok and pw_seen >= 1


def _create_button(frame):
    """The Create / Sign up / Register control (or, weaker, 'Continue'), never Sign In and never an SSO button."""
    strong, weak = [], []
    loc = frame.locator('button, input[type="submit"], input[type="button"], [role="button"], a[role="button"]')
    for i in range(min(loc.count(), 60)):
        item = loc.nth(i)
        try:
            if not item.is_visible():
                continue
            label = _control_label(item)
            if not label or _NOT_CREATE.search(label) or _SUBMIT_REJECT.search(label):
                continue
            if _CREATE_STRONG.match(label):
                strong.append(item)
            elif _CREATE_WEAK.match(label):
                weak.append(item)
        except PlaywrightError:
            continue
    pool = strong or weak
    near = [c for c in pool if _in_filled_form(c)]
    return (near or pool or [None])[0]


def _press_create(page, frame) -> bool:
    for _ in range(4):  # the button can stay disabled until the form validates
        btn = _create_button(frame)
        if btn is not None:
            try:
                if btn.is_enabled():
                    btn.click(timeout=5000)
                    return True
            except Exception:  # noqa: BLE001
                pass
        page.wait_for_timeout(500)
    return False


def _read_rules(frame):
    from .vault import PasswordRules, parse_password_hints
    try:
        h = frame.evaluate(_HINT_JS)
    except PlaywrightError:
        h = None
    if not h:
        return PasswordRules()
    return parse_password_hints(h.get("text", ""), pattern=h.get("pattern", ""),
                                minlength=int(h.get("minlength") or 0), maxlength=int(h.get("maxlength") or 0))


def _outcome_matches(rx, text: str, baseline: set[str]) -> bool:
    return any(m.group(0).lower() not in baseline for m in rx.finditer(text))


def _await_create_outcome(page, baseline: dict[str, set[str]]) -> tuple[str, str]:
    """After Create: captcha | exists | verify | errors | success | success_signin | unknown, plus error text."""
    for _ in range(LOGIN_WAIT_SECONDS * 2):
        page.wait_for_timeout(500)
        try:
            text = _safe_text(page)[:4000]
            if any(_has_captcha(f) for f in page.frames) or html_bot_wall(page) or \
                    _outcome_matches(_CAPTCHA_TEXT, text, baseline["captcha"]):
                return "captcha", ""
            if _outcome_matches(_EXISTS_RE, text, baseline["exists"]):
                return "exists", ""
            if _outcome_matches(_VERIFY_RE, text, baseline["verify"]):
                return "verify", ""
            n_pw = len(_password_inputs(page))
            if n_pw >= 2:
                errs = []
                for f in page.frames:
                    try:
                        errs += f.evaluate(_ERROR_JS)
                    except PlaywrightError:
                        continue
                if errs:
                    return "errors", " | ".join(errs)[:600]
                continue
            if n_pw == 1:
                if _CREATED_RE.search(text):
                    return "success_signin", ""
                continue
            return "success", ""
        except PlaywrightError:
            continue  # a page mid-navigation is "not yet"
    return "unknown", ""


def _baseline(page) -> dict[str, set[str]]:
    try:
        text = _safe_text(page)[:4000]
    except PlaywrightError:
        text = ""
    return {k: {m.group(0).lower() for m in rx.finditer(text)}
            for k, rx in (("captcha", _CAPTCHA_TEXT), ("exists", _EXISTS_RE), ("verify", _VERIFY_RE))}


def _click_signin_link(page) -> bool:
    """On a create-account view, follow the 'Sign In' link to the sign-in view (navigation only)."""
    for frame in page.frames:
        try:
            loc = frame.locator('a, button, [role="button"], [data-automation-id="signInLink"]')
            for i in range(min(loc.count(), 60)):
                item = loc.nth(i)
                if item.is_visible() and _SIGNIN_LABEL.match(_control_label(item)) and item.evaluate(
                        "e => e.tagName === 'A' || !e.closest('form') || e.hasAttribute('data-automation-id') || e.type === 'button'"):
                    item.click(timeout=5000)
                    page.wait_for_timeout(1000)
                    return True
        except PlaywrightError:
            continue
    return False


_DIALOG_SEL = '[role="dialog"], [role="alertdialog"], [aria-modal="true"], [data-automation-id="popUpDialog"]'


def _login_scope(page):
    """(root, password box) of a sign-in form, or (None, None). A visible dialog holding exactly one password box wins:
    a Sign In pop-up laid over a create-account form (BDO's Workday) shows three password boxes on the page, but only
    the dialog's one is the sign-in. Otherwise the page must hold exactly one password box."""
    for frame in page.frames:
        try:
            dl = frame.locator(_DIALOG_SEL)
            for i in range(min(dl.count(), 10)):
                d = dl.nth(i)
                if not d.is_visible():
                    continue
                pw = d.locator('input[type="password"]:visible')
                if pw.count() == 1:
                    return d, pw.nth(0)
        except PlaywrightError:
            continue
    pws = _password_inputs(page)
    if len(pws) == 1:
        return _wall_frame(page), pws[0]
    return None, None


_DIAG_JS = """() => {
  const vis = e => { const r = e.getBoundingClientRect(); const s = getComputedStyle(e);
    return r.width > 0 && r.height > 0 && s.visibility !== 'hidden' && s.display !== 'none'; };
  const dsel = '[role=dialog],[role=alertdialog],[aria-modal=true],[data-automation-id=popUpDialog]';
  return {path: location.pathname.slice(-60),
    pw: [...document.querySelectorAll('input[type=password]')].map(e => [vis(e), e.getAttribute('data-automation-id'), !!e.closest(dsel)]),
    dlg: [...document.querySelectorAll(dsel)].map(d => [vis(d), d.getAttribute('data-automation-id')]),
    signin: [...document.querySelectorAll('a,button,[role=button]')].filter(e => /sign ?in|log ?in/i.test(e.innerText || '')).map(e => [e.tagName, e.getAttribute('data-automation-id'), vis(e)])};
}"""


def _signin_diag(page) -> str:
    """Shape of the page when no sign-in view was found: box counts, dialogs and Sign In controls. Never field values."""
    out = []
    for frame in page.frames:
        try:
            out.append(frame.evaluate(_DIAG_JS))
        except PlaywrightError:
            continue
    return str(out)[:900]


def _switch_and_sign_in(ctx, page, login: LoginConfig, host: str, cred, why: str) -> _LoginOutcome:
    found = _login_scope(page)[0] is not None  # a Sign In pop-up may already be open over the create form
    if not found and _click_signin_link(page):
        for _ in range(12):  # the pop-up or view can take a moment to appear
            if _login_scope(page)[0] is not None:
                found = True
                break
            page.wait_for_timeout(500)
    if found:
        log.info("account: %s on %s; signing in with the saved login", why, host)
        return _sign_in(ctx, page, login, host, cred)
    log.info("account: sign-in view not found on %s: %s", host, _signin_diag(page))
    return _LoginOutcome(False, "login", f"{why} on {host} but the sign-in view was not found; sign in yourself")


def _create_account(ctx, page, login: LoginConfig, host: str, wait, return_url: str) -> _LoginOutcome:
    """Create the employer account completely (D44 reversed). ``wait(message, reason)`` hands a step to the owner
    (captcha, verify) and returns when it clears; it raises NeedsHuman when the wait is over or not possible."""
    from .vault import adjust_for_error, generate_for_rules, password_error_text
    vault = login.vault
    cred = vault.get_credential(host)
    if cred is not None and not cred.pending:  # a working login is saved: use it, never create a second account
        return _switch_and_sign_in(ctx, page, login, host, cred, "a saved login exists")
    if vault.created_today() >= max(0, int(login.max_new_per_day)):
        return _LoginOutcome(False, "login", f"daily limit of {login.max_new_per_day} new accounts reached "
                             f"([accounts] max_new_per_day); create the account on {host} yourself or wait")
    frame, pws = _wall_frame(page), _password_inputs(page)
    if frame is None or len(pws) < 2:
        return _LoginOutcome(False, "login", f"create-account form for {host} not recognised; create the account yourself")
    reused = cred is not None and cred.email == login.email  # a pending password from an earlier visit
    rules = _read_rules(frame)
    password = cred.password if reused else generate_for_rules(rules)
    if not reused:
        vault.save_credential(host, login.email, password, pending=True)  # saved to the Keychain BEFORE any field is touched
    log.info("account: credential saved to the Keychain before filling the form on %s", host)
    if not _fill_account_fields(frame, login, password):
        return _LoginOutcome(False, "login", f"could not fill the account form for {host}; the password is saved in the Keychain "
                             f"(service job-applier:{host}); finish by hand")
    unsure = _unclassified_boxes(frame)
    ticked, left = _tick_consents(frame)
    log.info("account: ticked %d required terms box(es), left %d unticked on %s", ticked, left, host)
    if unsure:  # a box that is neither clearly required nor clearly marketing: never guess
        wait(f"Tick the consent boxes on {host} that you want (the tool cannot tell which are required)", "consent_boxes")
    if any(_has_captcha(f) for f in page.frames):  # a visible challenge before Create: the owner clears it, then we press
        wait(f"CAPTCHA on the account form for {host}: complete it in the browser window", "captcha")
    base = _baseline(page)
    if not _press_create(page, frame):
        return _LoginOutcome(False, "login", f"no Create Account button found on {host}; the form is filled and the password is "
                             f"saved in the Keychain; press it yourself")
    vault.record_creation(host)
    log.info("account: pressed Create on %s", host)
    retries, captcha_waits = 0, 0
    state, detail = _await_create_outcome(page, base)
    while True:
        if state == "success":
            vault.confirm_account(host)
            _save_session_quiet(ctx, vault, host)
            log.info("account: created and signed in on %s", host)
            return _LoginOutcome(True)
        if state == "success_signin":
            vault.confirm_account(host)
            c = vault.get_credential(host)
            return _sign_in(ctx, page, login, host, c) if c is not None else _LoginOutcome(False, "login", f"account created on {host}; sign in yourself")
        if state == "captcha":
            if captcha_waits >= 1:
                return _LoginOutcome(False, "captcha", f"CAPTCHA again on {host}; solve it yourself in the browser window")
            captcha_waits += 1
            wait(f"CAPTCHA after Create on {host}: solve it in the browser window", "captcha")
            state, detail = _await_create_outcome(page, base)
            continue
        if state == "verify":
            log.info("account: email verification needed on %s", host)
            wait(f"Verify email for {host}: open the message the site sent you, then resume", "verify")
            return _after_verify(ctx, page, login, host, return_url)
        if state == "exists":
            if reused and vault.get_credential(host) is not None:
                return _switch_and_sign_in(ctx, page, login, host, vault.get_credential(host), "the account already exists")
            vault.discard_pending(host)  # this run's password belongs to no account
            return _LoginOutcome(False, "login", f"existing account on {host}, password unknown: reset it yourself "
                                 "(a new account was not created)")
        if state == "errors":
            if retries >= 2:
                return _LoginOutcome(False, "login", f"{host} kept rejecting the new account ({_scrub(detail, password)}); "
                                     f"the last password is saved in the Keychain (service job-applier:{host}); finish by hand")
            new_rules = adjust_for_error(rules, detail, len(password))
            if new_rules == rules and not password_error_text(detail):
                return _LoginOutcome(False, "login", f"the account form on {host} shows errors that are not about the password "
                                     f"({_scrub(detail, password)}); fix it yourself")
            retries += 1
            rules = new_rules
            password = generate_for_rules(rules)
            vault.save_credential(host, login.email, password, pending=True)  # Keychain updated BEFORE the retry
            log.info("account: validation errors on %s; retry %d with an adjusted password", host, retries)
            frame = _wall_frame(page) or frame
            if not _fill_account_fields(frame, login, password):
                return _LoginOutcome(False, "login", f"could not refill the account form on {host}; password saved in the Keychain; finish by hand")
            _tick_consents(frame)
            base = _baseline(page)
            if not _press_create(page, frame):
                return _LoginOutcome(False, "login", f"could not press Create again on {host}; password saved in the Keychain; finish by hand")
            state, detail = _await_create_outcome(page, base)
            continue
        return _LoginOutcome(False, "login", f"could not tell whether the account was created on {host}; check the page "
                             f"(the password is saved in the Keychain, service job-applier:{host})")


def _save_session_quiet(ctx, vault, host: str) -> None:
    try:
        vault.save_session(host, _scope_state(ctx.storage_state(), host))
    except Exception:  # noqa: BLE001
        pass


def _after_verify(ctx, page, login: LoginConfig, host: str, return_url: str) -> _LoginOutcome:
    """The owner verified the email (or the page moved on): mark the account live, return to the job, sign in."""
    vault = login.vault
    try:
        vault.confirm_account(host)
    except Exception:  # noqa: BLE001
        pass
    try:
        page.goto(return_url, wait_until="domcontentloaded", timeout=30000)
        _settle(page)
    except Exception:  # noqa: BLE001
        pass
    n = len(_password_inputs(page))
    if n == 1:
        cred = vault.get_credential(host)
        if cred is not None:
            return _sign_in(ctx, page, login, host, cred)
    if n == 0:
        _save_session_quiet(ctx, vault, host)
        return _LoginOutcome(True)
    return _LoginOutcome(False, "login", f"{host} still shows the create-account form after verification; sign in yourself")


def _login_attempt(ctx, page, login: LoginConfig, host: str, wait=None, return_url: str = "") -> _LoginOutcome | None:
    """Sign in from the Keychain for this exact host, or say what the owner must do (kind): no saved login ->
    sign_in_needed; a create form for a host the owner has not allowed -> create_account_confirm. None means do
    nothing special (not allowed, unknown host), so the caller keeps the plain hand-off."""
    if not host or not login.allowed or not login.keychain_signin:
        return None
    vault = login.vault
    auto = bool(login.auto_create and wait is not None)
    try:
        n_pw = len(_password_inputs(page))  # one box = sign-in view; two or more = create-account form
        if n_pw == 0:
            return None
        allowed = auto or vault.create_account_allowed(host)
        cred = vault.get_credential(host)  # exact host only; a lookalike host never matches
        if n_pw == 1:
            if cred is not None and cred.email:
                return _sign_in(ctx, page, login, host, cred)
            if allowed and _click_create_link(page) and len(_password_inputs(page)) >= 2:
                return _create_account(ctx, page, login, host, wait, return_url or page.url) if auto else _fill_account_form(page, login, host)
            return _LoginOutcome(False, "login", f"no saved login for {host}: type it once and it signs in for you", "sign_in_needed")
        if cred is not None and not cred.pending and not auto:  # an account already exists here: sign in, never a second one
            return _switch_and_sign_in(ctx, page, login, host, cred, "a saved login exists")
        if auto:
            return _create_account(ctx, page, login, host, wait, return_url or page.url)
        if not allowed:
            return _LoginOutcome(False, "login", f"create an account on {host}?", "create_account_confirm")
        return _fill_account_form(page, login, host)
    except NeedsHuman:
        raise
    except Exception as e:  # noqa: BLE001 - VaultError text carries no secrets; anything else: type only
        return _LoginOutcome(False, "login", f"saved-login step failed for {host} ({type(e).__name__}); sign in by hand")


def run_application(
    url: str,
    profile_dir: Path,
    make_plan: Callable[[FormSnapshot], FillPlan],
    *,
    resume_pdf: str,
    screenshot_path: Path,
    approve: Callable[[Summary], str],
    hold: Callable[[], None],
    headless: bool = False,
    learn: Callable[[FormSnapshot, FillPlan, dict[str, str]], None] | None = None,
    assist: Callable[[str], None] | None = None,
    unattended: bool = False,
    cover_note: str = "",
    profile_city: str = "",
    login: LoginConfig | None = None,
    profile_location: str = "",
    handoff: Handoff | None = None,
    browser_ctx=None,
    park: Callable[[Parked], str | None] | None = None,
    escalate: Callable[[], object] | None = None,
    cover_path: str = "",
    skip_complete: bool = False,
) -> BrowserResult:
    """Drive a (possibly multi-step, possibly gated) application up to the submit decision.

    ``approve`` returns "submit", "hold" (you finish by hand) or "skip". ``assist(message)`` blocks while
    you do something only a person can (sign in, a verification code, a CAPTCHA, a required field);
    without it ``hold`` is used. Intermediate pages are advanced with Next-type buttons only; the one
    click on a submit control happens after ``approve`` returns "submit".

    ``unattended=True`` never waits for a person: where an attended run would call ``assist`` it stops with
    status ``needs_human`` (and a ``reason``), and on reaching the review page it stops with
    ``ready_to_review`` without asking or submitting. Nothing is ever submitted in this mode.

    ``handoff`` (unattended runs only): at a sign-in, CAPTCHA, consent or owner-answer step the page stays open
    and the run waits for the step to clear, a resume signal or the time limit (see ``apply.handoff``); on resume
    the normal loop carries on, on expiry or skip the job is parked as needs_human exactly as without it.

    ``browser_ctx`` (web app): a persistent context owned by the caller. The job works in a new page of it and
    the context is never closed here; pages opened for the job are closed unless a ``park`` callback keeps one.
    ``park(parked)`` (unattended runs, at the review page): returns "submit" to submit now (the caller has the
    owner's typed confirmation) or None; set ``parked.keep`` to leave the filled page open.
    """
    if any(m in str(profile_dir.resolve()) for m in _REAL_CHROME_MARKERS):
        raise ValueError("refusing to use a real browser profile; use data/browser-profile")
    profile_dir.mkdir(parents=True, exist_ok=True)
    acc = Summary(url=url)
    ask = assist or (lambda message: hold())
    if unattended:
        def ask(message: str) -> None:  # noqa: F811 - replaces the blocking prompt
            raise NeedsHuman(classify_assist(message), message)
    def _attempt(ctx_, can_escalate: bool, own_page: bool, acc_: Summary) -> BrowserResult:
        try:
            res_ = _drive(ctx_, url, make_plan, resume_pdf, screenshot_path, approve, hold, headless, learn, ask, acc_,
                          unattended, cover_note, profile_city, login, profile_location, handoff, park=park,
                          own_page=own_page, can_escalate=can_escalate, cover_path=cover_path, skip_complete=skip_complete)
            log.info("attempt ended: status=%s reason=%s", res_.status, res_.reason or "-")
            return res_
        except NeedsHuman as nh:
            acc_.notes.append(str(nh))
            log.info("attempt ended: needs_human reason=%s", nh.reason)  # the reason only, never the message's values
            return BrowserResult("needs_human", acc_, None, nh.reason)
        except _Escalate:
            log.info("attempt ended: bot wall in the hidden browser; retrying minimized")
            return BrowserResult("needs_human", acc_, None, "captcha")
        except BaseException as e:
            log.info("attempt ended: %s", type(e).__name__)
            raise

    if browser_ctx is not None:
        before = list(browser_ctx.pages)
        ctx_now = browser_ctx
        try:
            res = _attempt(ctx_now, escalate is not None, True, acc)
            if _wants_escalation(res) and escalate is not None:
                for pg in list(ctx_now.pages):  # this attempt's own page must not count as "another job's page" below
                    if pg not in before and pg not in acc.held_pages:
                        try:
                            pg.close()
                        except Exception:  # noqa: BLE001
                            pass
                new_ctx = escalate()  # the worker's own context, relaunched with an off-screen window
                if new_ctx is not None:
                    ctx_now, before = new_ctx, list(new_ctx.pages)
                    acc = Summary(url=url)
                    acc.notes.append("a bot wall showed in the hidden browser; retried once in an off-screen window")
                    res = _attempt(ctx_now, False, True, acc)
            return res
        finally:
            for pg in list(ctx_now.pages):
                if pg not in before and pg not in acc.held_pages:
                    try:
                        pg.close()
                    except Exception:  # noqa: BLE001
                        pass
    kwargs = browser_launch.launch_kwargs(visible_needed=not unattended and not headless, force_hidden=headless)
    can_escalate = browser_launch.can_escalate(kwargs) and unattended and not headless
    with _sync_playwright()() as pw:
        ctx = pw.chromium.launch_persistent_context(str(profile_dir), **kwargs)
        if browser_launch.needs_minimize(kwargs):
            browser_launch.hide_window(ctx)
        try:
            res = _attempt(ctx, can_escalate, False, acc)
        finally:
            ctx.close()
        if can_escalate and _wants_escalation(res):
            acc = Summary(url=url)
            acc.notes.append("a bot wall showed in the hidden browser; retried once in an off-screen window")
            kw2 = browser_launch.launch_kwargs(offscreen=True)
            prev = browser_launch.frontmost_app()
            ctx = pw.chromium.launch_persistent_context(str(profile_dir), **kw2)
            browser_launch.hide_window(ctx, prev)
            try:
                res = _attempt(ctx, False, False, acc)
            finally:
                ctx.close()
        return res


class _Escalate(Exception):
    """Raised inside a hidden run when a CAPTCHA or bot wall appears: the caller retries once off screen."""


def _wants_escalation(res: BrowserResult) -> bool:
    """A bot wall, a CAPTCHA, or no form at all on the first page: the things a hidden browser can cause. Not login."""
    return res.status == "no_form" or (res.status == "needs_human" and res.reason in ("blocked", "captcha", "no_form"))


def open_context(profile_dir: Path, headless: bool = False, offscreen: bool = False):
    """A long-lived persistent context for the web worker: returns (playwright, context). Caller closes both.
    The window follows ``[apply] browser_window`` (hidden by default); ``offscreen=True`` is the bot-wall retry."""
    if any(m in str(profile_dir.resolve()) for m in _REAL_CHROME_MARKERS):
        raise ValueError("refusing to use a real browser profile; use data/browser-profile")
    profile_dir.mkdir(parents=True, exist_ok=True)
    pw = _sync_playwright()().start()
    try:
        kw = browser_launch.launch_kwargs(offscreen=offscreen, force_hidden=headless)
        prev = browser_launch.frontmost_app() if browser_launch.needs_minimize(kw) else ""
        ctx = pw.chromium.launch_persistent_context(str(profile_dir), **kw)
        if browser_launch.needs_minimize(kw):
            browser_launch.hide_window(ctx, prev)
        return pw, ctx
    except Exception:
        pw.stop()
        raise


# ---------------------------------------------------------------- questions for the owner, answered in the app (A116)

_LEGAL_LABEL = re.compile(
    r"background|criminal|reference check|consent|\bagree|terms|privacy|artificial intelligence|\bAI\b|"
    r"authori[sz]|certify|acknowledg|declar|attest|disclos|accurate|legal|permission", re.I)
MAX_OWNER_OPTIONS = 80


def _norm_label(text: str) -> str:
    return " ".join(re.sub(r"[^a-z0-9]+", " ", (text or "").lower()).split())


def is_consent_label(label: str, kind: str = "") -> bool:
    """A consent, legal or agreement item: the owner answers it, the tool never pre-selects it, and it is not
    remembered unless the owner asks."""
    return kind == "checkbox" or bool(_LEGAL_LABEL.search(label or ""))


def _owner_kind(f: FormField) -> str:
    if f.kind in ("select", "combobox"):
        if sorted(_norm_label(o) for o in f.options) == ["no", "yes"]:
            return "radio"  # a Yes/No dropdown is shown as two Yes/No choices
        return "select" if f.options else "text"  # a search-as-you-type box with no list is typed into
    if f.kind in ("radio", "checkbox", "textarea"):
        return f.kind
    return "text"


def collect_open_fields(frame, snapshot: FormSnapshot, uploaded: set[str] | None = None,
                        errors: list[str] | None = None) -> list[dict]:
    """The questions still open on this step, as plain data for the app: the required fields that are empty plus
    any field the site's own error list names. Each has id, label, kind (select | radio | checkbox | text |
    textarea), options, searchable, consent, remember (the default of the "remember" box). No selectors, no values."""
    empty = {_norm_label(x) for x in _required_empty(frame, snapshot, uploaded)}
    err_text = _norm_label(" ".join(errors or []))
    picked: list[FormField] = []
    seen: set[str] = set()
    for f in snapshot.fields:
        label = f.label or f.name
        key = _norm_label(label)
        if not key or key in seen or f.kind == "file":
            continue
        if key in empty or (err_text and len(key) >= 8 and key[:60] in err_text):
            seen.add(key)
            picked.append(f)
    for f in picked:  # a dropdown whose list was not read on this snapshot: open it once and read it
        if f.kind == "combobox" and not f.options:
            try:
                combobox.populate_options(frame, FormSnapshot(page_url=snapshot.page_url, fields=[f]))
            except Exception:  # noqa: BLE001
                pass
    out = []
    for i, f in enumerate(picked, 1):
        label = f.label or f.name
        kind = _owner_kind(f)
        consent = is_consent_label(label, f.kind)
        out.append({"id": f"q{i}", "label": label[:300], "kind": kind, "ftype": f.kind,
                    "options": [o[:160] for o in f.options[:MAX_OWNER_OPTIONS]] if kind in ("select", "radio") else
                               ([f.options[0][:160]] if kind == "checkbox" and f.options else []),
                    "searchable": bool(f.searchable), "required": bool(f.required), "consent": consent,
                    "remember": not consent})
    return out


def fill_owner_answers(page, frame, snapshot: FormSnapshot, wanted: list[tuple[str, str]],
                       profile_city: str = "", profile_location: str = "") -> list[str]:
    """Put the owner's answers into the real page with the same code the tool's own answers use: the fill script
    for text, select, radio and checkbox, then the combobox picker (Workday prompts). ``wanted`` is (label, value);
    a checkbox is ticked with "yes". Returns the labels that could not be set (labels only, never values)."""
    by_label = {_norm_label(f.label or f.name): f for f in snapshot.fields}
    fills, failed = [], []
    for label, value in wanted:
        key = _norm_label(label)
        f = by_label.get(key)
        if f is None and len(key) >= 20:
            # the app shows a long question cut to 300 characters; match it back to the page's full label by prefix
            hits = [v for k, v in by_label.items() if k.startswith(key)]
            f = hits[0] if len(hits) == 1 else None
        if f is None:
            failed.append(label)
        else:
            fills.append(FieldFill(f.selector, f.kind, f.label or f.name, value, "answer_bank"))
    if not fills:
        return failed
    plan = FillPlan(job_id="", page_url=snapshot.page_url, fills=fills)
    try:
        rows = frame.evaluate(fill_script(plan, alert=False))
    except Exception:  # noqa: BLE001
        rows = []
    missing = {r.get("field") for r in rows if isinstance(r, dict) and r.get("status") == "NOT FOUND"} if isinstance(rows, list) else set()
    for i, f in enumerate(plan.fills):
        if f.label in missing and f.kind in _TEXTISH and _not_fillable(frame, f.selector):
            plan.fills[i] = dataclasses.replace(f, kind="combobox")  # a "text" box that is really a custom dropdown
        elif f.label in missing and f.kind not in ("combobox",):
            failed.append(f.label)
    _, combo_failed = combobox.fill_comboboxes(frame, plan, profile_city, profile_location)
    failed += [c.split(" [")[0] for c in combo_failed]
    for f in plan.fills:  # React forms (Workday) ignore a value set by script: type it like a person, then leave the box
        if f.kind in _TEXTISH and f.label not in failed:
            try:
                box = frame.locator(f.selector).first
                box.click(timeout=3000)
                box.fill("")
                box.press_sequentially(f.value, delay=15)
                box.press("Tab")
            except Exception:  # noqa: BLE001 - the script fill above already ran; the page's own check decides
                pass
    return failed


_STEPS_JS = r"""
(function () {
  function last(n) {
    var lines = String(n.innerText || n.textContent || "").split(/\n+/).map(function (x) { return x.trim(); }).filter(Boolean);
    return lines.length ? lines[lines.length - 1].slice(0, 60) : "";
  }
  var out = {steps: [], heading: ""};
  var items = document.querySelectorAll('[data-automation-id="progressBar"] li, ol[data-automation-id^="progressBar"] > li');
  items.forEach(function (li) {
    var id = (li.getAttribute("data-automation-id") || "") + " " + (li.className || "");
    var state = /Completed/i.test(id) ? "done" : /Active/i.test(id) ? "current" : "todo";
    var name = last(li);
    if (name) out.steps.push({name: name, state: state});
  });
  var h = document.querySelector('h2, h1, h3');
  if (h) out.heading = String(h.innerText || "").replace(/\s+/g, " ").trim().slice(0, 60);
  return out;
})()
"""


def read_progress(page) -> dict:
    """The application's own progress bar (Workday), else just the page heading: {steps: [{name, state}], heading}."""
    try:
        data = page.evaluate(_STEPS_JS)
        return data if isinstance(data, dict) else {"steps": [], "heading": ""}
    except Exception:  # noqa: BLE001 - a page mid-navigation has no progress yet
        return {"steps": [], "heading": ""}


def _drive(ctx, url, make_plan, resume_pdf, screenshot_path, approve, hold, headless, learn, ask, acc, unattended, cover_note: str = "",
           profile_city: str = "", login: LoginConfig | None = None, profile_location: str = "",
           handoff: Handoff | None = None, park=None, own_page: bool = False, can_escalate: bool = False,
           cover_path: str = "", skip_complete: bool = False) -> BrowserResult:
    blocked = headless and not unattended  # hidden attended run: cannot ask anyone; unattended asks via NeedsHuman
    page = ctx.new_page() if own_page else (ctx.pages[0] if ctx.pages else ctx.new_page())
    page.on("dialog", lambda d: d.dismiss())  # the fill script ends with an alert
    hand = handoff if unattended else None

    def _wait(message: str, reason: str | None = None, fields: list | None = None) -> None:
        """Unattended: at a human step keep the page open and wait (hand-off); otherwise, or on expiry/skip, park it."""
        reason = reason or classify_assist(message)
        if can_escalate and reason == "captcha":
            raise _Escalate()
        why = reason if reason in KIND_REASONS else ("consent" if "consent box" in message.lower() else reason)
        park = "login" if reason == "verify" or reason in KIND_REASONS - {"captcha"} else reason  # the queue has no 'verify' reason
        if hand is None or why not in HANDOFF_REASONS:
            raise NeedsHuman(park, message)
        hand.page, hand.message, hand.host = page, message, _host_of(page.url)  # the web worker serves this page's live view while we wait
        hand.fields, hand.answers = list(fields or []), None  # the questions the app shows as real controls (A116)
        log.info("step: parked on %s for the owner (%d open question(s))", why, len(hand.fields))
        try:
            got = hand.wait(why, lambda: _handoff_cleared(page, why, acc), page_kind=_wall_kind(page))
        finally:
            hand.page = None
            hand.fields = []
        log.info("step: the owner's hand-off ended: %s", got)
        if got in ("expired", "skipped"):
            acc.notes.append(f"hand-off {got}: {message[:160]}")
            raise NeedsHuman(park, message)

    def park_owner(message: str, frame, snapshot, errors=()) -> None:
        """A step only the owner can finish. With the web hand-off the page stays open, the open questions go to the
        app as structured fields, and the owner's answers are filled into this same page when they come back."""
        if hand is None:
            ask(message)
            return
        fields = collect_open_fields(frame, snapshot, set(acc.uploaded), list(errors))
        log.info("owner questions: %s", [(f["label"][:50], f["kind"], len(f["options"])) for f in fields])  # labels and counts only
        _wait(message, None, fields)
        answers, hand.answers = hand.answers, None
        if not answers:
            return
        now = _locate_form(page)
        if now is None:
            return
        wanted = []
        for f in fields:
            v = answers.get(f["id"])
            if v is True:
                v = "yes"
            if isinstance(v, str) and v.strip():
                wanted.append((f["label"], v))
        failed = fill_owner_answers(page, now[0], now[1], wanted, profile_city, profile_location)
        log.info("owner answers: filled %d of %d; not set: %s", len(wanted) - len(failed), len(wanted), [x[:50] for x in failed])
        if failed:
            acc.notes.append("could not set from the app: " + "; ".join(failed))
        _settle(page, 2000)

    def note_step(sig_: tuple) -> None:
        """Log the step the form is on and keep the progress the pages show (labels only)."""
        prog = read_progress(page)
        steps = prog["steps"] or ([{"name": prog["heading"], "state": "current"}] if prog["heading"] else [])
        cur = next((x["name"] for x in steps if x["state"] == "current"), "")
        total = len(steps)
        log.info("step: %s (%s of %s)", cur or "?", next((i + 1 for i, x in enumerate(steps) if x["state"] == "current"), "?"), total or "?")
        if hand is not None and steps:
            hand.steps = steps
            try:
                from .handoff import save_steps
                save_steps(hand.job_id, steps, cur, total, hand.data_dir)
            except Exception:  # noqa: BLE001 - progress is a nicety
                pass

    def human_step(message: str, reason: str) -> None:
        """A step only the owner can do, with an explicit reason (account creation: captcha, verify)."""
        if hand is not None:
            _wait(message, reason)
        elif unattended:
            raise NeedsHuman("login" if reason == "verify" else reason, message)
        else:
            ask(message)

    if hand is not None:
        ask = _wait  # noqa: F811
    nav_error = None
    status = 200
    if login is not None and not login.keychain_signin:  # A112 switch: no Keychain sign-in, no saved sessions
        login = None
    loaded_sessions: set[str] = set()  # hosts whose stored session is in the browser and not yet proved good
    login_resumes: dict[str, int] = {}  # host -> owner-driven re-attempts so far
    login_tried: set[str] = set()  # hosts whose stored session was already loaded
    cred_tried: set[str] = set()  # hosts where sign-in / account form was already attempted
    if login is not None:
        h0 = _host_of(url)
        if h0 and _load_saved_session(ctx, login.vault, h0):  # a stored session goes in BEFORE the first visit
            login_tried.add(h0)
            loaded_sessions.add(h0)
    for _attempt in range(2):
        try:
            resp = page.goto(url, wait_until="domcontentloaded", timeout=45000)
            status = resp.status if resp is not None else 200
            nav_error = None
            break
        except Exception as exc:  # unreachable site, DNS failure, timeout: report, never raise
            nav_error = exc
    if nav_error is not None:
        acc.notes.append(f"could not open the page: {type(nav_error).__name__}: {str(nav_error).splitlines()[0][:150] if str(nav_error) else ''}")
        return BrowserResult("failed", acc, None, "site_error")
    _settle(page)
    blocked_why = _block_reason(page, status)
    if blocked_why and _CLOUDFRONT.search(_safe_text(page)[:400]):  # one retry, after a pause, for this text only
        page.wait_for_timeout(BLOCK_BACKOFF_MS)
        try:
            resp = page.goto(url, wait_until="domcontentloaded", timeout=45000)
            status = resp.status if resp is not None else 200
        except Exception:  # noqa: BLE001
            pass
        _settle(page)
        blocked_why = _block_reason(page, status)
    if blocked_why:
        acc.notes.append(f"blocked: the site refused this visit ({blocked_why}); try again later or open it by hand")
        return BrowserResult("needs_human", acc, None, "blocked")
    _dismiss_consent(page)
    last: tuple[object, FormSnapshot, FillPlan] | None = None
    prev_sig: tuple | None = None
    assists = 0
    entry_clicks = 0
    hosted_tried: set[str] = set()
    budget = MAX_STEPS * 2  # an owner hand-off that comes back to the same step does not use it up
    while budget > 0:
        budget -= 1
        _dismiss_consent(page, rounds=1)  # a banner can show up on any step
        if _login_wall(page):
            from urllib.parse import urlsplit
            host = urlsplit(page.url).hostname or ""
            outcome = None
            vhost = _host_of(page.url)
            if login is not None and vhost:
                if vhost not in login_tried:  # (a) a stored session for exactly this host, then look again
                    login_tried.add(vhost)
                    if _load_saved_session(ctx, login.vault, vhost):
                        loaded_sessions.add(vhost)
                        try:
                            page.goto(page.url, wait_until="domcontentloaded", timeout=30000)
                            _settle(page)
                        except Exception:  # noqa: BLE001
                            pass
                        if not _login_wall(page):
                            continue
                if vhost in loaded_sessions:  # D45: the sign-in wall is still up, so the site did not accept the saved session
                    loaded_sessions.discard(vhost)
                    try:
                        login.vault.delete_session(vhost)  # gone on the first rejection
                    except Exception:  # noqa: BLE001
                        pass
                if vhost not in cred_tried:
                    cred_tried.add(vhost)
                    outcome = _login_attempt(ctx, page, login, vhost, human_step, url)  # (b) saved credential / account form
                    if outcome is not None and outcome.ok:
                        _settle(page)
                        continue
            if outcome is not None:
                note = outcome.note
                if unattended and hand is None:
                    raise NeedsHuman(outcome.reason, note)
                acc.notes.append(note)
                if blocked or assists >= MAX_ASSISTS:
                    return BrowserResult("needs_login", acc)
                assists += 1
                if hand is not None:
                    _wait(note, outcome.kind or outcome.reason)
                else:
                    ask(note)
                _settle(page)
                if outcome.kind == "consent_boxes" and _OTP_PROMPT.search(_safe_text(page)[:1500]) and not _login_wall(page):
                    _wait(f"Enter the emailed code for {vhost}", "email_code")  # Create was pressed: the code is the owner's
                    _settle(page)
                if outcome.kind in KIND_REASONS and outcome.kind != "captcha" and login is not None and vhost \
                        and login_resumes.get(vhost, 0) < MAX_LOGIN_RESUMES:
                    login_resumes[vhost] = login_resumes.get(vhost, 0) + 1
                    cred_tried.discard(vhost)  # the owner acted (saved a login, allowed the account): one more look
                continue
            if blocked or assists >= MAX_ASSISTS:  # (c) the plain hand-off
                acc.notes.append("sign-in required; " + _login_note(page, host, entry_clicks > 0, unattended))
                return BrowserResult("needs_login", acc)
            assists += 1
            ask("Sign in required. " + _login_note(page, host, entry_clicks > 0, unattended)
                if unattended else _login_note(page, host, entry_clicks > 0, False) + ".")
            _settle(page)
            continue
        found = _locate_form(page)
        if found is None and entry_clicks < 3:
            before = list(ctx.pages)
            if _click_apply_entry(page):
                entry_clicks += 1
                page = _follow_new_tab(ctx, page, before)  # an Apply link that opens the form in a new tab
                _settle(page)
                continue  # re-check from the top: Apply often lands on a sign-in or create-account page
        if found is None and not _login_wall(page):
            found = _await_form(page)  # a single-page app is still drawing the next step
        if found is None and last is None and not _login_wall(page) and len(hosted_tried) < 2:
            hosted = _hosted_form_url(page, hosted_tried)  # an embedded ATS form we cannot read: open it directly
            if hosted:
                hosted_tried.add(hosted)
                try:
                    page.goto(hosted, wait_until="domcontentloaded", timeout=30000)
                    acc.notes.append(f"opened the hosted application page: {hosted[:120]}")
                    _settle(page)
                    continue
                except Exception:
                    pass
        if found is None:
            if last is None and re.search(
                    r"error=true|no longer (open|available)|position (has been|is) (filled|closed)",
                    page.url + " " + _safe_text(page), re.I):
                acc.notes.append("job closed: the posting is no longer open")
                return BrowserResult("closed", acc)
            if last is None:
                why = _block_reason(page)
                if why:
                    acc.notes.append(f"blocked: the site refused this visit ({why}); try again later or open it by hand")
                    return BrowserResult("needs_human", acc, None, "blocked")
            if _click_next(page):  # an intro/info page with no fields
                _settle(page)
                continue
            sub = _frame_with_submit(page)
            for _ in range(10 if last is not None else 0):
                if sub is not None:
                    break
                page.wait_for_timeout(500)
                sub = _frame_with_submit(page)
            if sub is not None and last is not None:  # a review page: nothing left to fill
                return _finish(page, sub, last[1], last[2], acc, approve, hold, learn, screenshot_path, unattended, park)
            if blocked or assists >= MAX_ASSISTS:
                frames = _frame_report(page)
                acc.notes.append("no application form found (login, account creation or unsupported page)"
                                 + (f"; embedded frames: {frames}" if frames else "")
                                 + f"; page: {_describe(page)[:200]}")
                return BrowserResult("no_form", acc)
            if can_escalate and last is None:  # nothing ever rendered in the hidden browser: try an off-screen window
                raise _Escalate()
            assists += 1
            if re.search(r"just a moment|security check|verify (that )?you are (a )?human|checking your browser",
                         page.title() + " " + _safe_text(page), re.I):
                ask("The site is showing a bot check. Complete it in the browser window.")
            else:
                ask("I can't find the application form. Open it in the browser window. "
                    f"(page: {_describe(page)})")
            _settle(page)
            continue

        frame, snapshot = found
        sig = _signature(snapshot)
        if sig == prev_sig:  # Next did not move us on: validation errors, usually
            if blocked or (assists >= MAX_ASSISTS and hand is None):  # never give up on a page the owner can still fix
                acc.notes.append("could not get past a step (check the highlighted errors)")
                return BrowserResult("held", acc, last[2] if last else None)
            assists += 1
            errs = _page_errors(page)
            log.info("step: the form did not advance; %d site error(s); parking again", len(errs))
            if hand is not None:
                budget += 1
            park_owner("The form did not advance. Fix the highlighted errors in the browser window"
                       + (": " + " | ".join(errs) if errs else "."), frame, snapshot, errs)
            _settle(page)
            _click_next(page)
            _settle(page)
            continue
        note_step(sig)
        if skip_complete and any(f.required for f in snapshot.fields) and _find_next(page) is not None \
                and not _required_empty(frame, snapshot, set(acc.uploaded)) and not _page_errors(page):
            # resuming: this step already holds every required answer (saved in the account); leave it as it is
            log.info("step: already complete, moving on without refilling")
            acc.notes.append("a step already complete was skipped on resume")
            prev_sig = sig
            if _click_next(page):
                _wait_step_change(page, sig)
            _settle(page, 10000)
            continue
        notes_before = len(acc.notes)
        # a resume already attached on an earlier step is not attached again (a resume-first step's box can stay on the page)
        plan = _fill_step(page, frame, snapshot, make_plan, "" if acc.uploaded else resume_pdf, acc, cover_note, profile_city, profile_location, cover_path)
        last = (frame, snapshot, plan)
        resume_only = all(f.kind == "file" for f in snapshot.fields)  # a resume-first step (Robert Half)
        nxt = _find_next(page, resume_only)
        if nxt is None:
            return _finish(page, frame, snapshot, plan, acc, approve, hold, learn, screenshot_path, unattended, park)
        if (acc.required_empty or acc.captcha) and not blocked and (assists < MAX_ASSISTS or hand is not None):
            assists += 1
            todo = ", ".join(acc.required_empty) or "the CAPTCHA"
            fresh = acc.notes[notes_before:]  # this step's notes only
            why = " Details: " + " | ".join(fresh[-2:]) if fresh else ""
            park_owner(f"This step still needs you: {todo}. Complete it in the browser window.{why}", frame, snapshot,
                       _page_errors(page))
            now = _locate_form(page)
            while hand is not None and now is not None and _signature(now[1]) == sig:
                # Continue was pressed but required answers are still empty: park again on this page with exactly those
                left = _required_empty(now[0], now[1], set(acc.uploaded))
                if not left:
                    break
                log.info("step: Continue pressed with %d required answer(s) still open; parking again", len(left))
                budget += 1
                park_owner(f"This step still needs you: {', '.join(left)}. Complete it in the browser window.",
                           now[0], now[1], _page_errors(page))
                now = _locate_form(page)
            if now is None or _signature(now[1]) != sig:
                _learn(learn, frame, snapshot, plan)
                prev_sig = None
                continue  # you clicked Next yourself: carry on from the new page
        _learn(learn, frame, snapshot, plan)  # this page's values are gone once we move on
        prev_sig = sig
        if _click_next(page, resume_only):
            _wait_step_change(page, sig)
        else:
            if blocked or assists >= MAX_ASSISTS:
                acc.notes.append("could not click Next; finish by hand")
                return BrowserResult("held", acc, plan)
            assists += 1
            ask("I could not click the Next button. Click it yourself in the browser window.")
            prev_sig = None
        _settle(page, 10000)
    log.info("attempt ended: gave up after %d steps", MAX_STEPS)
    acc.notes.append(f"gave up after {MAX_STEPS} steps; finish by hand")
    return BrowserResult("held", acc, last[2] if last else None)


_CONFIRM_SEGMENT = re.compile(
    r"^(confirmation|confirmed|thank-?you|thanks|application-(submitted|received|complete)|submitted|success)$", re.I)


def _looks_submitted(url: str, body: str) -> bool:
    """Confirmation text on the page, or a whole URL path segment that means confirmation."""
    if _CONFIRM_TEXT.search(body or ""):
        return True
    from urllib.parse import urlsplit
    segments = [seg for seg in urlsplit(url or "").path.split("/") if seg]
    return any(_CONFIRM_SEGMENT.match(seg) for seg in segments)


def _finish(page, frame, snapshot, plan, acc, approve, hold, learn, screenshot_path, unattended=False, park=None) -> BrowserResult:
    """The last page: screenshot, ask for approval, and only then click submit."""
    screenshot_path.parent.mkdir(parents=True, exist_ok=True)
    page.screenshot(path=str(screenshot_path), full_page=True)
    acc.screenshot = str(screenshot_path)
    if unattended:  # filled and reviewable; the decision (and any submit) belongs to the attended pass
        if park is None:
            return BrowserResult("ready_to_review", acc, plan)
        parked = Parked(page, frame, snapshot, plan, acc, learn)
        if park(parked) != "submit":
            if parked.keep:
                acc.held_pages.append(page)
            return BrowserResult("ready_to_review", acc, plan)
        return submit_parked(parked, hold)
    decision = approve(acc)
    if decision == "skip":
        return BrowserResult("skipped", acc, plan)
    if decision != "submit":
        hold()
        _learn(learn, frame, snapshot, plan)  # you may have filled things in while holding
        return BrowserResult("held", acc, plan)
    return _submit(page, frame, snapshot, plan, acc, hold, learn)


def parked_required_empty(parked: Parked) -> list[str]:
    """Required fields still empty on a parked review page (the check made again just before a submit)."""
    try:
        return _required_empty(parked.frame, parked.snapshot, set(parked.acc.uploaded))
    except Exception:  # noqa: BLE001 - a page that cannot be read counts as not checked
        return ["the page could not be checked"]


def submit_parked(parked: Parked, hold: Callable[[], None] | None = None) -> BrowserResult:
    """Submit a parked review page. The caller must hold the owner's typed confirmation; the click itself is
    the same guarded code the attended review uses."""
    return _submit(parked.page, parked.frame, parked.snapshot, parked.plan, parked.acc, hold or (lambda: None), parked.learn)


def _submit(page, frame, snapshot, plan, acc, hold, learn) -> BrowserResult:
    _learn(learn, frame, snapshot, plan)  # your final answers, read just before submitting
    button = _find_submit(frame)
    if button is None:
        acc.notes.append("could not find a submit button; finish by hand")
        hold()
        return BrowserResult("held", acc, plan)
    button.click(timeout=10000)
    _settle(page, 12000)
    try:
        body = page.inner_text("body", timeout=5000)
    except Exception:
        body = ""
    confirmed = _looks_submitted(page.url, body)
    return BrowserResult("submitted" if confirmed else "submit_unconfirmed", acc, plan)
