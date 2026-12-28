"""Insights /insights (UI reorg P3). What to do differently this week, as panels. Each panel is one ``data_*``
function (reads the database) and one ``card_*`` function (returns HTML); the set and order live in ``render``.
Every panel ends with a "Do this:" line computed from its data. The page only reads: skills come from the
precomputed tables (``./run skills``) or, when those are empty, from the stored scores matched with the taxonomy at
request time. No LLM, no network. Every value is escaped; every panel states its n; never "0%" or a flat chart."""

from __future__ import annotations

import json
import re
import statistics
from datetime import date, datetime, timedelta, timezone
from html import escape

from .. import dashboard, skills
from ..db import Database
from ..models import AppStatus
from . import board, outcomes, pages_board, stats, views
from .pagectx import PageCtx
from .insights_data import (  # noqa: F401 - the data layer lives in insights_data
    FILTER_WORDS, HEARD, MIN_POST_SENT, MIN_RATE_SENT,
    MIN_ADVICE_ROLES, MIN_SCORED, MIN_SOURCE_N, MORE_IDEAS, NEEDS_ST,
    PERIODS, POOL, _apps, _ever,
    _gaps, advice_gaps, _local_day, _parse_day, _plural,
    _seen, _taxonomy, apply_before_close, data_apply,
    data_coverage, data_dealbreakers, data_filters, data_focus,
    data_followups, data_funnel, data_near, data_open,
    data_postsent, data_prep, data_response, data_resume,
    data_sources, data_strong_days, data_trend, data_unlock,
    data_week, period_days, period_key, response_by_segment,
    SKILL_GROUPS, coverage_trend, scored_roles, sends_per_week, skills_demand, speed_vs_reply, streak,
    strong_per_week, week_starts, week_take, weekly_focus)












# ------------------------------------------------------------------ shared reads





def _take(text: str) -> str:
    return f'<p class="in-take"><b>Do this:</b> <span>{escape(text)}</span></p>'


def _card(key: str, title: str, sub: str, body: str, *, n: str = "", foot: str = "", take: str = "", nxt: bool = False) -> str:
    tag = '<span class="in-ntag">Next</span>' if nxt else ""
    npill = f'<span class="in-n">{escape(n)}</span>' if n else ""
    subp = f'<p class="in-sub">{escape(sub)}</p>' if sub else ""
    return (f'<section class="in-card in-{key}{" in-next" if nxt else ""}" aria-labelledby="in-h-{key}">'
            f'<div class="in-head"><h2 id="in-h-{key}">{escape(title)}</h2><span class="in-tags">{npill}{tag}</span></div>'
            f'{subp}{body}{foot}{_take(take) if take else ""}</section>')


def _bars(items: list[tuple]) -> str:
    """Rows of (label, value, top, value text, tone[, note]): the label above a rounded bar drawn in SVG."""
    rows = ""
    for it in items:
        label, v, top, text, tone = it[:5]
        note = escape(it[5]) if len(it) > 5 and it[5] else ""
        w = max(3, round(100 * v / top)) if top else 3
        rows += (f'<li class="in-bar"><div class="in-bl"><span>{escape(label)}</span><b>{escape(text)}<small>{note}</small></b></div>'
                 f'<svg width="100%" height="12" role="img" aria-label="{escape(label)}: {escape(text)}">'
                 f'<rect width="100%" height="12" rx="6" class="trk"/><rect width="{w}%" height="12" rx="6" class="t-{tone}"/></svg></li>')
    return f'<ul class="in-bars">{rows}</ul>'


def _nothing(text: str) -> str:
    return f'<p class="in-empty">{escape(text)}</p>'


# ------------------------------------------------------------------ Your week











# ------------------------------------------------------------------ Weekly focus





# ------------------------------------------------------------------ Decide today















