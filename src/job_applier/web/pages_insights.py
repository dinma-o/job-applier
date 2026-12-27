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
    MIN_SCORED, MIN_SOURCE_N, MORE_IDEAS, NEEDS_ST,
    PERIODS, POOL, _apps, _ever,
    _gaps, _local_day, _parse_day, _plural,
    _seen, _taxonomy, apply_before_close, data_apply,
    data_coverage, data_dealbreakers, data_filters, data_focus,
    data_followups, data_funnel, data_near, data_open,
    data_postsent, data_prep, data_response, data_resume,
    data_sources, data_strong_days, data_trend, data_unlock,
    data_week, period_days, period_key, response_by_segment,
    scored_roles, sends_per_week, speed_vs_reply, streak,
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





def card_week(d: dict, grid_html: str = "") -> str:
    sent, target = d["sent"], d["target"]
    frac = min(1.0, sent / target)
    circ = 2 * 3.14159 * 42
    ring = (f'<svg class="in-ring" viewBox="0 0 100 100" role="img" aria-label="{sent} of {target} sent this week">'
            f'<circle cx="50" cy="50" r="42" class="trk"/>'
            f'<circle cx="50" cy="50" r="42" class="fil" stroke-dasharray="{circ * frac:.1f} {circ:.1f}" transform="rotate(-90 50 50)"/>'
            f'<text x="50" y="57" text-anchor="middle">{sent} of {target}</text></svg>')
    left = target - sent
    c1 = (f'<div class="in-wkc"><h3>This week vs your target of {target}</h3><div class="in-ringrow">{ring}'
          f'<p><b class="in-bigtxt">{sent} of {target}</b><br>sent this week.<br><span class="in-mut">'
          f'{f"{left} more to hit your target." if left > 0 else "Target reached."}</span></p></div></div>')
    strip = "".join(f'<div><i class="{"on" if x["n"] else ""}{" td" if x["today"] else ""}">{x["n"] if x["n"] else ""}</i>{escape(x["letter"][:3])}</div>'
                    for x in d["days"])
    streak = f"{d['streak']}-day streak" if d["streak"] >= 1 else "No streak yet"
    c2 = (f'<div class="in-wkc"><h3>Today and streak</h3><p><b class="in-bigtxt">{d["today_n"]}</b> sent today. '
          f'<span class="in-mut">{streak}</span></p><div class="in-days" role="img" aria-label="Applications sent each of the last 7 days">{strip}</div></div>')
    by = d["by"]

    def row(k, v):
        return f'<div class="in-qrow"><span>{escape(k)}</span><b>{escape(v)}</b></div>'
    needs = (_plural(by["needs"], "role") + (f", {d['needs_age']}" if d["needs_age"] else "")) if by["needs"] else "none"
    c3 = ('<div class="in-wkc"><h3>Waiting to go out</h3>' + row("Needs you", needs)
          + row("Ready to check", _plural(by["ready"], "role") if by["ready"] else "none")
          + row("Picked, not filled", _plural(by["picked"], "role") if by["picked"] else "none")
          + row("Oldest unsent pick", outcomes.short_date(d["oldest"]) if d["oldest"] else "none") + "</div>")
    return (f'<section class="in-card in-wk" aria-labelledby="in-h-week"><div class="in-head"><h2 id="in-h-week">Your week</h2>'
            f'<span class="in-tags"><span class="in-n">applications sent, target {target} a week</span></span></div>'
            f'<div class="in-wkgrid">{c1}{c2}{c3}</div>{_take(week_take(d))}{grid_html}</section>')


_DAYBTN = re.compile(r'<button type="button" class="((?:dcol|cc)[^"]*)" data-day="([\d-]+)"([^>]*)>(.*?)</button>', re.S)


def week_grid(db: Database, crit) -> str:
    """The Board's 'This week' charts, moved here. Day cells lead to Discover; stage tiles to the sent list."""
    try:
        d = dashboard.counted_roles(db, crit)
        week = board.week_panel(db, d)
    except Exception:  # noqa: BLE001 - the rest of the page still shows
        return ""

    def cell(m):
        cls, day, rest, inner = m.groups()
        off = " disabled" in rest
        rest = rest.replace(" disabled", "")
        if off:
            return f'<span class="{cls} off"{rest}>{inner}</span>'
        return f'<a class="{cls}" href="/discover?day={day}"{rest}>{inner}</a>'
    html = _DAYBTN.sub(cell, pages_board._bars(week) + pages_board._calendar(week) + pages_board._after(week))
    html = html.replace("Click or tap a day to list its roles", "Pick a day to open Discover")
    html = html.replace("Click or tap a day to see them.", "Pick a day to open Discover.")
    html = html.replace("Click or tap one to see them.", "Pick one to see them.")
    return ('<h3 class="in-h3">New roles and the days you applied</h3>'
            f'<div class="in-weeks wgrid"><div class="wcol">{html}</div></div>')


# ------------------------------------------------------------------ Weekly focus



def card_focus(d: dict | None) -> str:
    if not d:
        return ""
    return (f'<section class="in-focus" id="in-focus" aria-labelledby="in-h-focus"><div><p class="in-tagline">This week\'s focus</p>'
            f'<h2 id="in-h-focus">{escape(d["head"])}</h2>{"<p>" + escape(" ".join(d["facts"])) + "</p>" if d["facts"] else ""}</div>'
            f'<div class="in-fbtns"><a class="btn primary" href="{escape(d["href"])}">{escape(d["label"])}</a>'
            '<button type="button" class="ghost js-focus-off">Not now</button></div></section>')


# ------------------------------------------------------------------ Decide today



def card_apply(d: dict, sent: int = 0, target: int = 5) -> str:
    rows = d["rows"]
    foot = ""
    if not rows:
        body = _nothing("No Strong roles are open right now. Check Needs you, or look at near misses.")
        take = "Run a check from the sidebar, or open Discover and look at OK roles."
    else:
        items = ""
        for r in rows:
            if r["closing"]:
                dl = r["days_left"]
                when = f'closes {escape(outcomes.short_date(r["closes_at"]))} · {"today" if dl == 0 else _plural(dl, "day")}'
            else:
                when = "no deadline given"
            t = escape(r["title"])
            items += (f'<li class="in-row{" hot" if r["closing"] else ""}"><div class="in-main"><b>{t}</b>'
                      f'<span class="in-mut">{escape(r["company"])} · {when}</span></div>'
                      f'<div class="in-act"><span class="in-chip">Strong</span>'
                      f'<a class="btn ghost" href="/discover">Open<span class="sr"> {t} in Discover</span></a> '
                      f'<button type="button" class="primary js-pick" data-ref="{escape(r["ref"])}">Pick<span class="sr"> {t}</span></button></div></li>')
        body = f'<ul class="in-list">{items}</ul><p class="in-msg in-mut" id="pickmsg" role="status"></p>'
        if d["total"] > len(rows):
            foot = f'<p class="in-note">{d["total"]} Strong roles are open in total. <a href="/discover">See all on Discover</a></p>'
        first = rows[0]
        if first["closing"]:
            take = (f"Pick {first['title']} first; it closes {outcomes.short_date(first['closes_at'])}. "
                    f"Pick all {len(rows)} and you are at {sent + len(rows)} of {target} for the week.")
        else:
            take = f"Start with {first['title']}: none has a deadline, so this one has been open longest."
    return _card("apply", "Apply before they close", "Which roles to apply to today.", body, foot=foot, take=take,
                 n=f"showing {len(rows)} of {d['total']}")




def card_near(d: dict) -> str:
    if not d["rows"]:
        body = _nothing(f"No role is blocked by just one gap yet. {_plural(d['scored'], 'role')} scored so far.")
        take = "Nothing to do until a scored role has exactly one gap. Run a check to score more."
    else:
        items = "".join(f'<li class="in-row"><div class="in-main"><b>{escape(r["title"])}</b>'
                        f'<span class="in-mut">{escape(r["company"])}</span>'
                        f'<span class="in-gap">One gap: {escape(r["gap"][:150])}</span></div><span class="in-chip soft">Stretch</span></li>'
                        for r in d["rows"])
        body = f'<ul class="in-list">{items}</ul>'
        take = f"Tailor your application for {d['rows'][0]['company']} first: that gap is the only thing in the way."
    return _card("near", "Near misses: one gap away", "Which role to tailor hardest for.", body, take=take,
                 n=f"{d['total']} of {_plural(d['stretch'], 'Stretch role')}")