def card_filters(d: dict) -> str:
    foot = ""
    if not d["rows"]:
        body = _nothing("Nothing is being filtered out for these reasons.")
        take = "Nothing to do here."
    else:
        top = d["rows"][0][1]
        body = (_bars([(FILTER_WORDS.get(c, c.replace("_", " ").capitalize()), n, top, f"{n:,} roles hidden", "neutral") for c, n in d["rows"]])
                + '<p class="in-note">Open roles removed by each rule, counts only. Title rules are left out; they are mostly noise.</p>')
        small = [(c, n) for c, n in d["rows"] if n <= 50]
        if small:
            foot = '<p><a class="btn ghost" href="/discover?view=filtered">Open Rescue</a></p>'
            c0, n0 = small[0]
            take = f"Skim the {n0:,} {FILTER_WORDS.get(c0, c0.replace('_', ' ')).lower()} roles in Rescue; that group is small enough to read. Leave the others."
        else:
            c0, n0 = d["rows"][0]
            take = f"Your filters are doing their job. The biggest, {FILTER_WORDS.get(c0, c0.replace('_', ' ')).lower()}, hides {n0:,} roles; leave it."
    return _card("filters", "Filters that cost you roles", "Relax a filter rule, or leave it.", body, foot=foot, take=take,
                 n=f"{d['total']:,} hidden")








def card_open(d: dict) -> str:
    if not d["closed"] or not d["rows"]:
        body = _nothing("No roles have closed yet." if not d["closed"]
                        else f"Not enough closed roles per source yet (each needs {MIN_SOURCE_N}).")
        take = "Nothing to act on yet. Apply to Strong roles within a few days of posting."
    else:
        top = max(r[1] for r in d["rows"]) or 1
        body = (_bars([(s.replace("_", " ").capitalize(), m, top, f"{_plural(round(m), 'day')} typical", "warm", f" · {n:,} closed")
                       for s, m, n in d["rows"]])
                + f'<p class="in-note">Median days from first seen to closed. Based on {_plural(d["days"], "day")} of history, so slow roles are under-counted. Sources with fewer than {MIN_SOURCE_N} closed roles are hidden.</p>')
        fast, slow = d["rows"][0], d["rows"][-1]
        take = (f"Apply to {fast[0].replace('_', ' ').capitalize()} roles within {max(1, round(fast[1]))} days of posting. "
                f"{slow[0].replace('_', ' ').capitalize()} roles can wait about {round(slow[1])} days.")
    return _card("open", "How long roles stay open", "How fast to apply, by source.", body, take=take,
                 n=f"{d['closed']:,} closed")


# ------------------------------------------------------------------ Coming next









def card_funnel(d: dict) -> str:
    if not d["sent"] and not d["picked"]:
        return _card("funnel", "Where applications drop off", "", _nothing("Outcomes show once you have sent applications."),
                     take="The steps fill in as applications go through.", n="0 sent", nxt=True)
    rows = [("Picked", d["picked"]), ("Filled", d["filled"]), ("Sent", d["sent"]), ("Replied", d["replied"]),
            ("Online test", d["test"]), ("Interview", d["interview"]), ("Offer", d["offer"]), ("Employer said no", d["no"])]
    top = max(v for _, v in rows) or 1
    body = ('<ul class="in-fnl">' + "".join(
        f'<li><span>{escape(k)}</span><svg width="100%" height="18" role="img" aria-label="{escape(k)}: {v}">'
        f'<rect width="100%" height="18" rx="9" class="trk"/><rect width="{max(2, round(100 * v / top)) if v else 0}%" height="18" rx="9" class="t-warm"/></svg>'
        f'<b>{v}</b></li>' for k, v in rows) + "</ul>"
        + f'<p class="in-note">{d["picked"]} picked, {d["sent"]} sent. Counts only.</p>')
    stuck = d.get("never_out", 0)  # cancelled, failed or skipped; picks still in progress are not counted
    take = (f"{_plural(stuck, 'pick')} ended without being sent (cancelled, failed or skipped)." if stuck > 0
            else "Replies come in after a week or two.")
    return _card("funnel", "Where applications drop off", "", body, take=take, n=f"n = {d['sent']} sent", nxt=True)
