def card_unlock(d: dict) -> str:
    if not d["ready"]:
        body = _nothing(f"Not enough scored roles to compare yet (need {MIN_SCORED}; have {d['n_scored']}).")
        take = "Run a check so more roles get scored; this panel wakes up at 20."
    elif not d["rows"]:
        body = _nothing("No single skill stands out among the roles that are one or two gaps away.")
        take = "Nothing to learn for now. Keep applying to Strong roles."
    else:
        top = max(r["n"] for r in d["rows"])
        body = (_bars([(r["verb"], r["n"], top, "unlocks " + _plural(r["n"], "role"), "warm" if r["have"] else "gap")
                       for r in d["rows"]])
                + '<p class="in-note">Roles that move up if only this one thing were closed. Degrees, years and citizenship are left out.</p>')
        r0 = d["rows"][0]
        take = (f"{r0['verb']} first: it unlocks {_plural(r0['n'], 'role')}."
                + (" It is already in your profile; make sure it is on the resume." if r0["have"] else ""))
    return _card("unlock", "Skills that unlock the most roles", "What to learn or add to your resume this month.", body, take=take,
                 n=f"of {_plural(d['n_scored'], 'scored role')}")




def card_filters(d: dict) -> str:
    foot = ""
    if not d["rows"]:
        body = _nothing("Nothing is being filtered out for these reasons.")
        take = "Nothing to do here."
    else:
        top = d["rows"][0][1]
        body = (_bars([(FILTER_WORDS.get(c, c.replace("_", " ").capitalize()), n, top, f"{n:,} roles hidden", "neutral") for c, n in d["rows"]])
                + '<p class="in-note">Open roles removed by each rule, counts only. Title rules are left out; they are mostly noise.</p>')
        foot = '<p><a class="btn ghost" href="/discover?view=filtered">Open Rescue</a></p>'
        c0, n0 = d["rows"][0]
        take = f"Skim the {n0:,} {FILTER_WORDS.get(c0, c0.replace('_', ' ')).lower()} roles in Rescue; they are the likeliest to hide a real fit. Leave the others."
    return _card("filters", "Filters that cost you roles", "Relax a filter rule, or leave it.", body, foot=foot, take=take,
                 n=f"{d['total']:,} hidden")




def card_coverage(d: dict) -> str:
    if not d["run"]:
        return _card("coverage", "Coverage: what the board may miss", "Fix links, or trust the board today.",
                     _nothing("No fetch has run yet."), take="Run a check from the sidebar; this panel fills in after the first one.",
                     n="no run yet")
    r = d["run"]
    tiles = (f'<div class="in-cvgrid"><div class="in-cvc"><b>{r["read"]} of {r["total"]}</b><span>companies read on the last check</span></div>'
             + (f'<div class="in-cvc"><b>{d["unknown_remote"]:,} of {d["pool"]:,}</b><span>board roles with no remote info</span></div>' if d["pool"] else "")
             + "</div>")
    total = max(1, r["total"])
    segs = [("ok", r["ok"], "Read"), ("empty", r["empty"], "Empty"), ("failed", r["failed"], "Failed"), ("nolink", r["nolink"], "No link")]
    bar = '<div class="in-seg" role="img" aria-label="Companies by result on the last check">' + "".join(
        f'<i class="s-{k}" style="width:{100 * v / total:.2f}%"></i>' for k, v, _ in segs if v) + "</div>"
    key = '<p class="in-key">' + " ".join(f'<span><i class="s-{k}"></i>{v} {lbl.lower()}</span>' for k, v, lbl in segs if v) + "</p>"
    need = ""
    if d["need"]:
        need = ('<h3 class="in-h3">Need a link first</h3><ul class="in-list">' + "".join(
            f'<li class="in-row"><div class="in-main"><b>{escape(nm)}</b><span class="in-mut">{escape(msg[:90])}</span></div>'
            '<a class="btn ghost" href="/needs">Add link</a></li>' for nm, msg in d["need"]) + "</ul>")
    if r["nolink"]:
        take = f"Add links for the {r['nolink']} companies that need one. Until then the board is missing about {r['nolink']} of {r['total']} companies."
    elif r["failed"]:
        take = f"{_plural(r['failed'], 'company', 'companies')} failed on the last check. Run another check; if it repeats, look in Needs you."
    else:
        take = "Nothing to fix. The board covers the companies it can read."
    return _card("coverage", "Coverage: what the board may miss", "Fix links, or trust the board today.",
                 tiles + '<h3 class="in-h3">Last check, by company</h3>' + bar + key + need, take=take, n=f"last check {r['when']}")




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
                     take="Pick a role from Apply before they close; the steps fill in as it goes through.", n="0 sent", nxt=True)
    rows = [("Picked", d["picked"]), ("Filled", d["filled"]), ("Sent", d["sent"]), ("Replied", d["replied"]),
            ("Online test", d["test"]), ("Interview", d["interview"]), ("Offer", d["offer"]), ("Employer said no", d["no"])]
    top = max(v for _, v in rows) or 1
    body = ('<ul class="in-fnl">' + "".join(
        f'<li><span>{escape(k)}</span><svg width="100%" height="18" role="img" aria-label="{escape(k)}: {v}">'
        f'<rect width="100%" height="18" rx="9" class="trk"/><rect width="{max(2, round(100 * v / top)) if v else 0}%" height="18" rx="9" class="t-warm"/></svg>'
        f'<b>{v}</b></li>' for k, v in rows) + "</ul>"
        + f'<p class="in-note">{d["picked"]} picked, {d["sent"]} sent: {max(0, d["picked"] - d["sent"])} not sent yet. Counts only.</p>')
    stuck = d["picked"] - d["sent"]
    take = (f"Clear the {_plural(stuck, 'pick')} that never went out before picking more." if stuck > 0
            else "Every pick went out. Keep sending; replies come in after a week or two.")
    return _card("funnel", "Where applications drop off", "", body, take=take, n=f"n = {d['sent']} sent", nxt=True)




def card_response(d: dict) -> str:
    if d["sent"] < MIN_RATE_SENT:
        left = MIN_RATE_SENT - d["sent"]
        fam = ""
        if d["fam"]:
            top = max(v[0] for _, v in d["fam"]) or 1
            fam = (_bars([(k, v[0], top, f"{v[0]} sent", "neutral") for k, v in d["fam"]])
                   + '<p class="in-note">Sent by role family, from the job title. Counts only.</p>')
        body = _nothing(f"Rates show from {MIN_RATE_SENT} sent ({d['sent']} so far). Needs {left} more sent.") + fam
        return _card("response", "Response rate", "", body, take=f"Keep sending: {left} more and this panel shows which role families reply.",
                     n=f"n = {d['sent']} sent", nxt=True)
    top = max(v[0] for _, v in d["fam"]) or 1
    body = _bars([(k, v[1], top, f"{v[1]} of {v[0]} replied", "have") for k, v in d["fam"]]) + (
        f'<p class="in-note">Overall {d["heard"]} of {d["sent"]} replied ({round(100 * d["heard"] / d["sent"])}%). Role family comes from the job title.</p>')
    best = max(d["fam"], key=lambda kv: kv[1][1] / kv[1][0])
    return _card("response", "Response rate", "", body, take=f"{best[0]} replies the most ({best[1][1]} of {best[1][0]}). Send more of those.",
                 n=f"n = {d['sent']} sent", nxt=True)




def card_followups(rows: list[dict]) -> str:
    if not rows:
        return _card("follow", "Follow up with these", "", _nothing("Nothing is waiting a week yet."),
                     take="Nothing to chase. Applications that sit 7 days without a reply show up here.", n="0 waiting", nxt=True)
    items = "".join(f'<li class="in-row{" hot" if i == 0 else ""}"><div class="in-main"><b>{escape(r["company"])} · {escape(r["role"])}</b>'
                    f'<span class="in-mut">Sent {r["days"]} days ago, no reply</span></div>'
                    f'<a class="btn ghost" href="/applications?tab=sent&q={escape(r["company"])}">Follow up<span class="sr"> with {escape(r["company"])}</span></a></li>'
                    for i, r in enumerate(rows[:3]))
    return _card("follow", "Follow up with these", "", f'<ul class="in-list">{items}</ul>',
                 take=f"Send the {rows[0]['company']} follow-up today; it is the oldest at {rows[0]['days']} days.",
                 n=f"{len(rows)} waiting", nxt=True)