def card_resume(d: dict) -> str:
    if not d["ready"]:
        return _card("resume", "Resume keyword coverage", "", _nothing("Needs the skills tables. Run ./run skills in a terminal."),
                     take="Run ./run skills, and fill in your skills in Profile.", n="needs ./run skills", nxt=True)
    if not d["resume"]:
        return _card("resume", "Resume keyword coverage", "", _nothing("No tailored resume yet. Coverage shows after your first tailored resume."),
                     take="Tailor a resume for a role you pick; this panel then compares it with what roles ask for.", n="no tailored resume", nxt=True)
    if not d["add"] and not d["have"]:
        return _card("resume", "Resume keyword coverage", "", _nothing("No skills from your profile are asked for yet."),
                     take="Add your skills in Profile so roles can be compared with them.", n=f"n = {d['pool']} roles", nxt=True)

    def chips(rows, cls):
        return "".join(f'<span class="in-skill {cls}">{escape(k)} <em>asked by {n}</em></span>' for k, n in rows)
    body = ((f'<p class="in-line">In your Profile, but missing from your latest tailored resume.</p><p class="in-chips">{chips(d["add"], "warm")}</p>' if d["add"] else "")
            + (f'<p class="in-line">Already on your resume and asked for often.</p><p class="in-chips">{chips(d["have"], "ok")}</p>' if d["have"] else "")
            + f'<p class="in-note">Counts out of {d["pool"]} open roles that passed your filters.</p>')
    take = (f"Your latest tailored resume leaves out {d['add'][0][0]}, which {d['add'][0][1]} roles ask for. Include it in the next one you tailor." if d["add"]
            else "Your resume already covers the skills you list. Nothing to add.")
    return _card("resume", "Resume keyword coverage", "", body, take=take, n=f"n = {d['pool']} roles", nxt=True)








def card_trend(d: dict) -> str:
    if d["weeks"] < d["need"] or not d["ready"] or not d["lines"]:
        need = f"Needs {d['need']} weeks of data" + (f" (have {d['weeks']})" if d["weeks"] < d["need"] else "") + ("" if d["ready"] else "; run ./run skills")
        return _card("trend", "Skill trend", "", _nothing(need + ". It shows what share of each week's new roles ask for a skill, so a bigger crawl is not read as more demand."),
                     take="Nothing to read into yet; this fills in on its own.", n=f"{d['weeks']} weeks", nxt=True)
    peak = max(max(v) for _, v in d["lines"]) or 1
    n = len(d["lines"][0][1])
    tones = ("g", "p", "b")
    paths = ""
    for i, (_, vals) in enumerate(d["lines"]):
        pts = " ".join(f"{10 + 280 * k / max(1, n - 1):.1f},{110 - 100 * v / peak:.1f}" for k, v in enumerate(vals))
        paths += f'<polyline points="{pts}" class="ln-{tones[i]}" fill="none" stroke-width="2.5" stroke-linecap="round"/>'
    key = '<p class="in-key">' + " ".join(f'<span><i class="ln-{tones[i]}"></i>{escape(nm)}</span>' for i, (nm, _) in enumerate(d["lines"])) + "</p>"
    first, last = d["lines"][0][1][0], d["lines"][0][1][-1]
    body = (f'<svg class="in-trend" viewBox="0 0 300 120" role="img" aria-label="Mentions per week of the top skills">{paths}</svg>{key}'
            f'<p class="in-note">Share of each week\'s new roles that ask for the skill, {n} weeks.</p>')
    return _card("trend", "Skill trend", "", body, take=f"{d['lines'][0][0]} went from {first} to {last} in every 100 new roles.",
                 n=f"{d['weeks']} weeks", nxt=True)




def card_dealbreakers(d: dict) -> str:
    parts = ""
    if d["rows"]:
        top = max(n for _, n in d["rows"])
        parts += _bars([(k, n, top, f"{n} roles mention it", "dark") for k, n in d["rows"]])
    elif not d["ready"]:
        parts += _nothing("Dealbreaker counts need the skills tables. Run ./run skills.")
    parts += (f'<div class="in-cvgrid"><div class="in-cvc"><b>{d["pending"]}</b><span>waiting for a closer look</span></div>'
              f'<div class="in-cvc"><b>{d["unscored"]}</b><span>passed filters, not scored yet</span></div></div>')
    take = (f"{d['unscored']} roles are still unscored, so the totals above can grow." if d["unscored"]
            else "Nothing waiting. Dealbreakers are already out of your way.")
    return _card("deal", "Dealbreakers and waiting queue", "", parts, take=take, n=f"n = {d['unscored']} unscored", nxt=True)






# ------------------------------------------------------------------ page





MORE_IDEAS_ROWS = MORE_IDEAS
DEFAULT_PERIOD = "3m"
PERIOD_LABELS = (("4w", "4 weeks"), ("8w", "8 weeks"), ("3m", "3 months"), ("all", "All"))
PERIOD_WEEKS = {"4w": 4, "8w": 8, "3m": 13, "all": 26}
PERIOD_WORDS = {"4w": "4 weeks", "8w": "8 weeks", "3m": "3 months", "all": "all time"}
STATUS_MARK = {"have": ("h", "&#10003;", "have it"), "partial": ("p", "~", "partial"), "gap": ("g", "&#10007;", "gap"),
               "unknown": ("u", "?", "not compared yet")}