def card_postsent(d: dict) -> str:
    if d["n"] < MIN_POST_SENT:
        return _card("postsent", "Time from posting to sent", "", _nothing(f"Needs {MIN_POST_SENT} sent roles (have {d['n']})."),
                     take="Keep sending. This shows how soon after posting you apply.", n=f"n = {d['n']}", nxt=True)
    top = max(v for _, v in d["buckets"]) or 1
    cols = "".join(f'<div class="in-col"><b>{v}</b><i style="height:{max(4, round(100 * v / top))}%"></i><span>{k}</span></div>'
                   for k, v in d["buckets"])
    fast = sum(v for _, v in d["buckets"][:3])
    body = (f'<p class="in-big"><b>{d["median"]:.0f} days</b> <span class="in-mut">median from first seen to sent</span></p>'
            f'<div class="in-cols" role="img" aria-label="Sent roles by days from first seen to sent">{cols}</div>')
    return _card("postsent", "Time from posting to sent", "", body,
                 take=f"You send within 7 days on {fast} of {d['n']} roles. The ones that waited longer are the likeliest to have closed.",
                 n=f"n = {d['n']}", nxt=True)




def card_sources(d: dict) -> str:
    if not d["total"]:
        return _card("sources", "Where your roles come from", "", _nothing("No roles on the board yet."),
                     take="Run a check from the sidebar.", n="0 roles", nxt=True)
    top = max(v for _, v in d["rows"])
    body = (_bars([(k, v, top, f"{v:,} board roles", "neutral") for k, v in d["rows"]])
            + f'<p class="in-note">Of {d["total"]:,} roles on the board right now.</p>')
    em = dict(d["rows"]).get("Email job alerts", 0)
    take = (f"Email alerts add {em:,} roles. Subscribe to a couple more alert lists if you want more variety." if em
            else "No role came from email alerts yet. Subscribe to a few job-alert lists to add variety.")
    return _card("sources", "Where your roles come from", "", body, take=take, n=f"n = {d['total']:,} roles", nxt=True)




def card_strong_days(d: dict) -> str:
    if not d["total"]:
        return _card("strongdays", "New Strong roles per day", "", _nothing("No new Strong roles in the last 14 days."),
                     take="Nothing new. Check again after the next run.", n="14 days", nxt=True)
    top = max(n for _, n in d["days"]) or 1
    cols = "".join(f'<div class="in-col{" td" if i == 13 else ""}"><b>{n or ""}</b><i style="height:{max(3, round(100 * n / top)) if n else 2}%"></i>'
                   f'<span>{day.day if i in (0, 7, 13) else ""}</span></div>' for i, (day, n) in enumerate(d["days"]))
    best = max(d["days"], key=lambda x: x[1])
    body = (f'<div class="in-cols thin" role="img" aria-label="New Strong roles per day, last 14 days">{cols}</div>'
            f'<p class="in-note">New Strong roles per day over 14 days: {d["total"]} in total. Raw crawl counts are left out because first-run backfills look like hiring spikes.</p>')
    return _card("strongdays", "New Strong roles per day", "", body,
                 take=f"The most new Strong roles came on {best[0]:%a %b} {best[0].day} ({best[1]}). Check Discover on busy days.",
                 n=f"{d['total']} in 14 days", nxt=True)




def card_resume(d: dict) -> str:
    if not d["ready"]:
        return _card("resume", "Resume keyword coverage", "", _nothing("Needs the skills tables. Run ./run skills in a terminal."),
                     take="Run ./run skills, and fill in your skills in Profile.", n="needs ./run skills", nxt=True)
    if not d["add"] and not d["have"]:
        return _card("resume", "Resume keyword coverage", "", _nothing("No skills from your profile are asked for yet."),
                     take="Add your skills in Profile so roles can be compared with them.", n=f"n = {d['pool']} roles", nxt=True)

    def chips(rows, cls):
        return "".join(f'<span class="in-skill {cls}">{escape(k)} <em>asked by {n}</em></span>' for k, n in rows)
    body = ((f'<p class="in-line">You have these in Profile, but your resume does not mention them.</p><p class="in-chips">{chips(d["add"], "warm")}</p>' if d["add"] else "")
            + (f'<p class="in-line">Already on your resume and asked for often.</p><p class="in-chips">{chips(d["have"], "ok")}</p>' if d["have"] else "")
            + f'<p class="in-note">Counts out of {d["pool"]} open roles that passed your filters.</p>')
    take = (f"Add {d['add'][0][0]} to the resume. It is true, and it is asked by {d['add'][0][1]} roles." if d["add"]
            else "Your resume already covers the skills you list. Nothing to add.")
    return _card("resume", "Resume keyword coverage", "", body, take=take, n=f"n = {d['pool']} roles", nxt=True)




def card_prep(rows: list[dict], today: date) -> str:
    if not rows:
        return _card("prep", "Prep for", "", _nothing("No interview or online test in the next 7 days."),
                     take="Nothing to prepare. Interviews and tests from mail or the calendar show here.", n="0 this week", nxt=True)

    def when(r):
        return "today" if r["day"] == today else f"{r['day']:%a} {r['day'].day}"
    items = "".join(f'<li class="in-row{" hot" if i == 0 else ""}"><div class="in-main"><b>{escape(r["title"])}</b>'
                    f'<span class="in-mut">{r["kind"].capitalize()}</span></div><span class="in-chip soft">{when(r)}</span></li>'
                    for i, r in enumerate(rows[:4]))
    return _card("prep", "Prep for", "", f'<ul class="in-list">{items}</ul>', take=f"Prepare for {rows[0]['title']} first.",
                 n=f"{len(rows)} this week", nxt=True)




def card_trend(d: dict) -> str:
    if d["weeks"] < 4 or not d["ready"] or not d["lines"]:
        need = "Needs 4 weeks of history" + (f" (have {d['weeks']})" if d["weeks"] < 4 else "") + ("" if d["ready"] else "; run ./run skills")
        return _card("trend", "Skill trend", "", _nothing(need + ". Mentions per week in new roles show here once there is enough."),
                     take="Nothing to read into yet. Check back in a few weeks.", n=f"{d['weeks']} weeks", nxt=True)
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
            f'<p class="in-note">Mentions per week in new roles that passed your filters, {n} weeks.</p>')
    return _card("trend", "Skill trend", "", body, take=f"{d['lines'][0][0]} mentions went from {first} to {last} a week.",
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
    take = (f"{d['unscored']} roles still wait for a score; run a check to clear the queue." if d["unscored"]
            else "Nothing waiting. Dealbreakers are already out of your way.")
    return _card("deal", "Dealbreakers and waiting queue", "", parts, take=take, n=f"n = {d['unscored']} unscored", nxt=True)




def more_ideas() -> str:
    items = "".join(f'<li><b>{escape(a)}</b><span>{escape(b)}</span></li>' for a, b in MORE_IDEAS)
    return f'<details class="in-more-ideas"><summary>More ideas (later)</summary><ul>{items}</ul></details>'


# ------------------------------------------------------------------ page

def _section(title: str, sub: str) -> str:
    return f'<div class="in-sech"><h2>{escape(title)}</h2><p>{escape(sub)}</p></div>'


def render(ctx: PageCtx):
    db = ctx.db
    now = datetime.now(timezone.utc)
    today = now.astimezone().date()
    tax = _taxonomy(ctx.settings)
    scored = scored_roles(db)
    target = getattr(ctx.settings.web, "weekly_target", 5) or 5
    wk = data_week(db, target, today, now)
    apply_ = data_apply(db, today)
    near = data_near(scored)
    unlock = data_unlock(db, scored, tax)
    needs_n = ctx.counts.get("needs", 0) if isinstance(ctx.counts, dict) else 0
    focus = data_focus(wk, apply_, unlock, near, apply_["closing7"], needs_n)
    decide = [card_apply(apply_, wk["sent"], wk["target"]), card_near(near), card_unlock(unlock), card_filters(data_filters(db)),
              card_coverage(data_coverage(db)), card_open(data_open(db, now))]
    nxt = [card_funnel(data_funnel(db)), card_response(data_response(db, tax)), card_followups(data_followups(db, today)),
           card_resume(data_resume(db)), card_prep(data_prep(db, today), today), card_strong_days(data_strong_days(db, today)),
           card_trend(data_trend(db)), card_dealbreakers(data_dealbreakers(db)), card_postsent(data_postsent(db)),
           card_sources(data_sources(db))]
    body = ('<h1 class="ph">Insights</h1><p class="mut in-lede">What to do next. Each panel ends with one thing to act on. '
            'Counts, not percentages, until 30 are sent.</p>'
            f'{card_week(wk, week_grid(db, ctx.app.criteria()))}{card_focus(focus)}'
            + _section("Decide today", "Works from day one. Open roles that passed your filters.")
            + f'<div class="in-page">{"".join(decide)}</div>'
            + _section("Coming next", "Dashed panels need a few more applications, mail or weeks of data.")
            + f'<div class="in-page">{"".join(nxt)}</div>{more_ideas()}')
    return views.layout("Insights", body, csrf=ctx.csrf, active="/insights", counts=ctx.counts, page="insights",
                        scripts=("ui.js", "insights.js"), styles=("insights.css",))