ARROW = {"up": ("u", "&#8593;", "rising"), "flat": ("f", "&#8594;", "steady"), "down": ("d", "&#8595;", "falling")}


def _url(period: str, cat: str = "", strong: bool = False) -> str:
    q = []
    if period != DEFAULT_PERIOD:
        q.append(f"period={period}")
    if cat:
        q.append(f"cat={cat}")
    if strong:
        q.append("strong=1")
    return "/insights" + ("?" + "&amp;".join(q) if q else "")


# ------------------------------------------------------------------ 1 hero

def card_hero(d: dict, period: str) -> str:
    cat, strong = d["group"], d["strong"]
    seg = (f'<div class="in-seg2" role="group" aria-label="Which roles"><a class="{"" if strong else "on"}" href="{_url(period, cat)}">All roles</a>'
           f'<a class="{"on" if strong else ""}" href="{_url(period, cat, True)}">Strong matches only</a></div>')
    chips = f'<a class="in-chipl{"" if cat else " on"}" href="{_url(period, "", strong)}">All</a>' + "".join(
        f'<a class="in-chipl{" on" if cat == k else ""}" href="{_url(period, k, strong)}">{escape(v)}</a>' for k, v in SKILL_GROUPS)
    n = d["n"]
    what = "Strong matches" if strong else "open roles"
    sub = (f"Across the {n} {what} on your Discover board, ranked by how many ask for each skill. Marked against your Profile and what the scorer found."
           if n else "Ranked by how many open roles that passed your filters ask for each skill.")
    head = (f'<div class="in-hh"><div><p class="in-tagline">Market demand</p><h2 id="in-h-hero">Skills employers ask for</h2><p class="in-sub">{escape(sub)}</p></div>'
            f'<div class="in-ctl">{seg}<span class="in-mut in-xs">{"Arrows compare with the previous " + PERIOD_WORDS[period] if any(r["trend"] for r in d["rows"]) else "No arrows yet: the previous period has too few roles to compare."}</span></div></div>'
            if period != "all" else
            f'<div class="in-hh"><div><p class="in-tagline">Market demand</p><h2 id="in-h-hero">Skills employers ask for</h2><p class="in-sub">{escape(sub)}</p></div>'
            f'<div class="in-ctl">{seg}</div></div>')
    shown = {r["trend"] for r in d["rows"] if r["trend"]}
    legend = ('<p class="in-legend"><span><i class="st h">&#10003;</i>Have it</span><span><i class="st p">~</i>Partial</span>'
              '<span><i class="st g">&#10007;</i>Gap</span>'
              + "".join(f'<span><b class="ar {ac}">{ch}</b>{lab.capitalize()}</span>' for k, (ac, ch, lab) in ARROW.items() if k in shown) + '</p>')
    if not d["ready"]:
        body = _nothing("The skills tables are not built yet. Run ./run skills in a terminal.")
        take = "Run ./run skills once; after that the page keeps them current."
    elif not d["rows"]:
        body = _nothing("No open role with a description matches this view yet." if n else "No open roles with a description yet.")
        take = "Skills fill in as checks bring in roles with descriptions."
    else:
        top = d["rows"][0]["n"]
        names = dict(SKILL_GROUPS)
        rows = ""
        for i, r in enumerate(d["rows"], 1):
            cls, ch, lab = STATUS_MARK[r["status"]]
            tone = {"have": "have", "partial": "warm", "gap": "gap", "unknown": "neutral"}[r["status"]]
            ar = ""
            if r["trend"]:
                ac, ach, alab = ARROW[r["trend"]]
                ar = f'<span class="ar {ac}" title="vs the previous {PERIOD_WORDS[period]}" aria-label="{alab}">{ach}</span>'
            rows += (f'<li class="in-sk{" xtra" if i > 12 else ""}"><span class="rk">{i}</span>'
                     f'<div class="nm"><b>{escape(r["name"])}</b><small>{escape(names.get(r["group"], ""))}</small></div>'
                     f'<svg class="tr" width="100%" height="14" role="img" aria-label="{escape(r["name"])}: {r["n"]} of {n} roles">'
                     f'<rect width="100%" height="14" rx="7" class="trk"/><rect width="{max(2, round(100 * r["n"] / top))}%" height="14" rx="7" class="t-{tone}"/></svg>'
                     f'<div class="ct"><b>{r["n"]} of {n}</b> · {round(100 * r["share"])}%</div>{ar or "<span class=ar></span>"}'
                     f'<span class="st {cls}" aria-label="{lab}">{ch}</span></li>')
        body = f'<ol class="in-sklist">{rows}</ol>'
        if len(d["rows"]) > 12:
            body += f'<p class="in-note in-phonenote">Showing the top 12 of {len(d["rows"])} on this screen.</p>'
        rr = d["rows"][:10]
        have = sum(1 for r in rr if r["status"] == "have")
        known = any(r["status"] != "unknown" for r in rr)
        gap = next(iter(advice_gaps(d["rows"])), None)
        if not known:
            take = "Fill in your skills in Profile so this list can mark what you have."
        else:
            rise = " and it is rising" if gap and gap["trend"] == "up" else ""
            take = (f"You have {have} of the top {len(rr)}. " + (
                f"{gap['name']} (#{d['rows'].index(gap) + 1}, {round(100 * gap['share'])}%) is the biggest gap{rise}. Make it next month's learning goal."
                if gap else "No skill gap is asked for by 5 or more roles, so there is nothing to learn first."
                if any(r["status"] in ("gap", "partial") for r in d["rows"]) else "No gap in the top skills. Keep applying to Strong roles."))
    return (f'<section class="in-card in-hero" aria-labelledby="in-h-hero">{head}<div class="in-catrow">{chips}</div>{legend}{body}'
            f'{_take(take)}</section>')


# ------------------------------------------------------------------ 2 unlock + near misses

def card_unlock_near(u: dict, near: dict) -> str:
    if not u["ready"]:
        left = _nothing(f"Not enough scored roles to compare yet (need {MIN_SCORED}; have {u['n_scored']}).")
        take = "This panel wakes up once 20 roles are scored."
    elif not u["rows"]:
        left = _nothing(f"No single skill is missing from {MIN_ADVICE_ROLES} or more of the roles that are one or two gaps away.")
        take = f"No skill is missing from {MIN_ADVICE_ROLES} or more of these roles, so there is nothing to learn first. Keep applying to Strong roles."
    else:
        top = max(r["n"] for r in u["rows"])
        left = _bars([(r["verb"], r["n"], top, "unlocks " + _plural(r["n"], "role"), "warm" if r["have"] else "gap") for r in u["rows"]])
        r0 = u["rows"][0]
        take = (f"{r0['verb']} first, then add it to the resume. It unlocks {_plural(r0['n'], 'role')}, more than any other single gap."
                if not r0["have"] else f"{r0['verb']} first: it unlocks {_plural(r0['n'], 'role')}.")
    ex = ""
    if near["rows"]:
        ex = ('<h3 class="in-h3">One gap away, examples</h3><ul class="in-list">' + "".join(
            f'<li class="in-row"><div class="in-main"><b>{escape(r["title"])} · {escape(r["company"])}</b>'
            f'<span class="in-mut">Needs {escape(r["gap"][:90])}</span></div><span class="in-chip soft">OK</span></li>'
            for r in near["rows"][:3]) + "</ul>")
    sub = f"Of the gaps above, which ones would move roles up if you closed just that one. Based on {_plural(u['n_scored'], 'scored role')}."
    return _card("unlock", "Skills that unlock the most roles", sub, left + ex + '<p class="in-note">OK is 34 to 49, Strong is 50 and up.</p>',
                 take=take, n=f"{near['total']} one-gap roles")


# ------------------------------------------------------------------ 4 Is it working?

def card_weekly(s: dict, target: int, period: str) -> str:
    wk = s["weeks"]
    if not s["total"]:
        body = _nothing("Nothing sent yet. This chart fills in one bar a week.")
        return _card("weekly", "Applications per week", "", body, take="The bars start with your first sent application.",
                     n=f"last {len(wk)} weeks")
    top = max(max(n for _, n in wk), target, 1)
    w, h, base, bw = 600, 150, 120, 600 / len(wk)
    ty = base - (base - 26) * target / top
    bars = ""
    for i, (day, n) in enumerate(wk):
        bh = (base - 26) * n / top
        x = i * bw + bw * 0.18
        last = i == len(wk) - 1
        bars += (f'<rect x="{x:.1f}" y="{base - bh:.1f}" width="{bw * 0.64:.1f}" height="{max(bh, 1.5):.1f}" rx="5" class="{"t-dark" if last else "t-warm"}"/>'
                 f'<text x="{x + bw * 0.32:.1f}" y="{base - bh - 5:.1f}" text-anchor="middle" class="v">{n}</text>')
    svg = (f'<svg class="in-weekly" viewBox="0 0 {w} {h}" role="img" aria-label="Applications sent per week, last {len(wk)} weeks, target {target}">'
           f'<line x1="0" x2="{w}" y1="{ty:.1f}" y2="{ty:.1f}" class="tg"/><text x="{w}" y="{ty - 5:.1f}" text-anchor="end" class="v">Target {target}</text>'
           f'{bars}<text x="2" y="{h - 8}" class="a">wk of {wk[0][0]:%b} {wk[0][0].day}</text>'
           f'<text x="{w}" y="{h - 8}" text-anchor="end" class="a">This week</text></svg>')
    best = max(n for _, n in wk[:-1]) if len(wk) > 1 else 0
    hit = sum(1 for _, n in wk[:-1] if n >= target)
    avg = s["total"] / len(wk)
    take = (f"You send about {avg:.0f} a week against a target of {target}. " + (
        "Keep that pace." if avg >= target else f"Either set the target to {max(1, round(avg))}, or block one evening a week to reach {target}."))
    note = f'<p class="in-note"><b>{s["total"]} sent</b> in {len(wk)} weeks, about {avg:.1f} a week. Best week: {best}. Target hit: {hit} of {len(wk) - 1} weeks. The last bar is this week so far.</p>'
    return _card("weekly", "Applications per week", "", svg + note, take=take, n=f"last {len(wk)} weeks")


def card_segments(sets: dict, sent: int) -> str:
    if not sent:
        return _card("response", "Response by segment", "", _nothing("Needs sent applications. Rates show from 30 sent."),
                     take="At 30 sent this shows which role families, sources and score bands reply.", n="0 sent", nxt=True)
    cols = ""
    for title, d in sets.items():
        rows = d["rows"][:4]
        top = max((v[0] for _, v in rows), default=1) or 1
        if sent >= MIN_RATE_SENT:
            items = [(k, v[1], top, f"{v[1]} of {v[0]} replied", "have") for k, v in rows]
        else:
            items = [(k, v[0], top, f"{v[0]} sent", "neutral") for k, v in rows]
        cols += f'<div class="in-segcol"><h3 class="in-h3">{escape(title)}</h3>{_bars(items)}</div>'
    if sent >= MIN_RATE_SENT:
        fam = sets["By role family"]
        best = max(fam["rows"], key=lambda kv: kv[1][1] / kv[1][0])
        note = f'Overall {fam["heard"]} of {sent} replied ({round(100 * fam["heard"] / sent)}%).'
        take = f"{best[0]} replies the most ({best[1][1]} of {best[1][0]}). Send more of those."
    else:
        note = f"Fewer than 30 sent, so counts only, no rates ({sent} so far)."
        take = f"At {MIN_RATE_SENT} sent this shows which segments reply ({MIN_RATE_SENT - sent} to go)."
    return _card("response", "Response by segment", "", f'<div class="in-segs">{cols}</div><p class="in-note">{note}</p>',
                 take=take, n=f"n = {sent} sent", nxt=True)


def card_speed(op: dict, sp: dict) -> str:
    med = op["median"]
    if med is None:
        head = _nothing(f"Not enough closed roles yet ({op['closed']}; need {MIN_SOURCE_N}). Closing times show here once roles start closing.")
        by = ""
        apply_in = None
    else:
        apply_in = max(1, int(med // 2))
        head = f'<p class="in-big"><b>About {_plural(round(med), "day")}</b> <span class="in-mut">median time a role stays open</span></p>'
        top = max((r[1] for r in op["rows"]), default=0) or 1
        by = (_bars([(fam, m, top, f"{_plural(round(m), 'day')} typical", "warm", f" · {n:,} closed") for fam, m, n in op["rows"]])
              if op["rows"] else "")
    if sp["n"]:
        f, s = sp["fast"], sp["slow"]
        fast = (f'<h3 class="in-h3">Does applying fast pay off?</h3><div class="in-cvgrid"><div class="in-cvc"><b>{f[1]} of {f[0]}</b>'
                f'<span>replied when sent within 3 days</span></div><div class="in-cvc"><b>{s[1]} of {s[0]}</b><span>replied when sent later</span></div></div>')
        pay = (f"Early sends got {f[1]} of {f[0]} replies, later ones {s[1]} of {s[0]}. " + (
            "Speed looks worth protecting." if f[0] and (f[1] / f[0] >= (s[1] / s[0] if s[0] else 0)) else "Speed is not the deciding factor so far."))
    else:
        fast = '<p class="in-note">Does applying fast pay off? Needs sent applications (have 0).</p>'
        pay = ""
    take = (f"Roles stay open about {_plural(round(med), 'day')} (median); apply within {_plural(apply_in, 'day')}. " + pay) if med is not None else (
        "Apply to Strong roles within a few days of posting. " + pay).strip()
    note = (f'<p class="in-note">Median days from first seen to closed, by role family, over {_plural(op["days"], "day")} of history. '
            f'Under {MIN_SOURCE_N} closed roles a family is hidden.</p>' if med is not None else "")
    body = head + by + note + (f'<div class="in-two">{fast}</div>' if sp["n"] else fast)
    return _card("speed", "Speed: how long roles stay open", "", body, take=take.strip(), n=f"{op['closed']:,} closed · {sp['n']} sent")


# ------------------------------------------------------------------ 6 The market

def card_strong_weeks(s: dict, target: int = 5) -> str:
    wk = s["weeks"]
    if not s["total"]:
        return _card("strongweeks", "New Strong roles per week", "", _nothing("No new Strong roles in this period."),
                     take="Nothing new. Check again after the next run.", n="no data", nxt=True)
    top = max(n for _, n in wk) or 1
    w, h, base, bw = 600, 130, 100, 600 / len(wk)
    bars = ""
    for i, (day, n) in enumerate(wk):
        bh = (base - 22) * n / top
        x = i * bw + bw * 0.15
        bars += (f'<rect x="{x:.1f}" y="{base - bh:.1f}" width="{bw * 0.7:.1f}" height="{max(bh, 1.5):.1f}" rx="6" class="{"t-dark" if i == len(wk) - 1 else "t-have"}"/>'
                 f'<text x="{x + bw * 0.35:.1f}" y="{base - bh - 4:.1f}" text-anchor="middle" class="v">{n}</text>')
    svg = (f'<svg class="in-weekly" viewBox="0 0 {w} {h}" role="img" aria-label="New Strong roles per week">{bars}'
           f'<text x="2" y="{h - 6}" class="a">wk of {wk[0][0]:%b} {wk[0][0].day}</text><text x="{w}" y="{h - 6}" text-anchor="end" class="a">This week</text></svg>')
    done = [n for _, n in wk[:-1]]
    avg = statistics.mean(done) if done else s["total"]
    note = (f'<p class="in-note">New roles first seen each week that score Strong (50 and up) and are still open. The last bar is this week so far. '
            f'Crawl backfills are excluded. {"Only " + str(s["history_weeks"]) + " weeks of history so far." if s["history_weeks"] < len(wk) else ""}</p>')
    return _card("strongweeks", "New Strong roles per week", "", svg + note,
                 take=(f"About {avg:.0f} new Strong roles a week vs your target of {target} applications: " + (
                     "there is enough supply, so time is the limit." if avg >= target else
                     "supply is below your target, so also look at OK roles or relax a filter.")),
                 n=f"{s['total']} in {len(wk)} weeks", nxt=True)


def card_sources_cov(src: dict, cov: list) -> str:
    left = ""
    if src["total"]:
        top = max(v for _, v in src["rows"])
        left = (_bars([(k, v, top, f"{v:,} board roles", "neutral") for k, v in src["rows"]])
                + f'<p class="in-note">Of {src["total"]:,} roles on the board right now.</p>')
    else:
        left = _nothing("No roles on the board yet.")
    right = ""
    if cov:
        top = max(t for _, _, t in cov) or 1
        right = ('<h3 class="in-h3">Companies read per check</h3>' + _bars(
            [(("Last check" if i == len(cov) - 1 else f"{len(cov) - 1 - i} checks ago"), r, top, f"{r} of {t}", "have") for i, (_, r, t) in enumerate(cov[-3:], len(cov) - len(cov[-3:]))]))
    em = dict(src["rows"]).get("Email job alerts", 0)
    take = (f"Email alerts add {em:,} roles. Subscribe to a couple more alert lists if you want more variety." if em
            else "No role came from email alerts yet. Subscribe to a few job-alert lists to add variety.")
    return _card("sources", "Where your roles come from, and coverage", "", left + right, take=take, n=f"n = {src['total']:,} roles", nxt=True)


def more_ideas() -> str:
    items = "".join(f'<li><b>{escape(a)}</b><span>{escape(b)}</span></li>' for a, b in MORE_IDEAS)
    return f'<details class="in-more-ideas"><summary>More ideas (later)</summary><ul>{items}</ul></details>'


def _section(title: str, sub: str) -> str:
    return f'<div class="in-sech"><h2>{escape(title)}</h2><p>{escape(sub)}</p></div>'


def render(ctx: PageCtx):
    db = ctx.db
    q = ctx.query
    period = period_key(q.get("period", DEFAULT_PERIOD))
    cat = q.get("cat", "") if q.get("cat", "") in dict(SKILL_GROUPS) else ""
    strong = q.get("strong") == "1"
    now = datetime.now(timezone.utc)
    today = now.astimezone().date()
    tax = _taxonomy(ctx.settings)
    try:
        skills.ensure_fresh(db, ctx.settings)  # rebuilds only when the roles, taxonomy or profile changed
    except Exception:  # noqa: BLE001 - the page still shows what it can
        pass
    target = getattr(ctx.settings.web, "weekly_target", 5) or 5
    scored = scored_roles(db)
    try:  # the same counted roles Discover lists, so the totals agree across pages
        rows_, _d = board.board_rows(db, ctx.app.criteria(), scorer=board.profile_scorer(ctx.settings))
        ids = {r["job_id"] for r in rows_}
    except Exception:  # noqa: BLE001
        ids = None
    hero = skills_demand(db, today, period=period, group=cat, limit=18, strong=strong, ids=ids)
    unlock, near = data_unlock(db, scored, tax), data_near(scored)
    fam = response_by_segment(db, tax, "family")
    sets = {"By role family": fam, "By source": response_by_segment(db, tax, "source"), "By score band": response_by_segment(db, tax, "band")}
    weeks = PERIOD_WEEKS[period]
    seg = '<div class="in-seg2 in-period" role="group" aria-label="Period">' + "".join(
        f'<a class="{"on" if k == period else ""}" href="{_url(k, cat, strong)}">{lbl}</a>' for k, lbl in PERIOD_LABELS) + "</div>"
    body = ('<div class="in-pagehead"><div><h1 class="ph">Insights</h1><p class="mut in-lede">Is your job search working, and what should you '
            'change over the coming weeks? Long-term patterns only; today\'s actions live on Home.</p></div>' + seg + '</div>'
            f'<div class="in-page">{card_hero(hero, period)}'
            f'<div class="in-row2 wide">{card_unlock_near(unlock, near)}{card_resume(data_resume(db, ids))}</div>'
            + _section("Is it working?", f"Volume, conversion and replies over the last {PERIOD_WORDS[period]}.")
            + f'<div class="in-row2">{card_weekly(sends_per_week(db, today, weeks), target, period)}{card_funnel(data_funnel(db))}</div>'
            + card_segments(sets, fam["sent"])
            + _section("What to change", "Filters and speed. Skills and resume are at the top.")
            + f'<div class="in-row2">{card_filters(data_filters(db))}{card_speed(data_open(db, now, tax), speed_vs_reply(db))}</div>'
            + _section("The market", "What is being posted and where it comes from.")
            + f'<div class="in-row2">{card_strong_weeks(strong_per_week(db, today, weeks), target)}{card_trend(data_trend(db, ids))}</div>'
            + f'<div class="in-row2">{card_sources_cov(data_sources(db, ids), coverage_trend(db))}{card_dealbreakers(data_dealbreakers(db))}</div>'
            + f'</div>{more_ideas()}')
    return views.layout("Insights", body, csrf=ctx.csrf, active="/insights", counts=ctx.counts, page="insights",
                        scripts=("ui.js",), styles=("insights.css",))
